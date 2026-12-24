"""Product cycle DCF models, cash-flow projection, and scenario tables."""

from datetime import date
from math import isfinite
from statistics import mean
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .format import BOUNDS, _diff, _fmt, _number, _pct, _ratio

Rate = Annotated[float, Field(ge=0, le=1)]
Change = Annotated[float, Field(gt=-1, le=5)]
Amount = Annotated[float, Field(ge=0, le=1e10)]
Five = Field(min_length=5, max_length=5)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)


class Product(_Strict):
    name: str = Field(min_length=1, max_length=40)
    share: Rate
    volume: list[Change] = Five
    asp: list[Change] = Five
    locked: list[Rate] = Five
    cost: list[Change] = Five


class NormalYear(_Strict):
    margin: float = Field(gt=0, lt=1)
    roic: float = Field(gt=0, le=1)


class Stress(NormalYear):
    # Relative to each year's base, not compounded year over year.
    volume_change: list[Change] = Five
    cost_change: list[Change] = Five
    capex_change: list[Change] = Five


class Outlook(_Strict):
    bear: Stress
    base: NormalYear
    bull: Stress
    dividend: Amount
    hurdle: float = Field(gt=0, le=1)
    discount: float = Field(gt=0, lt=1)

    @model_validator(mode="after")
    def order(self):
        if not self.bear.margin < self.base.margin < self.bull.margin:
            raise ValueError("正常年营业利润率须满足下行 < 基准 < 上行")
        return self


class Filing(_Strict):
    year: str
    source: str
    revenue: Amount
    gross_profit: float | None = None
    ebit: float
    da: Amount
    capex: Amount
    delta_nwc: float
    cash: Amount
    debt: Amount
    shares: float = Field(gt=0)


class Guidance(_Strict):
    revenue: float = Field(gt=0)
    gross_margin: Rate
    source: str


class Cycle(_Strict):
    products: list[Product] = Field(min_length=1, max_length=8)
    basis: str = Field(min_length=1, max_length=1200)
    cash_cost: Rate
    opex: list[Amount] = Five
    maintenance: list[Amount] = Five
    expansion: list[Amount] = Five
    lag: int = Field(ge=0, le=4)
    life: int = Field(ge=2, le=30)
    nwc: Rate
    reserve: Amount
    buyback: list[Amount] = Five
    outlook: Outlook | None = None
    filings: list[Filing] = Field(default_factory=list, max_length=3)
    guidance: Guidance | None = None
    # Existing saved inputs used a depreciation-based terminal bridge.
    terminal_maintenance: float | None = Field(default=None, gt=0, le=1e10)
    terminal_da: float | None = Field(default=None, gt=0, le=1e10)
    capital_turnover: float | None = Field(default=None, ge=0.01, le=100)
    downside: float = Field(gt=0, lt=1)
    upside: float = Field(gt=0, lt=1)

    @model_validator(mode="after")
    def allocation(self):
        if not self.outlook and None in (
            self.terminal_maintenance,
            self.terminal_da,
            self.capital_turnover,
        ):
            raise ValueError("缺少 outlook 正常年假设")
        if (
            len({p.name.strip() for p in self.products}) != len(self.products)
            or abs(sum(p.share for p in self.products) - 1) > 1e-6
            or any(not p.share or not p.name.strip() for p in self.products)
        ):
            raise ValueError("产品名须唯一，基年收入份额为正且合计为1")
        return self


def disclosed(quarters, filings):
    rows = {q["year"]: q for q in quarters}
    for filing in filings:
        q = rows.get(filing.year)
        if (
            not q
            or q.get("source")
            or q.get("revenue") is None
            or abs(filing.revenue - q["revenue"]) > max(1, q["revenue"] * 0.001)
        ):
            raise ValueError("季报补充须匹配数据源的期末和单季收入，且不得重复")
        rows[filing.year] = {
            **filing.model_dump(),
            **{k: v for k, v in q.items() if v is not None},
        }
    return list(rows.values())


def anchor(row, quarters, quote):
    """Only advance the entire bridge together: flows, shares and net cash."""
    start = date.fromisoformat(row["year"])
    recent = [
        q
        for q in quarters
        if row["year"] < q["year"] and (not quote or q["year"] <= quote)
    ]
    if not recent:
        return None
    flows = ("revenue", "ebit", "da", "capex", "delta_nwc")
    latest = recent[-1]
    if len(recent) > 3 or any(
        abs((date.fromisoformat(q["year"]) - start).days - 91 * n) > 16
        or any(q.get(k) is None for k in flows)
        for n, q in enumerate(recent, 1)
    ):
        return None
    if (
        quote
        and (date.fromisoformat(quote) - date.fromisoformat(latest["year"])).days > 135
    ):
        return None
    if (
        not latest.get("shares")
        or latest["shares"] <= 0
        or any(latest.get(k) is None or latest[k] < 0 for k in ("cash", "debt"))
    ):
        return None
    return {
        **{k: sum(q[k] for q in recent) for k in flows},
        "gross_profit": sum(q["gross_profit"] for q in recent)
        if all(q.get("gross_profit") is not None for q in recent)
        else None,
        **{k: latest[k] for k in ("cash", "debt", "shares", "year")},
        "elapsed": len(recent) / 4,
    }


def project(row, a, c, price, shock=0, capex_scale=1, *, actual=None, scenario=None):
    """Reprice the floating part against the unshocked contract path, once per year."""
    w, g, tax = a["wacc"], a["terminal_growth"], a["tax_rate"]
    balance = actual or row
    shares = balance["shares"]
    elapsed = actual["elapsed"] if actual else 0
    stress = scenario if isinstance(scenario, Stress) else None
    expansion = []
    previous = row["revenue"]
    sales = [previous * p.share for p in c.products]
    costs = [s * c.cash_cost for s in sales]
    years = []
    for t in range(5):
        segments = []
        remaining = 1 - elapsed if not t else 1
        volume = 1 + stress.volume_change[t] * remaining if stress else 1
        cost = 1 + stress.cost_change[t] * remaining if stress else 1
        scale = capex_scale * (1 + stress.capex_change[t] * remaining if stress else 1)
        expansion.append(c.expansion[t] * scale)
        for i, p in enumerate(c.products):
            units = 1 + p.volume[t]
            floating = sales[i] * units * (1 - p.locked[t]) * (1 + p.asp[t])
            sales[i] = sales[i] * units * p.locked[t] + floating
            segments.append((sales[i] + floating * shock * remaining) * volume)
            costs[i] *= units * (1 + p.cost[t])
        revenue = sum(segments)
        da = (
            row["da"]
            + sum(
                x
                for k, x in enumerate(expansion)
                if k + c.lag <= t < k + c.lag + c.life
            )
            / c.life
        )
        gross = revenue - sum(costs) * volume * cost - da
        ebit = gross - c.opex[t]
        profit = ebit - max(0, ebit) * tax
        capex = (c.maintenance[t] + c.expansion[t]) * scale
        delta = (revenue - previous) * c.nwc
        fcff = profit + da - capex - delta
        period = t + 1 - elapsed
        left = revenue
        left_ebit = ebit
        if not t and actual:
            left -= actual["revenue"]
            left_ebit -= actual["ebit"]
            if (
                left <= 0
                or left_ebit > left
                or da < actual["da"]
                or capex < actual["capex"]
            ):
                raise ValueError("首年预测与已披露累计经营数据矛盾")
            fcff -= (
                actual["ebit"]
                - max(0, actual["ebit"]) * tax
                + actual["da"]
                - actual["capex"]
                - actual["delta_nwc"]
            )
        if not t and not stress and c.guidance:
            guide = c.guidance
            realized = actual["gross_profit"] if actual else 0
            if (
                realized is None
                or gross - realized > left
                or (
                    elapsed < 0.75
                    and (
                        left <= guide.revenue
                        or gross - realized - guide.revenue * guide.gross_margin
                        > left - guide.revenue
                    )
                )
            ):
                raise ValueError(
                    "请核对已披露毛利和下季指引，全年预测要求余季收入为正且毛利率不高于100%"
                )
        buy = min(c.buyback[t], max(0, fcff), shares * price) if price else 0
        eps = profit / shares
        shares -= buy / price if price else 0
        if shares <= 0:
            raise ValueError("回购耗尽股本")
        years.append(
            {
                "year": int(row["year"][:4]) + t + 1,
                "segments": segments,
                "revenue": revenue,
                "gross": gross / revenue,
                "margin": ebit / revenue,
                "profit": profit,
                "eps": eps,
                "da": da,
                "capex": capex,
                "delta": delta,
                "fcff": fcff,
                "buy": buy,
                "shares": shares,
                "ebitda": ebit + da,
                "period": period,
                "left": left,
                "left_ebit": left_ebit,
                "pv": fcff / (1 + w) ** period,
            }
        )
        previous = revenue

    if c.outlook:
        normal = scenario or c.outlook.base
        if normal.roic <= g:
            raise ValueError("新增投资回报率必须高于永续增速")
        sales = years[-1]["revenue"]
        nopat = sales * normal.margin * (1 - tax)
        reinvest = nopat * g / normal.roic
        steady = nopat - reinvest
    else:
        sales = mean(y["revenue"] for y in years[-3:])
        ebit = mean(y["ebitda"] for y in years[-3:]) - c.terminal_da
        reinvest = c.terminal_maintenance * capex_scale + sales * g * (
            1 / c.capital_turnover + c.nwc
        )
        steady = ebit - max(0, ebit) * tax + c.terminal_da - reinvest
    terminal = steady * (1 + g) / (w - g) / (1 + w) ** (5 - elapsed)
    cash = balance["cash"] - balance["debt"] - c.reserve
    pv = sum(y["pv"] for y in years)
    # FCFF already belongs to capital providers. Don't also shrink the DCF denominator.
    fair = max(0, (pv + terminal + cash) / balance["shares"]) if steady > 0 else None
    if not all(isfinite(x) for x in (steady, terminal, pv, cash, fair or 0)):
        raise ValueError("周期模型数值溢出")
    return {
        "years": years,
        "steady": steady,
        "reinvest": reinvest,
        "pv": pv,
        "terminal": terminal,
        "cash": cash,
        "fair": fair,
        "normalized_sales": sales,
        "shares": balance["shares"],
    }


def holding_value(case, w, dividend, horizon):
    # Collected FCFF remains in cash; only the residual operating assets roll forward.
    operating = (case["pv"] + case["terminal"]) * (1 + w) ** horizon
    for year in case["years"]:
        if year["period"] < horizon:
            operating -= year["fcff"] * ((1 + w) ** (horizon - year["period"]) - 1)
    return max(0, (operating + case["cash"]) / case["shares"] - dividend * horizon)


def implied_asp(row, rates, cycle, price):
    """Find a uniform floating-price shock without extrapolating beyond the scenarios."""
    if all(all(lock == 1 for lock in p.locked) for p in cycle.products):
        return None
    lo, hi = -cycle.downside, cycle.upside
    for _ in range(48):
        shock = (lo + hi) / 2
        fair = project(row, rates, cycle, price, shock)["fair"]
        if fair is not None and abs(fair - price) <= price * 1e-8:
            return shock
        if fair is None or fair < price:
            lo = shock
        else:
            hi = shock
    return None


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


def run_cycle(row, currency, price, a, consensus, c, actual):
    if (
        row["da"] < 0
        or c.reserve > (actual or row)["cash"]
        or not all(lo <= a[k] <= hi for k, (lo, hi) in BOUNDS.items() if k != "growth")
    ):
        raise ValueError("折旧或参数异常")
    unit = f"百万 {currency}"
    shocks = [("悲观", -c.downside), ("中性", 0), ("乐观", c.upside)]
    variants = (
        [c.outlook.bear, c.outlook.base, c.outlook.bull] if c.outlook else [None] * 3
    )
    cases = [
        project(row, a, c, price, shock, actual=actual, scenario=variant)
        for (_, shock), variant in zip(shocks, variants, strict=True)
    ]
    base = cases[1]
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
        *([] if c.outlook else [("FCFF", "fcff"), ("FCFF现值", "pv")]),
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
            f"【周期假设依据】{c.basis}\n"
            f"【周期模型口径】产品按基年收入分配现金成本，扩产滞后 {c.lag} 年转固，按 {c.life} 年直线折旧。"
            "经营 EPS 未计非经营损益，按期初股数近似。情景量价和成本偏移首年按剩余季度比例缩放。"
        )
        result["tables"].insert(
            0,
            {
                "title": f"全年盈利预测（{unit}，每股除外）",
                "rows": forecast,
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

    values = [case["fair"] for case in cases]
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
    for (name, shock), case, fair in zip(shocks, cases, values, strict=True):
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
        f"【周期假设依据】{c.basis}\n"
        f"【周期模型口径】按完整年度末折现，WACC {_pct(w)}、永续增长 {_pct(g)}、税率 {_pct(tax)}。基年现金生产成本率 {_pct(c.cash_cost)} 按销售占比分摊，产品销量和单位成本逐年复合；锁价部分沿用上年中性价，情景冲击相对各年中性浮动价，不重复累乘。热图同步缩放维持、扩产及对应新增折旧。\n"
        f"基年折旧由维护延续，扩产滞后 {c.lag} 年转固、直线折旧 {c.life} 年，折旧全部计入生产成本。忽略非经营损益，亏损不抵税，净利近似税后经营利润。FCFF=净利近似+折旧−资本开支−收入增量×{_pct(c.nwc)}。年末按现价回购，不超过正FCFF及预算，缺价不回购；EPS按年初股数，DCF按基年股数，净现金扣除受限款 {_fmt(c.reserve)} {unit}。\n"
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
