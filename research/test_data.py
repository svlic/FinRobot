import asyncio
import json
from types import SimpleNamespace

import pandas as pd
import pytest

from research import data, workflow


@pytest.fixture(autouse=True)
def isolated_cache(monkeypatch):
    monkeypatch.setattr(data, "_CACHE", {})
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)


def test_search_aliases_and_ambiguity():
    assert asyncio.run(data.search("美光"))[0]["symbol"] == "MU"
    assert asyncio.run(data.search("英伟"))[0]["symbol"] == "NVDA"
    assert asyncio.run(data.search(" mU "))[0]["symbol"] == "MU"
    assert asyncio.run(data.search("00700.hk")) == asyncio.run(data.search("腾讯"))
    assert {r["symbol"] for r in asyncio.run(data.search("谷歌"))} == {"GOOG", "GOOGL"}


def test_search_skips_malformed_quotes(monkeypatch):
    good = {"quoteType": "EQUITY", "symbol": "ORCL", "longname": "Oracle"}
    quotes = [None, 1, dict(good, symbol=12), dict(good, longname=[1]), good]
    monkeypatch.setattr(
        data.yf, "Search", lambda *a, **kw: SimpleNamespace(quotes=quotes)
    )
    assert asyncio.run(data.search("oracle")) == [
        {"symbol": "ORCL", "name": "Oracle", "market": None}
    ]


@pytest.mark.parametrize("bad_time", ["bad", True, -1, float("nan"), 10**100, {}])
def test_peer_faults_only_retry_bad_quotes(monkeypatch, bad_time):
    calls = []

    def ticker(code):
        calls.append(code)
        info = {
            "symbol": code,
            "quoteType": "EQUITY",
            "regularMarketTime": 1704067200,
            "trailingPE": 12,
            "forwardPE": 9,
        }
        if calls.count(code) == 1:
            if code == "AVGO":
                info["regularMarketTime"] = bad_time
            elif code == "INTC":
                info["forwardPE"] = 10**400
        return SimpleNamespace(info=info)

    monkeypatch.setattr(data.yf, "Ticker", ticker)
    partial = asyncio.run(data.fetch("peers", "NVDA"))
    assert partial["warning"] and "AVGO" not in partial
    assert partial["AMD"].startswith("2024-01-01 UTC")
    assert "12.00 倍" in partial["INTC"] and "暂无" in partial["INTC"]
    recovered = asyncio.run(data.fetch("peers", "NVDA"))
    assert "warning" not in recovered and "AVGO" in recovered
    assert calls.count("AMD") == 1


def test_incomplete_company_quote_does_not_block_refresh(monkeypatch):
    quote = {
        "symbol": "MU",
        "quoteType": "EQUITY",
        "longName": {},
        "shortName": "Micron",
        "financialCurrency": "USD",
        "exchange": "NASDAQ",
        "industry": "Semiconductors",
        "longBusinessSummary": 17,
        "currency": [],
        "targetMeanPrice": 45,
        "numberOfAnalystOpinions": 4,
        "epsCurrentYear": 1,
        "forwardEps": 2,
    }
    monkeypatch.setattr(data.yf, "Ticker", lambda _: SimpleNamespace(info=quote.copy()))
    profile = asyncio.run(data.fetch("profile", "MU"))
    assert profile["name"] == "Micron" and profile["warning"]
    assert profile["memory_producer"] and {"000660.KS", "005930.KS"} <= set(
        profile["peers"]
    )
    quote["longBusinessSummary"] = "Memory products"
    assert asyncio.run(data.fetch("profile", "MU"))["summary"] == "Memory products"
    assert asyncio.run(data.fetch("consensus", "MU"))["warning"]
    quote["currency"] = "USD"
    consensus = asyncio.run(data.fetch("consensus", "MU"))
    assert consensus["报价币种"] == "USD" and "estimates" not in consensus


def test_consensus_requires_annual_end_date_and_metric_currency(monkeypatch):
    annual = {
        "period": "0y",
        "endDate": "2027-01-31",
        "earningsEstimate": {"earningsCurrency": "USD", "avg": {"raw": -1.5}},
        "revenueEstimate": {"revenueCurrency": "USD", "avg": {"raw": 42e6}},
    }
    trend = [
        dict(
            annual,
            period="+1y",
            endDate="2028-01-31",
            earningsEstimate={"avg": {"raw": 0}},
        ),
        dict(annual, period="0q"),
        dict(annual, endDate="2026-02-29"),
        dict(annual, endDate=None),
        dict(annual, revenueEstimate={"revenueCurrency": "EUR", "avg": {"raw": 10}}),
        dict(annual, earningsEstimate=None, revenueEstimate={"avg": {"raw": 10}}),
        annual,
    ]
    module = {"trend": trend, "defaultMethodology": "nongaap"}
    ticker = SimpleNamespace(
        info={"symbol": "NVDA", "quoteType": "EQUITY", "currency": "HKD"},
        _analysis=SimpleNamespace(_fetch_earnings_trend=lambda: module),
    )
    monkeypatch.setattr(data.yf, "Ticker", lambda _: ticker)
    result = asyncio.run(data.fetch("consensus", "NVDA"))
    workflow.check_snapshot("consensus", result)
    current, following = result["estimates"]
    assert current["year"] == 2027 and current["currency"] == "USD"
    assert current["eps"] == -1.5 and current["revenue"] == 42
    assert "non-GAAP" in current["basis"] and "2027-01-31" in current["basis"]
    assert following["year"] == 2028 and "eps" not in following
    assert following["revenue"] == 42 and following["currency"] == "USD"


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
    ticker.income_stmt.loc["Gross Profit"] = [-2e6, None, None]
    ticker.balance_sheet.loc["Inventory"] = [float("inf"), 5e6]
    monkeypatch.setattr(data.yf, "Ticker", lambda _: ticker)
    result = asyncio.run(data.fetch("financials", "NVDA"))
    first, last = result["rows"]
    assert "gross_profit" not in first and "inventory" not in first
    assert (
        first["year"] == "2024-01-31" and first["capex"] is None and result["warning"]
    )
    assert result["date"] == last["year"] == "2025-01-31"
    assert last == {
        "year": result["date"],
        "revenue": 12,
        "gross_profit": -2,
        "inventory": 5,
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


def test_sec_extends_only_matching_annual_history(monkeypatch):
    income = pd.DataFrame(
        {"2024-08-31": [10e6], "2025-08-31": [11e6]}, index=["Revenue"]
    )
    monkeypatch.setattr(
        data.yf, "Ticker", lambda _: SimpleNamespace(income_stmt=income)
    )
    yahoo = data._financials("MU", "USD")
    fact = {
        "form": "10-K",
        "fp": "FY",
        "start": "2022-09-02",
        "end": "2023-08-31",
        "filed": "2023-10-01",
        "val": 8e6,
    }
    overlap = dict(fact, start="2023-09-01", end="2024-08-29", val=10e6)
    facts = {
        "Revenues": {
            "units": {
                "USD": [
                    fact,
                    overlap,
                    dict(fact, filed="2024-10-01", val=9e6),
                    dict(fact, filed="2025-10-01", start="2023-06-01"),
                    dict(fact, filed="2026-10-01", form="10-Q"),
                ]
            }
        },
        "GrossProfit": {"units": {"USD": [dict(fact, val=-1e6)]}},
        "InventoryNet": {"units": {"USD": [dict(fact, val=2e6)]}},
    }

    def respond(request):
        assert request.headers["user-agent"] == "Test analyst@example.org"
        if request.url.host == "www.sec.gov":
            return data.httpx.Response(200, json={"0": {"ticker": "MU", "cik_str": 42}})
        assert request.url.path.endswith("CIK0000000042.json")
        return data.httpx.Response(200, json={"cik": 42, "facts": {"us-gaap": facts}})

    client = data.httpx.Client
    monkeypatch.setattr(
        data.httpx,
        "Client",
        lambda **kw: client(transport=data.httpx.MockTransport(respond), **kw),
    )
    monkeypatch.setenv("SEC_USER_AGENT", "Test analyst@example.org")
    result = data._financials("MU", "USD")
    workflow.check_snapshot("financials", result)
    old, *recent = result["rows"]
    assert recent == yahoo["rows"] and result["date"] == yahoo["date"]
    assert "SEC" in result["source"] and old["year"] == "2023-08-31"
    assert (old["revenue"], old["gross_profit"], old["inventory"]) == (9, -1, 2)
    assert old["net_income"] is None and old["ebit"] is None
    overlap["val"] = 99e6
    assert data._financials("MU", "USD") == yahoo

    def timeout(**kwargs):
        raise data.httpx.ReadTimeout("SEC unavailable")

    monkeypatch.setattr(data.httpx, "Client", timeout)
    assert data._financials("MU", "USD") == yahoo


@pytest.mark.parametrize("missing", ["cashflow", "balance_sheet", "both"])
def test_statement_fault_keeps_income_and_other_statement(monkeypatch, missing):
    class Ticker:
        income_stmt = pd.DataFrame(
            {"2024": [1e6, 0, 0], "2025": [2e6, 1e6, 1e6]},
            index=["Revenue", "Net Income", "EBIT"],
        )

        @property
        def cashflow(self):
            if missing in ("cashflow", "both"):
                raise TimeoutError
            return pd.DataFrame(
                {year: [3e6, 0, -1e6] for year in self.income_stmt},
                index=["Operating Cash Flow", "Depreciation", "Capital Expenditure"],
            )

        @property
        def balance_sheet(self):
            if missing in ("balance_sheet", "both"):
                raise RuntimeError
            return pd.DataFrame(
                {year: [0, 1e6, 2e6] for year in self.income_stmt},
                index=[
                    "Total Debt",
                    "Cash And Cash Equivalents",
                    "Ordinary Shares Number",
                ],
            )

    ticker = Ticker()
    ticker.info = {"symbol": "MU", "quoteType": "EQUITY", "financialCurrency": "USD"}
    monkeypatch.setattr(data.yf, "Ticker", lambda _: ticker)
    result = asyncio.run(data.fetch("financials", "MU"))
    first, last = result["rows"]
    assert (first["net_income"], last["revenue"]) == (0, 2)
    assert ("现金流量表" in result["warning"]) == (missing != "balance_sheet")
    assert ("资产负债表" in result["warning"]) == (missing != "cashflow")
    assert last["ocf"] == (3 if missing == "balance_sheet" else None)
    assert last["debt"] == (0 if missing == "cashflow" else None)
    missing = None
    assert "warning" not in asyncio.run(data.fetch("financials", "MU"))


@pytest.mark.parametrize("income", [None, pd.DataFrame(), pd.DataFrame({"2025": [1]})])
def test_income_is_required(monkeypatch, income):
    ticker = SimpleNamespace(income_stmt=income)
    monkeypatch.setattr(data.yf, "Ticker", lambda _: ticker)
    with pytest.raises(ValueError, match="年度财报"):
        data._financials("MU", "USD")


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


@pytest.mark.parametrize(
    "metadata",
    [
        None,
        [],
        {"currency": [], "currentTradingPeriod": None},
        {"currentTradingPeriod": {"regular": 1}},
        TimeoutError(),
    ],
)
def test_unavailable_price_metadata_keeps_only_past_days(monkeypatch, metadata):
    days = pd.date_range(
        end=pd.Timestamp.now(tz="America/New_York").normalize(), periods=2
    )

    class Ticker:
        def history(self, **kwargs):
            return pd.DataFrame({"Close": [10, 20]}, index=days)

        @property
        def history_metadata(self):
            if isinstance(metadata, Exception):
                raise metadata
            return metadata

    monkeypatch.setattr(data.yf, "Ticker", lambda _: Ticker())
    result = asyncio.run(data.fetch("prices", "MU"))
    assert result["price"] == 10 and result["currency"] is None and result["warning"]
    assert ("prices", "MU") not in data._CACHE


def test_only_confirmed_same_session_close_in_exchange_timezone(monkeypatch):
    today = pd.Timestamp.now(tz="Pacific/Kiritimati").normalize()
    yesterday = today - pd.Timedelta(days=1)
    regular = {}
    ticker = SimpleNamespace(
        history_metadata={
            "currency": "USD",
            "currentTradingPeriod": {"regular": regular},
        },
        history=lambda **_: pd.DataFrame({"Close": [10, 20]}, index=[yesterday, today]),
    )
    monkeypatch.setattr(data.yf, "Ticker", lambda _: ticker)
    for end in [
        yesterday,
        pd.Timestamp.now(tz="UTC") + pd.Timedelta(minutes=10),
        10**100,
        pd.NaT,
    ]:
        regular["end"] = end
        assert data._prices("MU")["price"] == 10
    for end in [today.tz_convert("UTC").to_pydatetime(), int(today.timestamp())]:
        regular["end"] = end
        assert data._prices("MU")["price"] == 20


def test_bad_and_duplicate_bars_do_not_extend_windows(monkeypatch):
    days = pd.date_range(end=pd.Timestamp.now(tz="UTC").normalize(), periods=10)
    frame = pd.DataFrame(
        {"Close": [*range(10, 20), 88, -1, 90, 91, 92, True]},
        index=[
            *days[::-1],
            days[2],
            days[2],
            pd.NaT,
            "bad",
            days[-1] + pd.Timedelta(days=1),
            days[1],
        ],
    )
    ticker = SimpleNamespace(
        history_metadata={"currency": "USD"}, history=lambda **_: frame
    )
    monkeypatch.setattr(data.yf, "Ticker", lambda _: ticker)
    result = asyncio.run(data.fetch("prices", "MU"))
    assert [price for _, price in result["history"]] == [
        19,
        18,
        88,
        16,
        15,
        14,
        13,
        12,
        11,
    ]
    assert result["technicals"] == [] and result["warning"]
    assert ("prices", "MU") not in data._CACHE


def test_price_windows_exclude_today_and_use_prior_volume(monkeypatch):
    days = pd.date_range(end=pd.Timestamp.now().normalize(), periods=22)
    frame = pd.DataFrame(
        {
            "Close": list(range(10, 31)) + [900],
            "Open": list(range(10, 31)) + [900],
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
    snapshot = data._prices("MU")
    assert len(snapshot["recent"]) == 20 and snapshot["recent"][-1]["Close"] == 30
    assert max(snapshot["monthly_volume"].values()) <= 42
    rows = snapshot["technicals"]
    assert [row[1] for row in rows[1:]] == ["25.50", "20.50", "9.00", "30.00", "42"]
    assert rows[3][2] == days[0].date().isoformat()
    assert "4.00 倍" in rows[-1][2]
    frame.loc[days[4], "Volume"] = float("nan")
    assert data._prices("MU")["technicals"] == rows[:-1]


def test_error_not_cached(monkeypatch):
    calls = []
    clock = 100
    monkeypatch.setattr(data, "monotonic", lambda: clock)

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
    clock += 299
    assert second["rows"] == asyncio.run(data.fetch("financials", "MU"))["rows"] == [1]
    assert len(calls) == 2
    clock += 1
    asyncio.run(data.fetch("financials", "MU"))
    assert len(calls) == 3
