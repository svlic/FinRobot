"""Product cycle DCF. All amounts and share counts in millions, rates in decimals."""

from datetime import date
from math import isfinite
from statistics import mean
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

Rate = Annotated[float, Field(ge=0, le=1)]
Change = Annotated[float, Field(gt=-1, le=5)]
Amount = Annotated[float, Field(ge=0, le=1e10)]
Five = Field(min_length=5, max_length=5)


class Product(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    name: str = Field(min_length=1, max_length=40)
    share: Rate
    volume: list[Change] = Five
    asp: list[Change] = Five
    locked: list[Rate] = Five
    cost: list[Change] = Five


class NormalYear(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    margin: float = Field(gt=0, lt=1)
    roic: float = Field(gt=0, le=1)


class Stress(NormalYear):
    # Relative to each year's base, not compounded year over year.
    volume_change: list[Change] = Five
    cost_change: list[Change] = Five
    capex_change: list[Change] = Five


class Outlook(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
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


class Filing(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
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


class Guidance(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    revenue: float = Field(gt=0)
    gross_margin: Rate
    source: str


class Cycle(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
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
