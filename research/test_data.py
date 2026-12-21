import asyncio
import json
from datetime import date
from types import SimpleNamespace

import pandas as pd
import pytest

from research import data


@pytest.fixture(autouse=True)
def isolated_cache(monkeypatch):
    monkeypatch.setattr(data, "_CACHE", {})


def test_search_aliases_and_ambiguity():
    assert asyncio.run(data.search("美光", True))[0]["symbol"] == "MU"
    assert asyncio.run(data.search("英伟", True))[0]["symbol"] == "NVDA"
    assert asyncio.run(data.search(" mU ", True))[0]["symbol"] == "MU"
    assert asyncio.run(data.search("腾讯", True)) == []
    assert asyncio.run(data.search("00700.hk", False)) == asyncio.run(data.search("腾讯", False))
    assert {r["symbol"] for r in asyncio.run(data.search("谷歌", False))} == {"GOOG", "GOOGL"}


@pytest.mark.parametrize("symbol", ["NVDA", "MU"])
def test_mock_contract(symbol):
    kinds = ["profile", "financials", "prices", "news", "peers", "consensus"]
    results = {kind: asyncio.run(data.fetch(kind, symbol, True)) for kind in kinds}
    for result in results.values():
        assert "虚构" in result["source"]
        date.fromisoformat(result["date"])
    prices = results["prices"]
    assert prices["history"][-1] == [prices["date"], prices["price"]]
    assert set(results["profile"]["peers"]) <= results["peers"].keys()
    assert all(row["capex"] > 0 for row in results["financials"]["rows"])
    json.dumps(results, allow_nan=False)


def test_yahoo_annual_units_signs_and_missing_values(monkeypatch):
    latest, older, empty = pd.to_datetime(["2025-01-31", "2024-01-31", "2023-01-31"])
    ticker = SimpleNamespace(
        info={"symbol": "NVDA", "quoteType": "EQUITY", "financialCurrency": "USD"},
        income_stmt=pd.DataFrame(
            {latest: [12e6, -1e6, 0], older: [10e6, 2e6, 3e6], empty: [None] * 3},
            index=["Total Revenue", "Net Income", "EBIT"],
        ),
        cashflow=pd.DataFrame(
            {latest: [-2e6, -1e6, 4e6, 1e6]},
            index=[
                "Capital Expenditure",
                "Change In Working Capital",
                "Operating Cash Flow",
                "Depreciation And Amortization",
            ],
        ),
        balance_sheet=pd.DataFrame(
            {older: [1e6, 0, 3e6], latest: [2e6, 0, 4e6]},
            index=["Cash And Cash Equivalents", "Total Debt", "Ordinary Shares Number"],
        ),
    )
    monkeypatch.setattr(data.yahoo, "_make_ticker", lambda _: ticker)
    result = asyncio.run(data.fetch("financials", "NVDA", False))
    first, last = result["rows"]
    assert first["year"] == "2024-01-31" and first["capex"] is None and result["warning"]
    assert result["date"] == last["year"] == "2025-01-31"
    assert last == {
        "year": result["date"],
        "revenue": 12,
        "net_income": -1,
        "ebit": 0,
        "da": 1,
        "capex": 2,
        "ocf": 4,
        "cash": 2,
        "debt": 0,
        "shares": 4,
        "delta_nwc": 1,
    }
    json.dumps(result, allow_nan=False)


def test_prices_exclude_unconfirmed_close_and_nonfinite(monkeypatch):
    days = pd.date_range(end=pd.Timestamp.now(tz="America/New_York").normalize(), periods=3)
    ticker = SimpleNamespace(
        history_metadata={"currency": "USD"},
        history=lambda **_: pd.DataFrame({"Close": [120, float("nan"), 130]}, index=days),
    )
    monkeypatch.setattr(data.yahoo, "_make_ticker", lambda _: ticker)
    result = asyncio.run(data.fetch("prices", "NVDA", False))
    assert result["history"] == [[days[0].date().isoformat(), 120]]
    assert [result["date"], result["price"]] == result["history"][-1]


def test_error_not_cached_or_replaced_by_mock(monkeypatch):
    calls = []

    async def load(kind, symbol):
        calls.append((kind, symbol))
        if len(calls) == 1:
            raise TimeoutError
        return {"source": "test", "rows": [1]}

    monkeypatch.setattr(data, "_real", load)
    with pytest.raises(TimeoutError):
        asyncio.run(data.fetch("financials", "MU", False))

    async def concurrent():
        return await asyncio.gather(*(data.fetch("financials", sym, False) for sym in ("mu", "MU")))

    first, second = asyncio.run(concurrent())
    first["rows"].clear()
    assert second["rows"] == asyncio.run(data.fetch("financials", "MU", False))["rows"] == [1]
    assert len(calls) == 2
