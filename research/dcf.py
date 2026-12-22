"""Five-year, year-end FCFF model adapted from FinRobot V2."""

from dataclasses import dataclass
from math import isclose, isfinite

from pydantic import BaseModel, Field


class DCFInputs(BaseModel):
    revenue_base: float
    ebitda_margin: float = Field(ge=0, le=1)
    da_pct_revenue: float = Field(ge=0, le=0.5)
    capex_pct_revenue: float = Field(ge=0, le=1)
    nwc_pct_revenue: float = Field(ge=-0.2, le=0.5)
    tax_rate: float
    net_debt: float
    shares_outstanding: float


@dataclass
class DCFResult:
    projected_revenue: list[float]
    projected_ebitda: list[float]
    projected_fcf: list[float]
    pv_fcf_total: float
    terminal_fcf: float
    terminal_value: float
    pv_terminal: float
    enterprise_value: float
    equity_value: float
    implied_price: float


def calculate_dcf(inputs: DCFInputs, growth: float, wacc: float, g: float) -> DCFResult:
    if not isfinite(inputs.shares_outstanding) or inputs.shares_outstanding <= 0:
        raise ValueError("Invalid share count")
    if not isfinite(wacc) or wacc <= -1:
        raise ValueError("Invalid discount rate")
    revenue, ebitda, fcfs = [], [], []
    sales = inputs.revenue_base
    for _ in range(5):
        sales *= 1 + growth
        revenue.append(sales)
        ebitda.append(sales * inputs.ebitda_margin)
        da = sales * inputs.da_pct_revenue
        fcfs.append(
            (ebitda[-1] - da) * (1 - inputs.tax_rate)
            + da
            - sales * inputs.capex_pct_revenue
            - sales * inputs.nwc_pct_revenue
        )
    pv = sum(fcf / (1 + wacc) ** t for t, fcf in enumerate(fcfs, 1))

    # Steady state: exclude acquisition amortization and assume no ΔNWC.
    da = sales * min(inputs.da_pct_revenue, inputs.capex_pct_revenue)
    terminal_fcf = (ebitda[-1] - da) * (1 - inputs.tax_rate) + da - da * (1 + g)
    if terminal_fcf <= 0 or wacc - g < 0.015:
        raise ValueError("Invalid Gordon perpetuity")
    terminal_value = terminal_fcf * (1 + g) / (wacc - g)
    pv_terminal = terminal_value / (1 + wacc) ** len(fcfs)
    enterprise = pv + pv_terminal
    equity = enterprise - inputs.net_debt
    implied_price = equity / inputs.shares_outstanding
    if not isfinite(implied_price):
        raise ValueError("Non-finite implied price")
    # Reverse DCF needs signed prices at the bracket endpoints.
    return DCFResult(
        projected_revenue=revenue,
        projected_ebitda=ebitda,
        projected_fcf=fcfs,
        pv_fcf_total=pv,
        terminal_fcf=terminal_fcf,
        terminal_value=terminal_value,
        pv_terminal=pv_terminal,
        enterprise_value=enterprise,
        equity_value=equity,
        implied_price=implied_price,
    )


def scenario_price(inputs, growth, wacc, g):
    try:
        result = calculate_dcf(inputs, growth, wacc, g)
    except ValueError:
        return None
    return result.implied_price if result.equity_value > 0 else None


def solve_for_implied_growth(inputs, target, wacc, g):
    def price(rate):
        return calculate_dcf(inputs, rate, wacc, g).implied_price

    lo, hi = -0.5, 1.0
    try:
        if not price(lo) <= target <= price(hi):
            return None
        while hi - lo >= 1e-10:
            mid = (lo + hi) / 2
            computed = price(mid)
            if computed < target:
                lo = mid
            else:
                hi = mid
    except ValueError:
        return None
    return (mid, computed) if isclose(computed, target, rel_tol=1e-7) else None
