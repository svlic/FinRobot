"""Annual statements → report tables. Amounts and shares stay in millions."""

from datetime import date
from math import isclose, isfinite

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


def calculate(
    profile: dict, financials: dict, prices: dict, assumptions: dict | None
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
        "历史自由现金流=经营现金流−资本开支；净负债=债务−现金。— 表示缺失或不适用，非正基数不计算比率。仅计算本公司倍数，不含同业比较。"
    ]
    warnings = []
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
        if method == "property":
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
        elif method == "incomplete":
            warnings.append(
                _dcf_issue(statements[-1]) or "行业信息无效，无法选择估值方法。"
            )
        elif not isinstance(assumptions, dict):
            warnings.append("缺少折现模型假设，未做 DCF。")
        else:
            _valuation(
                tables, summary, notes, warnings, row, currency, price, assumptions
            )
    result = {"summary": "".join(summary), "tables": tables, "notes": "".join(notes)}
    if warnings:
        result["warning"] = "".join(warnings)
    return result
