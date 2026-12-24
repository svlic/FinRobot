"""Relative valuation screening and peer multiple calculation."""

from itertools import pairwise
from statistics import median

from .format import (
    APPLICABLE,
    METHOD_NAMES,
    _date,
    _fmt,
    _method,
    _number,
    _pct,
    _ratio,
    _statements,
)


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
        return None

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
        base, debt_val, label = bases[key]
        if len(sample) >= 2 and base and base > 0 and debt_val is not None:
            available[key] = (sample, base, debt_val, label, shares, latest["year"])
    return available


def run_relative(key, inputs, price, currency, tables, summary, warnings):
    if key not in inputs:
        warnings.append("所选方法缺少同期财报或两家有效同业，不给出估值。")
        return None
    sample, base, debt, label, shares, end = inputs[key]
    multiple = median(sample.values())
    value = _ratio(multiple * base - debt, shares)
    if not value or value <= 0:
        warnings.append("所选倍数推算的股权价值无效或非正，不给出每股估值。")
        return None
    name = METHOD_NAMES[key]
    line = (
        f"按同业{name}中位数 {_fmt(multiple)} 倍，每股估值 {_fmt(value)} {currency}。"
    )
    if price:
        line += f"相对现价差幅 {_pct(value / price - 1)}。"
    summary.append(line)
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
    return end
