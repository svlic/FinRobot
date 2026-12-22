"""Synthetic annual statements; no network or model calls."""

import json

import pytest

from research.valuation import calculate

BASE = {
    "year": "2024-12-31",
    "revenue": 1000,
    "net_income": 120,
    "ebit": 200,
    "da": 50,
    "capex": 75,
    "ocf": 190,
    "cash": 80,
    "debt": 100,
    "shares": 100,
    "delta_nwc": 10,
}
QUOTE = {"price": 24, "date": "2025-03-31", "currency": "USD"}
RATES = {"growth": 0.10, "wacc": 0.10, "terminal_growth": 0.02, "tax_rate": 0.20}


def report(row=BASE, quote=QUOTE, rates=RATES, industry="Semiconductors"):
    prior = {"year": "2023-12-31", "revenue": 800, "net_income": -50}
    data = {"currency": "USD", "rows": [prior, row]}
    result = calculate({"industry": industry}, data, quote, rates)
    json.dumps(result, allow_nan=False)
    for table in result["tables"]:
        assert isinstance(table["title"], str)
        for cells in table["rows"]:
            assert len(cells) == len(table["rows"][0])
            assert all(isinstance(cell, str) for cell in cells)
    return result


def test_forward_reverse_and_sensitivity_reconcile():
    # Growth = WACC, so each discounted explicit cash flow equals the base FCFF.
    pv = (200 * 0.8 + 50 - 75 - 10) * 5
    terminal_pv = (200 * 0.8 + 50 - 50 * 1.02) * 1.02 / (0.10 - 0.02)
    price = (pv + terminal_pv - (100 - 80)) / 100
    result = report(quote=dict(QUOTE, price=price))
    assert "warning" not in result
    profits, flows, _, multiples, forecast, bridge, scenarios, grid = [
        t["rows"] for t in result["tables"]
    ]
    assert profits[-1][2] == "25.00%"
    assert profits[-1][6] == "—"  # no growth on negative earnings
    assert flows[-1][4] == "115.00"
    assert multiples[-1][-2] == f"{price * 100 / 120:.2f}"
    assert len(forecast) == 6 and all(r[-1] == "125.00" for r in forecast[1:])
    values = dict(bridge)
    assert values["终值现值"] == f"{terminal_pv:,.2f}"
    assert values["每股价值（USD）"] == scenarios[2][2] == grid[2][2] == f"{price:.2f}"
    assert values["隐含收入年增"] == "10.00%"
    assert values["反算股价（USD）"] == f"{price:.2f}"
    assert float(scenarios[1][2]) < price < float(scenarios[3][2])
    assert float(grid[1][2]) > price > float(grid[3][2])


@pytest.mark.parametrize(
    "change", [{"currency": "HKD"}, {"date": "2023-12-31"}, {"price": None}]
)
def test_no_market_comparison_on_incompatible_quotes(change):
    result = report(quote=QUOTE | change)
    assert result["warning"] and "每股价值" in result["summary"]
    assert "隐含" not in result["summary"]
    assert not any(t["title"].startswith("现价倍数") for t in result["tables"])
    assert all(r[-1] == "—" for r in result["tables"][-2]["rows"][1:])


@pytest.mark.parametrize(
    "kwargs",
    [
        {"row": dict(BASE, shares=0)},
        {"row": dict(BASE, cash=None)},
        {"row": dict(BASE, debt=float("inf"))},
        {"row": dict(BASE, debt=5000)},
        {"row": dict(BASE, ebit=-5, ocf=None)},
        {"industry": "Banks - Regional"},
        {"rates": dict(RATES, growth=10)},
        {"rates": dict(RATES, tax_rate=float("nan"))},
        {"rates": dict(RATES, wacc=0.02)},
        {"rates": {}},
    ],
)
def test_unusable_inputs_preserve_history_without_dcf(kwargs):
    result = report(**kwargs)
    assert result["warning"] and result["tables"][0]["title"].startswith("历史")
    assert "每股价值" not in result["summary"]
    assert not any(t["title"] == "基准估值" for t in result["tables"])


def test_bank_book_value_requires_same_currency_for_price_comparison():
    result = report(
        row=dict(BASE, common_equity=1250, ebit=None),
        quote=dict(QUOTE, currency="HKD"),
        industry="Banks - Regional",
        rates=None,
    )
    assert "每股普通股净资产 12.50 USD" in result["summary"]
    assert "市净率" not in result["summary"] and "币种" in result["warning"]


@pytest.mark.parametrize("ocf", [75, 190])
def test_nonpositive_ebit_does_not_imply_cash_burn(ocf):
    result = report(row=dict(BASE, ebit=-5, ocf=ocf))
    assert "自由现金流非负" in result["summary"]
    assert "个月" not in result["summary"] and "未做 DCF" in result["notes"]
    assert not any(t["title"] == "基准估值" for t in result["tables"])


def test_disclose_missing_working_capital_and_unsolved_reverse():
    result = report(row=dict(BASE, delta_nwc=None), quote=dict(QUOTE, price=99999))
    assert "缺少 ΔNWC" in result["notes"]
    assert "反向 DCF" in result["warning"]
    assert "隐含" not in result["summary"]
    assert "每股价值" in result["summary"]
