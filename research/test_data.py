import asyncio
import json
from types import SimpleNamespace

import pandas as pd
import pytest

from research import data


@pytest.fixture(autouse=True)
def isolated_cache(monkeypatch):
    monkeypatch.setattr(data, "_CACHE", {})


def test_search_aliases_and_ambiguity():
    assert asyncio.run(data.search("美光"))[0]["symbol"] == "MU"
    assert asyncio.run(data.search("英伟"))[0]["symbol"] == "NVDA"
    assert asyncio.run(data.search(" mU "))[0]["symbol"] == "MU"
    assert asyncio.run(data.search("00700.hk")) == asyncio.run(data.search("腾讯"))
    assert {r["symbol"] for r in asyncio.run(data.search("谷歌"))} == {"GOOG", "GOOGL"}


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
            {older: [1e6, 0, 3e6, None], latest: [2e6, 0, 4e6, 16e6]},
            index=[
                "Cash And Cash Equivalents",
                "Total Debt",
                "Ordinary Shares Number",
                "Common Stock Equity",
            ],
        ),
    )
    monkeypatch.setattr(data.yf, "Ticker", lambda _: ticker)
    result = asyncio.run(data.fetch("financials", "NVDA"))
    first, last = result["rows"]
    assert (
        first["year"] == "2024-01-31" and first["capex"] is None and result["warning"]
    )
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
        "common_equity": 16,
        "delta_nwc": 1,
    }
    json.dumps(result, allow_nan=False)


def test_prices_exclude_unconfirmed_close_and_nonfinite(monkeypatch):
    days = pd.date_range(
        end=pd.Timestamp.now(tz="America/New_York").normalize(), periods=3
    )
    ticker = SimpleNamespace(
        history_metadata={"currency": "USD"},
        history=lambda **_: pd.DataFrame(
            {"Close": [120, float("nan"), 130]}, index=days
        ),
    )
    monkeypatch.setattr(data.yf, "Ticker", lambda _: ticker)
    result = asyncio.run(data.fetch("prices", "NVDA"))
    assert result["history"] == [[days[0].date().isoformat(), 120]]
    assert [result["date"], result["price"]] == result["history"][-1]
    assert result["technicals"] == []


def test_price_windows_exclude_today_and_use_prior_volume(monkeypatch):
    days = pd.date_range(end=pd.Timestamp.now().normalize(), periods=22)
    frame = pd.DataFrame(
        {
            "Close": list(range(10, 31)) + [900],
            "High": list(range(11, 31)) + [60, 905],
            "Low": list(range(9, 29)) + [3, 2],
            "Volume": list(range(1, 21)) + [42, 1000],
        },
        index=days,
    )
    ticker = SimpleNamespace(
        history_metadata={"currency": "USD"}, history=lambda **_: frame
    )
    monkeypatch.setattr(data.yf, "Ticker", lambda _: ticker)
    rows = data._prices("MU")["technicals"]
    assert [row[1] for row in rows[1:]] == ["25.50", "20.50", "9.00", "30.00", "42"]
    assert rows[3][2] == days[0].date().isoformat()
    assert "4.00 倍" in rows[-1][2]
    frame.loc[days[4], "Volume"] = float("nan")
    assert data._prices("MU")["technicals"] == rows[:-1]


def test_error_not_cached(monkeypatch):
    calls = []

    async def load(kind, symbol):
        calls.append((kind, symbol))
        if len(calls) == 1:
            raise TimeoutError
        return {"source": "test", "rows": [1]}

    monkeypatch.setattr(data, "_real", load)
    with pytest.raises(TimeoutError):
        asyncio.run(data.fetch("financials", "MU"))

    async def concurrent():
        return await asyncio.gather(
            *(data.fetch("financials", sym) for sym in ("mu", "MU"))
        )

    first, second = asyncio.run(concurrent())
    first["rows"].clear()
    assert second["rows"] == asyncio.run(data.fetch("financials", "MU"))["rows"] == [1]
    assert len(calls) == 2
