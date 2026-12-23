"""Product cycle DCF. All amounts and share counts in millions, rates in decimals."""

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
    terminal_maintenance: float = Field(gt=0, le=1e10)
    terminal_da: float = Field(gt=0, le=1e10)
    capital_turnover: float = Field(ge=0.01, le=100)
    downside: float = Field(gt=0, lt=1)
    upside: float = Field(gt=0, lt=1)

    @model_validator(mode="after")
    def allocation(self):
        if (
            len({p.name.strip() for p in self.products}) != len(self.products)
            or abs(sum(p.share for p in self.products) - 1) > 1e-6
            or any(not p.share or not p.name.strip() for p in self.products)
        ):
            raise ValueError("产品名须唯一，基年收入份额为正且合计为1")
        return self


def project(row, a, c, price, shock=0, capex_scale=1):
    """Reprice the floating part against the unshocked contract path, once per year."""
    w, g, tax = a["wacc"], a["terminal_growth"], a["tax_rate"]
    shares = row["shares"]
    previous = row["revenue"]
    sales = [previous * p.share for p in c.products]
    costs = [s * c.cash_cost for s in sales]
    years = []
    for t in range(5):
        segments = []
        for i, p in enumerate(c.products):
            units = 1 + p.volume[t]
            floating = sales[i] * units * (1 - p.locked[t]) * (1 + p.asp[t])
            sales[i] = sales[i] * units * p.locked[t] + floating
            segments.append(sales[i] + floating * shock)
            costs[i] *= units * (1 + p.cost[t])
        revenue = sum(segments)
        da = (
            row["da"]
            + sum(
                x
                for k, x in enumerate(c.expansion)
                if k + c.lag <= t < k + c.lag + c.life
            )
            * capex_scale
            / c.life
        )
        gross = revenue - sum(costs) - da
        ebit = gross - c.opex[t]
        profit = ebit - max(0, ebit) * tax
        capex = (c.maintenance[t] + c.expansion[t]) * capex_scale
        delta = (revenue - previous) * c.nwc
        fcff = profit + da - capex - delta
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
                "pv": fcff / (1 + w) ** (t + 1),
            }
        )
        previous = revenue

    # Normalize across late-cycle years instead of capitalizing the final year's peak.
    sales = mean(y["revenue"] for y in years[-3:])
    ebit = mean(y["ebitda"] for y in years[-3:]) - c.terminal_da
    reinvest = c.terminal_maintenance * capex_scale + sales * g * (
        1 / c.capital_turnover + c.nwc
    )
    steady = ebit - max(0, ebit) * tax + c.terminal_da - reinvest
    terminal = steady * (1 + g) / (w - g) / (1 + w) ** 5
    cash = row["cash"] - row["debt"] - c.reserve
    pv = sum(y["pv"] for y in years)
    # FCFF already belongs to capital providers. Don't also shrink the DCF denominator.
    fair = max(0, (pv + terminal + cash) / row["shares"]) if steady > 0 else None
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
    }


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
