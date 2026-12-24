"""Annual statements → report tables. Amounts and shares stay in millions."""

from datetime import date
from itertools import pairwise
from math import isclose, isfinite
from statistics import median

from .cycle import Cycle, anchor, disclosed, holding_value, implied_asp, project
from .dcf import DCFInputs, calculate_dcf, scenario_price, solve_for_implied_growth

BOUNDS = {
    "growth": (-0.30, 0.50),
    "wacc": (0.07, 0.25),
    "terminal_growth": (0, 0.04),
    "tax_rate": (0, 0.50),
}


def _number(x):
    try:
        return x if type(x) in (int, float) and isfinite(x) else None
    except OverflowError:  # An integer outside the float range.
        return None


def _fmt(x):
    return f"{x:,.2f}" if x is not None and isfinite(x) else "—"


def _pct(x):
    return f"{x:.2%}" if x is not None and isfinite(x) else "—"


def _ratio(a, b):
    return _number(a / b) if a is not None and b is not None and b > 0 else None


def _diff(a, b):
    return a - b if a is not None and b is not None else None


def _date(value):
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _trailing(quarters, quote, price, currency):
    recent = [q for q in quarters if q["year"] <= str(quote)][-5:]
    rows = [["四季截至", "摊薄 EPS 合计", f"固定收盘价（{currency}）", "市盈率"]]
    for end in range(4, len(recent) + 1):
        window = recent[end - 4 : end]
        if any(_number(q.get("eps")) is None for q in window):
            continue
        dates = [_date(q["year"]) for q in window]
        if not all(dates) or any(
            not 75 <= (b - a).days <= 107 for a, b in pairwise(dates)
        ):
            continue
        eps = sum(q["eps"] for q in window)
        rows.append(
            [window[-1]["year"], _fmt(eps), _fmt(price), _fmt(_ratio(price, eps))]
        )
    if (
        len(rows) > 1
        and rows[-1][0] == recent[-1]["year"]
        and (quote - _date(recent[-1]["year"])).days <= 135
    ):
        return {
            "title": "滚动盈利对市盈率的影响",
            "rows": rows,
            "note": f"均按 {quote} 收盘价计算，只比较盈利更新的影响，不代表历史成交倍数。单季摊薄 EPS 加总可能与年报不同。",
        }


def _history(rows, currency):
    profits = [
        ["财年末", "收入", "同比", "EBIT", "营业利润率", "净利润", "同比", "净利率"]
    ]
    flows = [
        [
            "财年末",
            "经营现金流",
            "经营现金流/净利",
            "资本开支",
            "自由现金流",
            "折旧摊销",
            "ΔNWC",
        ]
    ]
    balance = [["财年末", "现金", "债务", "净负债", "股数（百万）"]]
    prev = {}
    for row in rows:
        year, rev, ni = row["year"], row["revenue"], row["net_income"]
        end, prior = _date(year), _date(prev.get("year"))
        if not (end and prior and 350 <= (end - prior).days <= 380):
            prev = {}
        profits.append(
            [
                year,
                _fmt(rev),
                _pct(_diff(_ratio(rev, prev.get("revenue")), 1)),
                _fmt(row["ebit"]),
                _pct(_ratio(row["ebit"], rev)),
                _fmt(ni),
                _pct(_diff(_ratio(ni, prev.get("net_income")), 1)),
                _pct(_ratio(ni, rev)),
            ]
        )
        flows.append(
            [
                year,
                _fmt(row["ocf"]),
                _pct(_ratio(row["ocf"], ni)),
                _fmt(row["capex"]),
                _fmt(_diff(row["ocf"], row["capex"])),
                _fmt(row["da"]),
                _fmt(row["delta_nwc"]),
            ]
        )
        balance.append(
            [
                year,
                _fmt(row["cash"]),
                _fmt(row["debt"]),
                _fmt(_diff(row["debt"], row["cash"])),
                _fmt(row["shares"]),
            ]
        )
        prev = row
    return [
        {"title": f"{title}（百万 {currency}）", "rows": data}
        for title, data in [
            ("历史盈利能力", profits),
            ("现金流质量", flows),
            ("负债与股本", balance),
        ]
    ]


def _valuation(tables, summary, notes, warnings, row, currency, price, assumptions):
    for key, (lo, hi) in BOUNDS.items():
        value = _number(assumptions.get(key))
        if value is None or not lo <= value <= hi:
            warnings.append(f"{key} 缺失或超出 {_pct(lo)} 至 {_pct(hi)}，不做 DCF。")
            return
    growth, wacc = assumptions["growth"], assumptions["wacc"]
    g, tax = assumptions["terminal_growth"], assumptions["tax_rate"]
    notes.append(
        f"自主假设（非一致预期）：未来五年收入年增 {_pct(growth)}，直接指定 WACC {_pct(wacc)}，永续增长 g={_pct(g)}，税率 {_pct(tax)}。"
    )
    rev = row["revenue"]
    if row["delta_nwc"] is None:
        notes.append("缺少 ΔNWC，预测期假设营运资本增量为零，可能高估现金流。")
    try:
        inputs = DCFInputs(
            revenue_base=rev,
            ebitda_margin=(row["ebit"] + row["da"]) / rev,
            da_pct_revenue=row["da"] / rev,
            capex_pct_revenue=row["capex"] / rev,
            nwc_pct_revenue=(row["delta_nwc"] or 0) / rev,
            net_debt=row["debt"] - row["cash"],
            shares_outstanding=row["shares"],
            tax_rate=tax,
        )
        base = calculate_dcf(inputs, growth, wacc, g)
        if base.equity_value <= 0:
            raise ValueError("Non-positive equity")
    except ValueError:
        warnings.append(
            "财务比率超出 V2 适用范围，或稳态现金流、股权价值非正，不采用 DCF。"
        )
        return

    rates = [wacc - 0.01, wacc, wacc + 0.01]
    terminal = sorted({max(0, g - 0.005), g, g + 0.005})
    grid = [[scenario_price(inputs, growth, w, tg) for tg in terminal] for w in rates]
    fair = base.implied_price
    pv = [fcf / (1 + wacc) ** t for t, fcf in enumerate(base.projected_fcf, 1)]
    if not (
        isfinite(fair)
        and isclose(grid[1][terminal.index(g)] or 0, fair)
        and isclose(sum(pv) + base.pv_terminal - inputs.net_debt, fair * row["shares"])
    ):
        warnings.append("DCF 股权价值或敏感性基准点校验失败，已隐藏估值。")
        return

    notes.append(
        f"以最新财年作为年化基数，按未来完整年度末折现，不调整年内进度。维持基年 EBITDA 率 {_pct(inputs.ebitda_margin)}、"
        f"折旧摊销率 {_pct(inputs.da_pct_revenue)}、资本开支率 {_pct(inputs.capex_pct_revenue)}、ΔNWC/收入 {_pct(inputs.nwc_pct_revenue)}，不反映周期变化。"
        "FCFF=EBIT×(1−税率)+折旧摊销−资本开支−ΔNWC。V2 稳态按第五年收入计算，折旧率取原折旧率与资本开支率较低者，"
        "EBIT=EBITDA−稳态折旧，资本开支=稳态折旧×(1+g)，ΔNWC 假设为零。终值=稳态 FCFF×(1+g)/(WACC−g)。"
        "每股价值=(五年 FCFF 现值+终值现值−净负债)/股数。表内四舍五入，计算用原值。"
    )
    forecast = [
        ["基年后", "收入", "EBITDA", "EBIT", "税后经营利润", "FCFF", "FCFF 现值"]
    ]
    for t, (sales, ebitda, fcf, discounted) in enumerate(
        zip(base.projected_revenue, base.projected_ebitda, base.projected_fcf, pv), 1
    ):
        ebit = ebitda - sales * inputs.da_pct_revenue
        forecast.append(
            [
                f"第{t}年",
                *map(_fmt, [sales, ebitda, ebit, ebit * (1 - tax), fcf, discounted]),
            ]
        )
    tables.append({"title": f"自主预测（百万 {currency}）", "rows": forecast})
    bridge = [
        ["DCF 估值桥", f"百万 {currency}（另注除外）"],
        ["五年 FCFF 现值", _fmt(base.pv_fcf_total)],
        ["稳态 FCFF", _fmt(base.terminal_fcf)],
        ["终值", _fmt(base.terminal_value)],
        ["终值现值", _fmt(base.pv_terminal)],
        ["企业价值", _fmt(base.enterprise_value)],
        ["减：净负债", _fmt(inputs.net_debt)],
        ["股权价值", _fmt(base.equity_value)],
        ["股数（百万）", _fmt(row["shares"])],
        [f"每股价值（{currency}）", _fmt(fair)],
    ]
    tables.append({"title": "基准估值", "rows": bridge})
    summary.append(
        f"五年 DCF 基准每股价值 {_fmt(fair)} {currency}（收入年增 {_pct(growth)}、WACC {_pct(wacc)}、永续增长 {_pct(g)}）。"
    )
    if price:
        summary.append(f"相对现价差幅 {_pct(fair / price - 1)}。")
        reverse = solve_for_implied_growth(inputs, price, wacc, g)
        notes.append(
            "反向 DCF 仅改变五年收入年增速，在 −50% 至 100% 内二分反求，并复核价格；不是市场一致预期。"
        )
        if reverse is not None:
            implied, computed = reverse
            summary.append(
                f"现价隐含收入年增 {_pct(implied)}，基准减隐含为 {(growth - implied) * 100:+.2f} 个百分点。"
            )
            bridge.extend(
                [
                    ["隐含收入年增", _pct(implied)],
                    [f"反算股价（{currency}）", _fmt(computed)],
                ]
            )
        else:
            warnings.append(
                "现价超出反向 DCF 求解区间或未通过价格复核，无法确认隐含增长率。"
            )

    scenarios = [["情景", "收入年增", f"每股价值（{currency}）", "相对现价"]]
    for label, rate in [
        ("悲观", growth - 0.05),
        ("基准", growth),
        ("乐观", growth + 0.05),
    ]:
        value = scenario_price(inputs, rate, wacc, g)
        scenarios.append(
            [label, _pct(rate), _fmt(value), _pct(_diff(_ratio(value, price), 1))]
        )
    tables.append({"title": "收入增速情景（其他假设不变）", "rows": scenarios})
    sensitivity = [["WACC / 永续增长", *map(_pct, terminal)]]
    sensitivity.extend([_pct(w), *map(_fmt, values)] for w, values in zip(rates, grid))
    tables.append({"title": f"每股价值敏感性（{currency}）", "rows": sensitivity})


METHOD_NAMES = {
    "dcf": "五年 DCF",
    "cycle": "产品周期 DCF",
    "none": "暂不估值",
    "pe": "市盈率",
    "ev_ebitda": "EV/EBITDA",
    "ev_sales": "EV/销售额",
    "pb": "市净率",
}
# Financing-driven businesses: enterprise-value multiples mix operating and funding debt.
APPLICABLE = {
    "financial": ("pb", "pe"),
    "property": ("pb", "ev_ebitda"),
    "turnaround": ("ev_sales", "pb"),
}


def relative_inputs(profile, financials, prices, peers):
    """Screen inputs before method selection, without showing implied prices."""
    currency, rows = _statements(financials)
    quote = _date(prices.get("date"))
    if not rows or not currency or not quote or not peers.get("multiples"):
        return {}
    annual = rows[-1]
    end = _date(annual.get("year"))
    if not end or end > quote:
        return {}
    quarters = [q for q in financials.get("quarters", []) if q["year"] <= str(quote)][
        -4:
    ]
    window = [annual]
    if quarters and quarters[-1]["year"] > annual["year"]:
        window = quarters
    latest = window[-1]
    dates = [_date(q["year"]) for q in window]
    shares = _number(latest.get("shares"))
    if not all(dates) or (quote - dates[-1]).days > 135 or not shares or shares <= 0:
        return {}
    complete = window[0] is annual or (
        len(window) == 4 and all(75 <= (b - a).days <= 107 for a, b in pairwise(dates))
    )

    def trailing(*fields):
        values = [_number(q.get(k)) for q in window for k in fields]
        if complete and None not in values:
            return _number(sum(values))

    cash, debt = (_number(latest.get(k)) for k in ("cash", "debt"))
    net_debt = (
        debt - cash if None not in (cash, debt) and min(cash, debt) >= 0 else None
    )
    bases = {
        "pe": (trailing("net_income"), 0, "净利润"),
        "ev_ebitda": (trailing("ebit", "da"), net_debt, "EBITDA"),
        "ev_sales": (trailing("revenue"), net_debt, "收入"),
        "pb": (_number(latest.get("common_equity")), 0, "普通股权益"),
    }
    method = _method(profile, annual)
    available = {}
    for key in APPLICABLE.get(method, ("pe", "ev_ebitda", "ev_sales")):
        sample = {
            code: m[key]
            for code, m in peers["multiples"].items()
            if (day := _date(m.get("date")))
            and 0 <= (quote - day).days <= 7
            and (_number(m.get(key)) or 0) > 0
        }
        base, debt, label = bases[key]
        if len(sample) >= 2 and base and base > 0 and debt is not None:
            available[key] = (sample, base, debt, label, shares, latest["year"])
    return available


def _relative(key, inputs, price, currency, tables, summary, warnings):
    if key not in inputs:
        warnings.append("所选方法缺少同期财报或两家有效同业，不给出估值。")
        return
    sample, base, debt, label, shares, end = inputs[key]
    multiple = median(sample.values())
    value = _ratio(multiple * base - debt, shares)
    if not value or value <= 0:
        warnings.append("所选倍数推算的股权价值无效或非正，不给出每股估值。")
        return
    name = METHOD_NAMES[key]
    summary.append(
        f"按同业{name}中位数 {_fmt(multiple)} 倍，每股估值 {_fmt(value)} {currency}。"
    )
    if price:
        summary.append(f"相对现价差幅 {_pct(value / price - 1)}。")
    rows = [["项目", f"数值（百万 {currency}，另注除外）"]]
    rows.extend([code + " · " + name, _fmt(x) + " 倍"] for code, x in sample.items())
    rows.extend([["同业中位数", _fmt(multiple) + " 倍"], [label, _fmt(base)]])
    if key.startswith("ev_"):
        rows.extend([["企业价值", _fmt(multiple * base)], ["减：净负债", _fmt(debt)]])
    rows.extend(
        [
            ["股权价值", _fmt(multiple * base - debt)],
            ["股数（百万股）", _fmt(shares)],
            [f"每股估值（{currency}）", _fmt(value)],
        ]
    )
    period = "期末" if key == "pb" else "过去十二个月"
    tables.append(
        {
            "title": f"同业{name}估值",
            "rows": rows,
            "note": f"本公司基数为截至 {end} 的{period}{label}，按期末股数折算。倍数取自 Yahoo Finance 的公司整体数据，非机构目标倍数。",
        }
    )


def _dcf_issue(row):
    required = ("revenue", "ebit", "da", "capex", "shares", "cash", "debt")
    missing = [k for k in required if _number(row.get(k)) is None]
    if missing:
        return f"最新财年缺少 {', '.join(missing)}，不做 DCF。"
    if row["revenue"] <= 0 or row["shares"] <= 0 or min(row["cash"], row["debt"]) < 0:
        return "收入、股数须为正且现金和债务不能为负，不做 DCF。"
    if row.get("delta_nwc") is not None and _number(row["delta_nwc"]) is None:
        return "最新财年 ΔNWC 数值无效，不做 DCF。"


def _statements(financials):
    if not isinstance(financials, dict):
        return None, []
    currency = financials.get("currency")
    if not isinstance(currency, str) or not currency.strip():
        currency = None
    rows = financials.get("rows")
    if not isinstance(rows, (list, tuple)):
        return currency, []
    # Keep gaps: a missing latest statement must not promote an older year.
    return currency, [row if isinstance(row, dict) else {} for row in rows]


def framework(profile, financials):
    currency, rows = _statements(financials)
    if not currency or not rows or not _date(rows[-1].get("year")):
        return "incomplete"
    return _method(profile, rows[-1])


def _method(profile, row):
    industry = profile.get("industry")
    if industry is not None and not isinstance(industry, str):
        return "incomplete"
    industry = (industry or "").lower()
    if any(s in industry for s in ("reit", "信托")):
        return "property"
    if any(
        s in industry
        for s in ("bank", "insurance", "credit services", "银行", "保险", "证券")
    ):
        return "financial"
    ebit = _number(row.get("ebit"))
    if ebit is not None and ebit <= 0:
        return "turnaround"
    return "incomplete" if _dcf_issue(row) else "dcf"


def _decisions(c, rates, cases, price, currency, balance):
    """Reprice the same post-disclosure cash flows for every decision threshold."""
    o = c.outlook
    w, g = rates["wacc"], rates["terminal_growth"]
    base = cases[1]
    shares = base["shares"]
    values = [case["fair"] for case in cases]
    if not values[0] < values[1] < values[2]:
        raise ValueError("情景价值未按风险排序")
    names = ["下行", "基准", "上行"]
    horizons = [["情景", "当前价值", "6 个月目标", "12 个月目标", "一年价格空间"]]
    drivers = [
        [
            "情景",
            "正常年营业利润率",
            "新增投资回报率",
            "再投资率",
            "首个永续年 FCFF（亿）",
            "现值较收盘",
        ]
    ]
    paths = [
        [
            "情景 / 财年",
            "收入",
            "营业利润率",
            "折旧",
            "资本开支",
            "营运资金增加",
            "FCFF",
        ]
    ]
    targets = []
    for name, case, normal in zip(names, cases, [o.bear, o.base, o.bull], strict=True):
        half, year = [holding_value(case, w, o.dividend, h) for h in (0.5, 1)]
        targets.append(year)
        horizons.append(
            [
                name,
                _fmt(case["fair"]),
                _fmt(half),
                _fmt(year),
                _pct(_diff(_ratio(year, price), 1)),
            ]
        )
        drivers.append(
            [
                name,
                _pct(normal.margin),
                _pct(normal.roic),
                _pct(g / normal.roic),
                _fmt(case["steady"] * (1 + g) / 100),
                _pct(_diff(_ratio(case["fair"], price), 1)),
            ]
        )
        for y in case["years"]:
            partial = y["period"] < 1
            label = f"{name} FY{y['year']}" + ("余季" if partial else "")
            flows = [
                y[k] - (balance[field] if partial else 0)
                for k, field in [
                    ("da", "da"),
                    ("capex", "capex"),
                    ("delta", "delta_nwc"),
                ]
            ]
            paths.append(
                [
                    label,
                    _fmt(y["left"] / 100),
                    _pct(y["left_ebit"] / y["left"]),
                    *[_fmt(x / 100) for x in (*flows, y["fcff"])],
                ]
            )
    margin = o.base.margin
    end = base["years"][-1]["period"]

    def cap(fair, target):
        return min(fair * (1 - o.discount), target / (1 + o.hurdle))

    limit = cap(values[1], targets[1])
    margins = [
        m
        for m in (margin - 0.1, margin - 0.05, margin, margin + 0.05, margin + 0.1)
        if 0 < m < 1
    ]
    grid = [["资本成本 / 利润率", *map(_pct, margins)]]
    for rate in (w - 0.01, w, w + 0.01):
        explicit = sum(y["fcff"] / (1 + rate) ** y["period"] for y in base["years"])
        terminal = base["steady"] * (1 + g) / (rate - g) / (1 + rate) ** end
        grid.append(
            [
                _pct(rate),
                *[
                    _fmt(
                        max(
                            0,
                            (explicit + terminal * m / margin + base["cash"]) / shares,
                        )
                    )
                    for m in margins
                ],
            ]
        )
    limits = [["正常年营业利润率", "当前价值", "12 个月目标", "买入上限"]]
    for m in margins:
        variant = dict(base, terminal=base["terminal"] * m / margin)
        fair = holding_value(variant, w, o.dividend, 0)
        target = holding_value(variant, w, o.dividend, 1)
        limits.append([_pct(m), _fmt(fair), _fmt(target), _fmt(cap(fair, target))])
    bridge = [
        ["项目", f"金额（亿 {currency}，另注除外）"],
        ["分期现金流现值", _fmt(base["pv"] / 100)],
        ["终值现值", _fmt(base["terminal"] / 100)],
        ["终值占股权价值", _pct(base["terminal"] / (values[1] * shares))],
        ["现金", _fmt(balance["cash"] / 100)],
        ["减：债务", _fmt(balance["debt"] / 100)],
        ["减：未计入债务的预留款", _fmt(c.reserve / 100)],
        ["可加回净现金", _fmt(base["cash"] / 100)],
        ["股数（亿股）", _fmt(shares / 100)],
        [f"每股现值（{currency}）", _fmt(values[1])],
    ]
    summary = f"基准现值 {_fmt(values[1])} {currency}，一年目标 {_fmt(targets[1])} {currency}。"
    if price:
        summary += (
            f"收盘 {_fmt(price)} {currency}，较买入上限 {_fmt(limit)} {currency} 高 {_pct(price / limit - 1)}。"
            if price > limit > 0
            else f"收盘 {_fmt(price)} {currency}，买入上限 {_fmt(limit)} {currency}。"
        )
        if values[0] >= price:
            summary += "下行情景仍高于或等于收盘价，未覆盖亏损风险，不能据此定仓。"
        else:
            loss = 1 - values[0] / price
            summary += f"下行情景较收盘 {_pct(-loss)}。"
            bridge.append(
                [
                    "每承担组合净值 1% 风险的仓位上限（未计跳空）",
                    _pct(min(1, 0.01 / loss)),
                ]
            )
        required = (
            (price * shares - base["cash"] - base["pv"]) * (w - g) * (1 + w) ** end
        )
        if required > 0:
            implied = required / (base["steady"] * (1 + g)) * margin
            bridge.extend(
                [
                    ["现价要求的首个永续年 FCFF", _fmt(required / 100)],
                    ["现价隐含正常年营业利润率", _pct(implied)],
                ]
            )
            summary += (
                f"现价要求正常年营业利润率 {_pct(implied)}，基准为 {_pct(margin)}。"
            )
        else:
            summary += "分期现金流现值和净现金已覆盖市值。"
    timing = "、".join(f"{y['period']:g}" for y in base["years"])
    note = f"以 {balance['year']} 为估值起点，距各期末 {timing} 年。税率 {_pct(rates['tax_rate'])}，资本成本 {_pct(w)}，永续增速 {_pct(g)}。"
    return {
        "summary": summary,
        "as_of": balance["year"],
        "scenarios": horizons,
        "limit": round(limit, 2),
        "note": f"每股 {currency}，从 {balance['year']} 起算。经营资产按资本成本滚动，已收现金不计息，扣除每股年股息 {_fmt(o.dividend)}。目标为假设不变时的持有价值。",
        "tables": [
            {
                "title": f"分情景折现现金流（亿 {currency}）",
                "rows": paths,
                "note": note,
            },
            {
                "title": "正常年再投资与估值",
                "rows": drivers,
                "note": "首个永续年 FCFF＝末年收入×(1＋永续增速)×正常年营业利润率×(1−税率)×(1−永续增速/新增投资回报率)。",
            },
            {
                "title": "企业价值到每股现值",
                "rows": bridge,
                "note": f"资产负债与股数截至 {balance['year']}。终值对每股现值贡献 {_fmt(base['terminal'] / shares)} {currency}。",
            },
            {
                "title": f"正常年利润率与资本成本敏感性（{currency}／股）",
                "rows": grid,
                "heatmap": True,
            },
            {
                "title": f"买入上限随盈利假设变化（{currency}／股）",
                "rows": limits,
                "note": f"取现值折让 {_pct(o.discount)} 和一年目标按 {_pct(o.hurdle)} 回报门槛折回两者中较低者。均为研究假设，未计交易成本。",
            },
        ],
    }


def _actuals(quarters, currency):
    fields = ("revenue", "ebit", "da", "capex", "delta_nwc", "cash", "debt", "shares")
    rows = [
        ["季末", "收入", "EBIT", "折旧", "资本开支", "ΔNWC", "现金", "债务", "股数"]
    ]
    for q in quarters:
        rows.append(
            [
                q["year"] + "[financials]" + q.get("source", ""),
                *[_fmt(q[k]) for k in fields],
            ]
        )
    return {
        "title": f"已实现单季数据（百万 {currency}，股数为百万股）",
        "rows": rows,
        "note": "季报仅补充数据源缺失项。单季 EBIT 按模型税率扣税，加折旧、减资本开支与营运资金增加，从全年 FCFF 扣除。",
    }


def _cycle(row, currency, price, a, consensus, c, actual):
    if (
        row["da"] < 0
        or c.reserve > (actual or row)["cash"]
        or not all(lo <= a[k] <= hi for k, (lo, hi) in BOUNDS.items() if k != "growth")
    ):
        raise ValueError("折旧或参数异常")
    unit = f"百万 {currency}"
    scenarios = [
        [
            "情景",
            "浮动ASP冲击",
            "首年EPS",
            "稳态FCFF（百万）",
            f"每股价值（{currency}）",
            "较现价",
        ]
    ]
    heat = [["ASP / 资本开支", "−20%", "基准", "+20%"]]
    protection = [["浮动ASP / 单位现金成本", "−10%", "基准", "+10%"]]
    values = []
    cases = []
    variants = (
        [c.outlook.bear, c.outlook.base, c.outlook.bull] if c.outlook else [None] * 3
    )
    for (name, shock), variant in zip(
        [("悲观", -c.downside), ("中性", 0), ("乐观", c.upside)], variants, strict=True
    ):
        case = project(row, a, c, price, shock, actual=actual, scenario=variant)
        cases.append(case)
        if not shock:
            base = case
        fair = case["fair"]
        values.append(fair)
        if c.outlook:
            continue
        scenarios.append(
            [
                name,
                _pct(shock),
                _fmt(case["years"][0]["eps"]),
                _fmt(case["steady"]),
                _fmt(fair),
                _pct(_diff(_ratio(fair, price), 1)),
            ]
        )
        heat.append(
            [
                _pct(shock),
                _fmt(project(row, a, c, price, shock, 0.8)["fair"]),
                _fmt(fair),
                _fmt(project(row, a, c, price, shock, 1.2)["fair"]),
            ]
        )
        first = case["years"][0]
        cost_ratio = 1 - first["gross"] - first["da"] / first["revenue"]
        protection.append(
            [
                _pct(shock),
                *[
                    _pct(first["gross"] - cost_ratio * delta)
                    for delta in (-0.1, 0, 0.1)
                ],
            ]
        )
    years = base["years"]
    labels = [f"FY{y['year']}E" for y in years]
    products = [["产品 / 基年占比", *labels]]
    for i, p in enumerate(c.products):
        products.append(
            [f"{p.name} · {_pct(p.share)}", *[_fmt(y["segments"][i]) for y in years]]
        )
        for label, path in [
            ("销量同比", p.volume),
            ("浮动ASP同比", p.asp),
            ("锁价比例", p.locked),
            ("单位现金成本同比", p.cost),
        ]:
            products.append([label, *map(_pct, path)])
    forecast = [["中性情景", *labels]]
    for label, key in [
        ("收入", "revenue"),
        ("毛利率", "gross"),
        ("营业利润率", "margin"),
        ("净利近似", "profit"),
        ("EPS近似", "eps"),
        ("折旧", "da"),
        ("资本开支", "capex"),
        ("ΔNWC", "delta"),
        ("FCFF", "fcff"),
        ("FCFF现值", "pv"),
        ("净回购", "buy"),
        ("期末股数（百万）", "shares"),
    ]:
        fmt = _pct if key in ("gross", "margin") else _fmt
        forecast.append([label, *[fmt(y[key]) for y in years]])
    for label, path in [
        ("现金期间费用", c.opex),
        ("维持性投入", c.maintenance),
        ("扩产投入", c.expansion),
        ("回购上限", c.buyback),
    ]:
        products.append([label, *map(_fmt, path)])
    gaps = [["财年", "指标", "市场预期", "自主预测", "自主减市场", "市场口径"]]
    for est in (consensus or {}).get("estimates", []):
        for y in years:
            if est.get("year") != y["year"] or est.get("currency") != currency:
                continue
            for k, label in [("eps", "EPS近似"), ("revenue", "收入（百万）")]:
                x = _number(est.get(k))
                if x is not None:
                    gaps.append(
                        [
                            f"FY{y['year']}",
                            label,
                            _fmt(x),
                            _fmt(y[k]),
                            _fmt(y[k] - x),
                            est["basis"],
                        ]
                    )
    if c.outlook:
        result = _decisions(c, a, cases, price, currency, actual or row)
        result["gaps"] = gaps
        result["notes"] = (
            c.basis
            + "\n产品按基年收入分配现金成本，扩产滞后"
            + str(c.lag)
            + "年转固，按"
            + str(c.life)
            + "年直线折旧。经营 EPS 未计非经营损益，按期初股数近似。情景量价和成本偏移首年按剩余季度比例缩放。"
        )
        result["tables"].insert(
            0,
            {
                "title": f"全年盈利预测（{unit}，每股除外）",
                "rows": [r for r in forecast if r[0] not in ("FCFF", "FCFF现值")],
                "note": "首年包含已披露季度。折现仅使用估值起点后的现金流。",
            },
        )
        first = years[0]
        guide = c.guidance
        if guide:
            gross = first["gross"] * first["revenue"] - (
                actual["gross_profit"] if actual else 0
            )
            remaining = first["left"] - guide.revenue
            rows = [
                ["期间", "收入", "毛利率"],
                [
                    "下一季指引中点" + guide.source,
                    _fmt(guide.revenue),
                    _pct(guide.gross_margin),
                ],
            ]
            if first["period"] > 0.25:
                required = (gross - guide.revenue * guide.gross_margin) / remaining
                rows.append(["指引后余季合计", _fmt(remaining), _pct(required)])
                note = f"若指引兑现，余季毛利率需比指引中点变化 {(required - guide.gross_margin) * 100:+.2f} 个百分点。"
            else:
                rows.append(
                    ["模型所需末季", _fmt(first["left"]), _pct(gross / first["left"])]
                )
                note = "末季指引与模型预测分别列示，未重复计入。"
            result["guidance"] = {
                "title": f"全年预测的兑现条件（{unit}）",
                "rows": rows,
                "after": note,
            }
        result["inputs"] = {"title": f"产品与再投资假设（{unit}）", "rows": products}
        for label, stress, shock in [
            ("下行", c.outlook.bear, -c.downside),
            ("上行", c.outlook.bull, c.upside),
        ]:
            for key, path in [
                ("浮动售价", [shock] * 5),
                ("销量", stress.volume_change),
                ("单位成本", stress.cost_change),
                ("资本开支", stress.capex_change),
            ]:
                products.append([label + "相对基准·" + key, *map(_pct, path)])
        da = first["da"] - (actual["da"] if actual else 0)
        capex = first["capex"] - (actual["capex"] if actual else 0)
        delta = first["delta"] - (actual["delta_nwc"] if actual else 0)
        profit = first["fcff"] - da + capex + delta
        result["bridge_chart"] = {
            "title": f"首年{'余季' if actual else ''}经营利润至现金流（亿 {currency}）",
            "kind": "waterfall",
            "labels": ["税后经营利润", "折旧", "资本开支", "营运资金", "FCFF"],
            "values": [
                round(x / 100, 2) for x in (profit, da, -capex, -delta, first["fcff"])
            ],
        }
        result["charts"] = [
            {
                "title": f"估值日起各期现金流（亿 {currency}）",
                "labels": [
                    f"FY{y['year']}" + ("余季" if y["period"] < 1 else "")
                    for y in years
                ],
                "values": [round(y["fcff"] / 100, 2) for y in years],
                "name": "FCFF",
                "series": [
                    {
                        "name": "折现现值",
                        "values": [round(y["pv"] / 100, 2) for y in years],
                    }
                ],
            }
        ]
        return result
    w, g, tax = a["wacc"], a["terminal_growth"], a["tax_rate"]
    bridge = [
        ["中性估值桥", unit],
        ["五年现值", _fmt(base["pv"])],
        ["稳态再投资（含营运资金）", _fmt(base["reinvest"])],
        ["终值现值", _fmt(base["terminal"]) if base["fair"] is not None else "—"],
        [
            "终值占企业价值",
            _pct(_ratio(base["terminal"], base["pv"] + base["terminal"]))
            if base["fair"] is not None
            else "—",
        ],
        ["可归属净现金", _fmt(base["cash"])],
        ["基年股数（百万）", _fmt(row["shares"])],
        [f"中性每股价值（{currency}）", _fmt(base["fair"])],
    ]
    summary = (
        f"周期 DCF 中性每股 {_fmt(values[1])} {currency}。"
        if base["fair"] is not None
        else "中性稳态现金流非正，不给出中性估值。"
    )
    if price:
        summary += f"收盘 {_fmt(price)} {currency}。"
        if base["fair"] is not None:
            summary += f"中性空间 {scenarios[2][-1]}。"
        if values[0] is not None:
            summary += f"悲观空间 {scenarios[1][-1]}。"
        if None not in values and values[0] < price:
            summary += f"按悲观损失估算，每承担组合净值1%的风险，仓位上限为 {_pct(min(1, 0.01 / (1 - values[0] / price)))}，不含跳空等尾部风险。"
        required = (
            (price * row["shares"] - base["cash"] - base["pv"])
            * (1 + w) ** 5
            * (w - g)
            / (1 + g)
        )
        profit = required + base["reinvest"] - c.terminal_da
        bridge += [
            ["现价要求的稳态FCFF", _fmt(required)],
            ["对应经营EPS（基年股数）", _fmt(profit / row["shares"])],
            ["现价隐含浮动ASP冲击（情景内）", _pct(implied_asp(row, a, c, price))],
        ]
        if required > 0:
            summary += f"固定前五年路径，现价要求稳态 FCFF {_fmt(required)} {unit}。"
        else:
            summary += "前五年现金流现值与净现金已覆盖市值，无需正终值。"
        for scale in (0.8, 1, 1.2):
            needed = profit + (scale - 1) * c.terminal_maintenance
            gross = (needed / (1 - tax) if needed > 0 else needed) + sum(
                c.opex[-3:]
            ) / 3
            bridge.append(
                [
                    f"稳态维护投入×{scale:g}所需毛利率",
                    _pct(gross / base["normalized_sales"]),
                ]
            )
    first = years[0]
    charts = [
        {
            "title": f"中性盈利与现金流（{unit}）",
            "labels": labels,
            "name": "经营净利近似",
            "values": [round(y["profit"], 2) for y in years],
            "series": [
                {"name": "FCFF", "values": [round(y["fcff"], 2) for y in years]}
            ],
        },
        {
            "title": f"首年经营净利至FCFF（{unit}）",
            "kind": "waterfall",
            "labels": ["经营净利", "折旧", "维持投入", "扩产", "营运资金", "FCFF"],
            "values": [
                round(x, 2)
                for x in (
                    first["profit"],
                    first["da"],
                    -c.maintenance[0],
                    -c.expansion[0],
                    -first["delta"],
                    first["fcff"],
                )
            ],
        },
    ]
    if None not in values:
        charts.append(
            {
                "title": f"情景每股价值（{currency}）",
                "labels": [r[0] for r in scenarios[1:]],
                "values": [round(x, 2) for x in values],
            }
        )
    notes = (
        f"{c.basis}\n周期模型按完整年度末折现，WACC {_pct(w)}、永续增长 {_pct(g)}、税率 {_pct(tax)}。基年现金生产成本率 {_pct(c.cash_cost)} 按销售占比分摊，产品销量和单位成本逐年复合；锁价部分沿用上年中性价，情景冲击相对各年中性浮动价，不重复累乘。热图同步缩放维持、扩产及对应新增折旧。"
        f"基年折旧由维护延续，扩产滞后 {c.lag} 年转固、直线折旧 {c.life} 年，折旧全部计入生产成本。忽略非经营损益，亏损不抵税，净利近似税后经营利润。FCFF=净利近似+折旧−资本开支−收入增量×{_pct(c.nwc)}。年末按现价回购，不超过正FCFF及预算，缺价不回购；EPS按年初股数，DCF按基年股数，净现金扣除受限款 {_fmt(c.reserve)} {unit}。"
        f"稳态取末三年平均收入和EBITDA，另扣折旧 {_fmt(c.terminal_da)}；再投资=维护 {_fmt(c.terminal_maintenance)}+收入×永续增长×(1/固定资产周转率{c.capital_turnover:g}+营运资金率)。终值=稳态FCFF×(1+g)/(WACC−g)，稳态非正不报价，股权价值最低为零。"
    )
    return {
        "summary": summary,
        "notes": notes,
        "scenarios": scenarios,
        "charts": charts,
        "gaps": gaps,
        "tables": [
            {"title": f"年度盈利与现金流（{unit}，EPS除外）", "rows": forecast},
            {
                "title": f"浮动售价与资本开支对每股价值的影响（{currency}）",
                "rows": heat,
                "heatmap": True,
            },
            {"title": "估值与现价反推", "rows": bridge},
            {
                "title": "合同保护边界：首年锁价比例不变时的毛利率",
                "rows": protection,
                "heatmap": True,
            },
            {"title": f"产品与再投资路径（{unit}）", "rows": products},
        ],
    }


def calculate(
    profile: dict,
    financials: dict,
    prices: dict,
    assumptions: dict | None,
    consensus=None,
    peers=None,
    selected=None,
) -> dict:
    reported_currency, statements = _statements(financials)
    currency = reported_currency or "币种未知"
    fields = [
        "revenue",
        "net_income",
        "ebit",
        "da",
        "capex",
        "ocf",
        "cash",
        "debt",
        "shares",
        "delta_nwc",
    ]
    rows = [
        dict({k: _number(r.get(k)) for k in fields}, year=str(r.get("year") or "—"))
        for r in statements
    ]
    if not rows:
        return {
            "summary": "无年度财报。",
            "tables": [],
            "notes": "不插补财务数据。",
            "warning": "缺少历史财报，无法估值。",
        }
    tables = _history(rows, currency)
    row = rows[-1]
    summary = [
        f"{row['year']} 财年末：收入 {_fmt(row['revenue'])}，净利润 {_fmt(row['net_income'])}（百万 {currency}）。"
    ]
    notes = [
        "历史自由现金流=经营现金流−资本开支；净负债=债务−现金。— 表示缺失或不适用，非正基数不计算比率。"
    ]
    if selected is None:  # Keep the recomputation of older checkpoints identical.
        notes.append("仅计算本公司倍数，不含同业比较。")
    warnings = []
    cycle = None
    if not isinstance(prices, dict):
        prices = {}
    price = _number(prices.get("price"))
    end, quote = _date(row["year"]), _date(prices.get("date"))
    if not reported_currency or not end:
        warnings.append("财报币种或期末日期不明，不能可靠估值。")
    else:
        if (
            currency != prices.get("currency")
            or not price
            or price < 0
            or not quote
            or quote < end
        ):
            price = None
            warnings.append("行情缺失、日期无效或币种不一致，未比较现价或反推增长。")
        else:
            summary.append(f"{quote} 股价 {_fmt(price)} {currency}。")
            if (quote - end).days > 550:
                warnings.append("最新财报期末距行情日超过 550 天，估值基数可能过时。")
            if trailing := _trailing(
                financials.get("quarters", []), quote, price, currency
            ):
                tables.append(trailing)
            if row["shares"] and row["shares"] > 0:
                cap = price * row["shares"]
                tables.append(
                    {
                        "title": "现价倍数（最新财年，非滚动口径）",
                        "rows": [
                            [
                                "行情日",
                                f"股价（{currency}）",
                                f"估算市值（百万 {currency}）",
                                "市盈率",
                                "市销率",
                            ],
                            [
                                str(quote),
                                _fmt(price),
                                _fmt(cap),
                                _fmt(_ratio(cap, row["net_income"])),
                                _fmt(_ratio(cap, row["revenue"])),
                            ],
                        ],
                    }
                )
                notes.append(
                    "估算市值=行情日股价×财报股数，未调整其后股本变动；市盈率与市销率分别除以全年净利和收入。"
                )
        method = _method(profile, statements[-1])
        if method == "property" and selected in (None, "none"):
            warnings.append("该行业的融资或折旧口径不宜套用一般企业 FCFF，未做 DCF。")
        elif method == "financial":
            notes.append("金融业务的融资口径不宜套用一般企业 FCFF，未做 DCF。")
            equity = _number(statements[-1].get("common_equity"))
            book = _ratio(equity, row["shares"])
            if book is None or book <= 0:
                warnings.append("普通股权益或股数缺失或非正，未计算市净率。")
            else:
                summary.append(f"期末每股普通股净资产 {_fmt(book)} {currency}。")
                if price:
                    summary.append(f"现价对应市净率 {_fmt(price / book)} 倍。")
                notes.append(
                    f"期末普通股权益 {_fmt(equity)} 百万 {currency}÷同期普通股股数=每股普通股净资产，不含期后资本变动。"
                )
        elif method == "turnaround":
            notes.append("基年 EBIT 非正，固定利润率无法模拟扭亏，未做 DCF。")
            burn = _diff(row["capex"], row["ocf"])
            if burn is None or row["cash"] is None or row["cash"] < 0:
                warnings.append(
                    "经营现金流、资本开支或现金数据不足，未估算现金覆盖期。"
                )
            elif burn <= 0:
                summary.append("基年自由现金流非负，无法据此推算现金耗尽时间。")
            else:
                months = row["cash"] * 12 / burn
                summary.append(
                    f"基年现金净消耗 {_fmt(burn)} 百万 {currency}，期末现金按此速度可覆盖 {_fmt(months)} 个月。"
                )
                notes.append(
                    "现金净消耗=年度资本开支−经营现金流。静态覆盖月数不考虑后续融资、到期还债和支出变化，不代表实际资金耗尽日期。"
                )
        if selected == "none":
            summary.append("缺少适用且可复核的估值依据，暂不给出每股估值。")
        elif selected not in (None, "dcf", "cycle"):
            _relative(
                selected,
                relative_inputs(profile, financials, prices, peers or {}),
                price,
                currency,
                tables,
                summary,
                warnings,
            )
        elif method == "incomplete":
            warnings.append(
                _dcf_issue(statements[-1]) or "行业信息无效，无法选择估值方法。"
            )
        elif method != "dcf":
            pass  # Older financial, property and turnaround reports have no model.
        elif not isinstance(assumptions, dict):
            warnings.append("缺少折现模型假设，未做 DCF。")
        elif selected and (selected == "cycle") != ("cycle" in assumptions):
            warnings.append("所选方法与折现参数不一致，暂停估值。")
        elif "cycle" in assumptions:
            cycle = {}
            summary = ["周期模型依据不足，不给出估值或仓位上限。"]
            if assumptions["cycle"] is not None:
                issue = "周期参数或股本路径无效。"
                try:
                    actual = None
                    c = Cycle.model_validate(assumptions["cycle"])
                    if c.outlook:
                        quarters = disclosed(financials.get("quarters", []), c.filings)
                        actual = anchor(row, quarters, str(quote) if quote else None)
                        if actual is None and (
                            any(q["year"] > row["year"] for q in quarters)
                            or (quote and (quote - end).days > 135)
                        ):
                            issue = (
                                "季报不完整，无法可靠分离已实现现金流，暂停给出估值。"
                            )
                            raise ValueError(issue)
                    cycle = _cycle(
                        row, currency, price, assumptions, consensus, c, actual
                    )
                    if actual:
                        rows_used = [
                            q
                            for q in quarters
                            if row["year"] < q["year"] <= actual["year"]
                        ]
                        cycle["actuals"] = _actuals(rows_used, currency)
                        cycle["latest_quarter"] = rows_used[-1]
                except (ValueError, KeyError, TypeError, ArithmeticError):
                    cycle = {}
                    warnings.append(issue)
            if cycle:
                summary = [cycle.pop("summary")]
                notes.append(cycle.pop("notes"))
                if not cycle.get("as_of") and any(
                    r[4] == "—" for r in cycle["scenarios"][1:]
                ):
                    warnings.append(
                        "部分情景稳态现金流非正，无法量化完整下行风险，不据此定仓。"
                    )
            else:
                warnings.append("缺少可复核的分产品路径，未以固定增速模型替代。")
        else:
            _valuation(
                tables, summary, notes, warnings, row, currency, price, assumptions
            )
    result = {"summary": "".join(summary), "tables": tables, "notes": "".join(notes)}
    if cycle is not None:
        result["cycle"] = cycle
    if warnings:
        result["warning"] = "".join(warnings)
    return result
