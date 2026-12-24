"""Shared valuation formatting, statement normalization, and method classification."""

from datetime import date
from itertools import pairwise
from math import isfinite

BOUNDS = {
    "growth": (-0.30, 0.50),
    "wacc": (0.07, 0.25),
    "terminal_growth": (0, 0.04),
    "tax_rate": (0, 0.50),
}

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


def _eligible_quarters(quarters, quote=None):
    return [
        q
        for q in quarters or ()
        if isinstance(q, dict)
        and _date(q.get("year"))
        and (not quote or q["year"] <= str(quote))
    ]


def _consecutive_quarters(window, quote=None):
    dates = [_date(q.get("year")) for q in window]
    if not dates or not all(dates):
        return False
    if quote and (quote - dates[-1]).days > 135:
        return False
    return all(75 <= (b - a).days <= 107 for a, b in pairwise(dates))


def _dcf_issue(row):
    required = ("revenue", "ebit", "da", "capex", "shares", "cash", "debt")
    missing = [k for k in required if _number(row.get(k)) is None]
    if missing:
        return f"最新财年缺少 {', '.join(missing)}，不做 DCF。"
    if row["revenue"] <= 0 or row["shares"] <= 0 or min(row["cash"], row["debt"]) < 0:
        return "收入、股数须为正且现金和债务不能为负，不做 DCF。"
    if row.get("delta_nwc") is not None and _number(row["delta_nwc"]) is None:
        return "最新财年 ΔNWC 数值无效，不做 DCF。"
    return None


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


def framework(profile, financials):
    currency, rows = _statements(financials)
    if not currency or not rows or not _date(rows[-1].get("year")):
        return "incomplete"
    return _method(profile, rows[-1])
