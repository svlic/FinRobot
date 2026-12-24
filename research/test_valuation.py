"""Synthetic annual statements; no network or model calls."""

import json

import pytest

from research import analysts
from research.valuation import calculate, framework
from research.valuation.dcf import (
    DCFInputs,
    calculate_dcf,
    scenario_price,
    solve_for_implied_growth,
)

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


PEERS = {
    "multiples": {
        "A": {"date": "2025-03-31", "pe": 20, "ev_ebitda": 10, "ev_sales": 3},
        "B": {"date": "2025-03-28", "pe": 30, "ev_ebitda": 14},
        "C": {"date": "2025-03-30", "pe": 25},
        "D": {"date": "2025-03-01", "ev_sales": 8},
    }
}


@pytest.mark.parametrize(
    "selected,expected",
    [("pe", "30.00"), ("ev_ebitda", "29.80"), ("dcf", "26.32"), ("none", None)],
)
def test_one_method_for_same_company(selected, expected):
    fin = {"currency": "USD", "rows": [BASE]}
    result = calculate({}, fin, QUOTE, RATES, peers=PEERS, selected=selected)
    titles = [t["title"] for t in result["tables"]]
    assert ("基准估值" in titles) == (selected == "dcf")
    assert ("同业市盈率估值" in titles) == (selected == "pe")
    assert ("同业EV/EBITDA估值" in titles) == (selected == "ev_ebitda")
    if expected:
        assert expected + " USD" in result["summary"]
    else:
        assert "暂不给出每股估值" in result["summary"]


def test_selection_requires_cited_basis_and_eligible_inputs():
    data = {
        "profile": {},
        "financials": {"currency": "USD", "rows": [BASE]},
        "prices": QUOTE,
        "peers": PEERS,
    }
    assert set(analysts.method_options(data)) == {"dcf", "none"}
    data["plan"] = {"comparables": {k: "业务重合 [plan:1]" for k in PEERS["multiples"]}}

    def choose(method, basis):
        raw = json.dumps({"method": method, "competition": basis})
        return analysts.validate(
            "industry", raw, data, {"industry:1": {}}, {"competition": "选法"}
        )

    data["industry"] = choose("pe", "同业利润率稳定 [industry:1]")
    assert analysts.method_for(data) == "pe"
    with pytest.raises(ValueError, match="本节点网页"):
        choose("pe", "只有行情 [peers]")

    def confirm(method):
        raw = json.dumps(
            {"method": method, "forecast": "核查盈利 [quality:1]", "assumptions": RATES}
        )
        return analysts.validate(
            "quality", raw, data, {"quality:1": {}}, {"forecast": "预测"}
        )

    assert confirm("pe")["assumptions"] is None
    assert confirm("none")["method"] == "none"
    with pytest.raises(ValueError, match="只允许"):
        confirm("dcf")
    with pytest.raises(ValueError, match="method 须"):
        choose("ev_sales", "样本过期 [industry:1]")
    data["profile"] = {"industry": "Banks"}
    with pytest.raises(ValueError, match="method 须"):
        choose("ev_ebitda", "融资业务 [industry:1]")


def test_relative_uses_latest_four_quarters_or_abstains():
    quarters = [
        {"year": day, "net_income": 20, "shares": 80}
        for day in ("2024-06-30", "2024-09-30", "2024-12-31", "2025-03-31")
    ]
    fin = {"currency": "USD", "rows": [BASE], "quarters": quarters}
    result = calculate({}, fin, QUOTE, None, peers=PEERS, selected="pe")
    assert "每股估值 25.00 USD" in result["summary"]
    quarters.pop(1)
    result = calculate({}, fin, QUOTE, RATES, peers=PEERS, selected="pe")
    assert "缺少同期财报" in result["warning"] and "DCF" not in result["summary"]


@pytest.mark.parametrize(
    "change",
    [{"currency": "HKD"}, {"date": "2023-12-31"}, {"price": None}, {"price": 0}],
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
        {"row": dict(BASE, revenue=0)},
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
        {"rates": "bad"},
        {"industry": 42},
    ],
)
def test_unusable_inputs_preserve_history_without_dcf(kwargs):
    result = report(**kwargs)
    assert result["warning"] and result["tables"][0]["title"].startswith("历史")
    assert "每股价值" not in result["summary"]
    assert not any(t["title"] == "基准估值" for t in result["tables"])


@pytest.mark.parametrize(
    "financials", [None, {}, {"rows": {"latest": BASE}, "currency": "USD"}]
)
def test_no_annual_rows(financials):
    assert framework({}, financials) == "incomplete"
    result = calculate({}, financials, QUOTE, RATES)
    assert result["warning"] and not result["tables"]


@pytest.mark.parametrize("currency", [None, " ", True])
def test_unusable_currency_preserves_history_only(currency):
    financials = {"currency": currency, "rows": [BASE]}
    assert framework({}, financials) == "incomplete"
    result = calculate({}, financials, QUOTE, RATES)
    assert "币种" in result["warning"] and len(result["tables"]) == 3


@pytest.mark.parametrize("latest", [None, {"year": "2025-12-31"}])
def test_missing_latest_statement_does_not_promote_previous_year(latest):
    financials = {"currency": "USD", "rows": [BASE, latest]}
    assert framework({}, financials) == "incomplete"
    result = calculate({}, financials, QUOTE, RATES)
    assert result["tables"][0]["rows"][1][1] == "1,000.00"
    assert result["warning"] and "每股价值" not in result["summary"]


def test_optional_history_and_quote_gaps_preserve_valid_dcf():
    row = dict(BASE, net_income=10**400, ocf="bad")
    financials = {"currency": "USD", "rows": [None, row]}
    result = calculate({}, financials, None, RATES)
    assert "每股价值 26.32 USD" in result["summary"] and "行情" in result["warning"]
    assert result["tables"][0]["rows"][-1][5] == "—"
    assert result["tables"][1]["rows"][-1][1] == "—"


@pytest.mark.parametrize("nwc", [False, "invalid", float("nan"), 10**400])
def test_invalid_working_capital_is_not_assumed_zero(nwc):
    row = dict(BASE, delta_nwc=nwc)
    assert framework({}, {"currency": "USD", "rows": [row]}) == "incomplete"
    result = report(row=row)
    assert "ΔNWC" in result["warning"] and "每股价值" not in result["summary"]
    assert "缺少 ΔNWC" not in result["notes"]


@pytest.mark.parametrize("equity, shares", [(100, 0), ("bad", 100), (1e308, 0.01)])
def test_unavailable_book_value_cannot_produce_price_to_book(equity, shares):
    result = report(
        row=dict(BASE, common_equity=equity, shares=shares), industry="Banks"
    )
    assert "市净率" in result["warning"] and "市净率" not in result["summary"]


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


@pytest.mark.parametrize(
    "shares, wacc", [(0, 0.1), (1e-310, 0.1), (100, -1), (100, 0.02)]
)
def test_invalid_dcf_denominators_or_overflow_are_unavailable(shares, wacc):
    inputs = DCFInputs(
        revenue_base=1000,
        ebitda_margin=0.25,
        da_pct_revenue=0.05,
        capex_pct_revenue=0.075,
        nwc_pct_revenue=0.01,
        tax_rate=0.2,
        net_debt=20,
        shares_outstanding=shares,
    )
    with pytest.raises(ValueError):
        calculate_dcf(inputs, 0.1, wacc, 0.02)
    assert scenario_price(inputs, 0.1, wacc, 0.02) is None
    assert solve_for_implied_growth(inputs, 24, wacc, 0.02) is None
