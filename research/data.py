"""Yahoo Finance snapshots with optional SEC history. Statements in millions."""

import asyncio
import itertools
import os
import re
import tempfile
from collections.abc import Mapping
from copy import deepcopy
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from math import isfinite
from pathlib import Path
from statistics import mean, median
from time import monotonic
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import pandas as pd
import yfinance as yf

try:
    yf.set_tz_cache_dir(str(Path(tempfile.gettempdir()) / "yf_cache"))
except (AttributeError, OSError, TypeError):
    pass  # Cache configuration is optional for offline use.

_NAMES = {
    "NVDA": "英伟达 NVIDIA",
    "MU": "美光科技 Micron Technology",
    "AAPL": "苹果 Apple",
    "MSFT": "微软 Microsoft",
    "AMD": "超威半导体 AMD",
    "INTC": "英特尔 Intel",
    "AVGO": "博通 Broadcom",
    "TSLA": "特斯拉 Tesla",
    "AMZN": "亚马逊 Amazon",
    "META": "脸书 Meta",
    "GOOGL": "谷歌 Alphabet A",
    "GOOG": "谷歌 Alphabet C",
    "TSM": "台积电 TSMC",
    "BABA": "阿里巴巴 Alibaba",
    "9988.HK": "阿里巴巴 Alibaba",
    "0700.HK": "腾讯控股 Tencent",
}
_STORAGE = ("MU", "WDC", "STX", "SNDK")
MEMORY = ("MU", "000660.KS", "005930.KS")
_PEERS = {
    "NVDA": ["AMD", "AVGO"],
    "AMD": ["NVDA", "INTC", "AVGO"],
    "MSFT": ["GOOGL", "AMZN", "ORCL"],
    "AAPL": ["MSFT", "GOOGL", "DELL"],
    "TSLA": ["GM", "F", "RIVN"],
    "0700.HK": ["9988.HK", "3690.HK"],
}
_CACHE = {}
_PENDING = {}
CN = timezone(timedelta(hours=8))


def _now():
    return datetime.now(CN)


def _today():
    return _now().date().isoformat()


async def _cached(kind, key, load):
    """Share in-flight Yahoo calls; never persist errors or partial responses."""
    slot = (kind, key)
    expires, value = _CACHE.get(slot, (0, None))
    if monotonic() < expires:
        return value
    pending = (asyncio.get_running_loop(), slot)

    def complete(task):
        _PENDING.pop(pending, None)
        if task.cancelled() or task.exception():
            return
        result = task.result()
        if result and not (isinstance(result, dict) and result.get("warning")):
            if len(_CACHE) >= 256:
                _CACHE.pop(next(iter(_CACHE)))
            _CACHE[slot] = monotonic() + 300, result

    if pending not in _PENDING:
        _PENDING[pending] = asyncio.create_task(load())
        _PENDING[pending].add_done_callback(complete)
    return await asyncio.shield(_PENDING[pending])


def _symbol(key):
    if re.fullmatch(r"\d{1,5}\.HK", key):
        return f"{int(key[:-3]):04d}.HK"
    symbol = key.strip().upper()
    if not re.fullmatch(r"[A-Z0-9.-]{1,12}", symbol):
        raise ValueError(
            f"Invalid ticker '{key}'. Use A-Z/0-9/./- up to 12 chars, e.g. AAPL or BRK.B"
        )
    # Yahoo uses BRK-B for share classes but keeps exchange suffixes like RIO.L.
    return re.sub(r"^([A-Z][A-Z0-9]{0,5})\.([AB])$", r"\1-\2", symbol)


def _lookup(key):
    quotes = yf.Search(key, max_results=8, news_count=0, timeout=5).quotes
    results = []
    for quote in quotes:
        if not isinstance(quote, Mapping) or _text(quote.get("quoteType")) != "EQUITY":
            continue
        name = _text(quote.get("longname")) or _text(quote.get("shortname"))
        if not name or not _text(quote.get("symbol")):
            continue
        try:
            symbol = _symbol(quote["symbol"])
        except ValueError:
            continue
        results.append(
            {
                "symbol": symbol,
                "name": name,
                "market": _text(quote.get("exchDisp")) or _text(quote.get("exchange")),
            }
        )
    return results


async def search(query: str) -> list[dict]:
    key = query.strip().upper()
    if not key or len(key) > 100:
        return []
    try:
        key = _symbol(key)
    except ValueError:
        pass  # free text company name
    local = []
    for code, name in _NAMES.items():
        if code.startswith(key) or key in name.upper():
            market = "港股" if code.endswith(".HK") else "美股"
            local.append({"symbol": code, "name": name, "market": market})
    local.sort(key=lambda item: item["symbol"] != key)
    if key in _NAMES or (local and not key.isascii()):
        return local
    try:
        matches = await _cached("search", key, lambda: asyncio.to_thread(_lookup, key))
    except Exception:
        if not local:
            raise
        return local
    found = {item["symbol"]: item for item in matches + local}
    return deepcopy(sorted(found.values(), key=lambda item: item["symbol"] != key)[:8])


def _peers(symbol):
    if symbol in MEMORY:
        return [peer for peer in MEMORY if peer != symbol] + ["SNDK"]
    if symbol in _STORAGE:
        return [peer for peer in _STORAGE if peer != symbol]
    return _PEERS.get(symbol, [])


def _text(value):
    return (value.strip() or None) if isinstance(value, str) else None


def _safe_float(value):
    if pd.api.types.is_bool(value):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if isfinite(number) else None


def _unix_time(value):
    seconds = _safe_float(value)
    if seconds is None or seconds <= 0:
        return None
    try:
        return datetime.fromtimestamp(seconds, UTC)
    except (ValueError, OSError, OverflowError):
        return None


def _quote(symbol):
    info = yf.Ticker(symbol).info
    if (
        not isinstance(info, Mapping)
        or _text(info.get("symbol")) != symbol
        or _text(info.get("quoteType")) != "EQUITY"
    ):
        raise ValueError(f"Yahoo Finance 未确认股票 {symbol}")
    return info


async def _info(symbol):
    return await _cached("info", symbol, lambda: asyncio.to_thread(_quote, symbol))


def _optional(ticker, attribute):
    try:
        return getattr(ticker, attribute)
    except Exception:  # noqa: BLE001 - isolate each optional Yahoo request
        return None


def _line(frame, *names):
    if isinstance(frame, pd.DataFrame) and not frame.empty:
        for name in names:
            if name in frame.index:
                return frame.loc[name]
    return {}


def _sec_statements(symbol, agent, oldest):
    """Require annual overlap to guard against reused symbols."""
    with httpx.Client(headers={"User-Agent": agent}, timeout=3) as client:
        tickers = client.get("https://www.sec.gov/files/company_tickers.json")
        companies = tickers.raise_for_status().json().values()
        ciks = {int(c["cik_str"]) for c in companies if c["ticker"] == symbol}
        if len(ciks) != 1:
            return [], []
        cik = ciks.pop()
        response = client.get(
            f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
        )
        company = response.raise_for_status().json()
    if int(company["cik"]) != cik:
        return [], []
    facts = company["facts"]["us-gaap"]
    tags = {
        "revenue": (
            "RevenueFromContractWithCustomerExcludingAssessedTax",
            "Revenues",
            "SalesRevenueNet",
        ),
        "gross_profit": ("GrossProfit",),
        "inventory": ("InventoryNet",),
        "net_income": ("NetIncomeLoss",),
        "capex": ("PaymentsToAcquirePropertyPlantAndEquipment",),
        "ocf": ("NetCashProvidedByUsedInOperatingActivities",),
        "da": ("DepreciationDepletionAndAmortization",),
        "cash": ("CashAndCashEquivalentsAtCarryingValue",),
        "eps": ("EarningsPerShareDiluted",),
        "shares": ("CommonStockSharesOutstanding",),
    }
    today = _today()
    rows, quarters, balances, cumulative = {}, {}, {}, {}
    for field, concepts in tags.items():
        unit = {"eps": "USD/shares", "shares": "shares"}.get(field, "USD")
        for concept in concepts:
            entries = facts.get(concept, {}).get("units", {}).get(unit, [])
            # Restated comparatives belong to their actual period, not filing fy.
            for fact in sorted(entries, key=lambda f: f["filed"], reverse=True):
                annual = fact["form"] in ("10-K", "10-K/A") and fact["fp"] == "FY"
                if not annual and fact["form"] not in ("10-Q", "10-Q/A"):
                    continue
                value = _safe_float(fact["val"])
                if value is None or max(fact["end"], fact["filed"]) > today:
                    continue
                end = date.fromisoformat(fact["end"])
                if field != "eps":
                    value /= 1e6
                if field in ("inventory", "cash", "shares"):
                    balances.setdefault(end, {}).setdefault(field, value)
                    continue
                if not fact.get("start"):
                    continue
                start = date.fromisoformat(fact["start"])
                days = (end - start).days
                if 75 <= days <= 107:
                    quarters.setdefault(end, {}).setdefault(field, value)
                elif annual and 350 <= days <= 380 and field != "eps":
                    rows.setdefault(end, {}).setdefault(field, value)
                elif annual or not 165 <= days <= 290:
                    continue
                if field != "eps":
                    cumulative.setdefault((concept, field, start), {}).setdefault(
                        end, value
                    )

    cutoff = date.fromisoformat(oldest["year"])
    if oldest["revenue"] is None or not any(
        abs((end - cutoff).days) <= 7 and row.get("revenue") == oldest["revenue"]
        for end, row in rows.items()
    ):
        return [], []

    # Cash flows often have only YTD disclosures. FY minus nine months gives Q4.
    for (_, field, _), periods in cumulative.items():
        ends = sorted(periods)
        for prev, end in itertools.pairwise(ends):
            if 75 <= (end - prev).days <= 107:
                quarters.setdefault(end, {}).setdefault(
                    field, periods[end] - periods[prev]
                )
    for series in (rows, quarters):
        for end, row in series.items():
            row.update(balances.get(end, {}))
            if "capex" in row:
                row["capex"] = abs(row["capex"])
    history = [
        dict(year=end.isoformat(), **row)
        for end, row in sorted(rows.items())
        if end.year < cutoff.year and (cutoff - end).days >= 350 and "revenue" in row
    ]
    return history, [
        dict(year=end.isoformat(), **row)
        for end, row in sorted(quarters.items())
        if "revenue" in row or "net_income" in row
    ][-5:]


def _statement_rows(income, cf, balance, *, quarterly=False):
    lines = {
        "revenue": _line(income, "Total Revenue", "Revenue", "Net Revenue"),
        "net_income": _line(
            income,
            "Net Income",
            "Net Income Common Stockholders",
            "Net Income From Continuing And Discontinued Operation",
        ),
        "ebit": _line(income, "EBIT"),
        "da": _line(
            cf,
            "Depreciation And Amortization",
            "Depreciation Amortization Depletion",
            "Reconciled Depreciation",
            "Depreciation",
        ),
        "capex": _line(
            cf,
            "Capital Expenditure",
            "Capital Expenditures",
            "Purchase Of Ppe",
            "Net Ppe Purchase And Sale",
        ),
        "ocf": _line(
            cf,
            "Operating Cash Flow",
            "Cash Flow From Continuing Operating Activities",
            "Net Cash Provided By Operating Activities",
        ),
        "cash": _line(balance, "Cash And Cash Equivalents"),
        "debt": _line(balance, "Total Debt"),
        "shares": _line(balance, "Ordinary Shares Number"),
    }
    nwc = _line(cf, "Change In Working Capital", "Changes In Working Capital")
    optional = {
        "common_equity": _line(balance, "Common Stock Equity"),
        "inventory": _line(balance, "Inventory"),
        "gross_profit": _line(income, "Gross Profit"),
    }
    eps = _line(income, "Diluted EPS")
    rows = []
    for col in income.columns:
        label = str(col.date() if hasattr(col, "date") else col)
        if quarterly:
            try:
                label = date.fromisoformat(label).isoformat()
            except ValueError:
                continue
            if label > _today():
                continue
        fields = {key: _safe_float(line.get(col)) for key, line in lines.items()}
        if fields["revenue"] is None and fields["net_income"] is None:
            continue  # Yahoo often adds an empty trailing year
        if fields["capex"] is not None:
            fields["capex"] = abs(fields["capex"])
        # Cash-flow statement sign is the opposite of investment in NWC.
        change = _safe_float(nwc.get(col))
        if change is not None:
            fields["delta_nwc"] = -change
        for key, line in optional.items():
            value = _safe_float(line.get(col))
            if value is not None:
                fields[key] = value
        row = {k: v / 1e6 if v is not None else None for k, v in fields.items()}
        if quarterly and (value := _safe_float(eps.get(col))) is not None:
            row["eps"] = value  # Per share, not millions.
        rows.append(dict(year=label, **row))
    rows.sort(key=lambda r: r["year"])
    return rows, tuple(lines)


def _financials(symbol, currency):
    ticker = yf.Ticker(symbol)
    income = ticker.income_stmt
    if not isinstance(income, pd.DataFrame) or income.empty:
        raise ValueError(f"Yahoo Finance 无 {symbol} 年度财报")
    rows, required = _statement_rows(
        income, _optional(ticker, "cashflow"), _optional(ticker, "balance_sheet")
    )
    if not rows:
        raise ValueError(f"Yahoo Finance 无 {symbol} 年度财报")
    result = {
        "rows": rows,
        "currency": currency,
        "date": rows[-1]["year"],
        "source": f"Yahoo Finance · {symbol} 年报（供应商期末标签，百万货币单位及百万期末普通股）",
    }
    if not currency or len(rows) < 2 or any(None in r.values() for r in rows):
        result["warning"] = "财报币种、期数或字段不足，空值非零。"
        for label, keys in (
            ("现金流量表", ("da", "capex", "ocf", "delta_nwc")),
            ("资产负债表", ("cash", "debt", "shares", "common_equity")),
        ):
            if all(r.get(k) is None for r in rows for k in keys):
                result["warning"] += f"{label}数据不可用。"
    quarters = []
    quarterly = _optional(ticker, "quarterly_income_stmt")
    if isinstance(quarterly, pd.DataFrame) and not quarterly.empty:
        quarters, _ = _statement_rows(
            quarterly,
            _optional(ticker, "quarterly_cashflow"),
            _optional(ticker, "quarterly_balance_sheet"),
            quarterly=True,
        )
        if quarters:
            result["source"] += "；Yahoo Finance 季报"
    # SEC fair access requires the operator's actual identifying contact.
    agent = _text(os.getenv("SEC_USER_AGENT"))
    if agent and currency == "USD" and "." not in symbol:
        try:
            history, filings = _sec_statements(symbol, agent, rows[0])
        except Exception:  # noqa: BLE001 - optional backfill cannot block Yahoo
            history, filings = [], []
        if history and len(rows) < 10:
            result["source"] += (
                f"；{rows[0]['year']} 之前为 SEC Companyfacts 10-K（仅部分字段）"
            )
            result["rows"] = [
                {**dict.fromkeys(required), **row} for row in history[len(rows) - 10 :]
            ] + rows
        if filings:
            result["source"] += "；SEC Companyfacts 10-Q/10-K 单季数据"
            for filing in filings:
                end = date.fromisoformat(filing["year"])
                # Yahoo may label a 52/53-week fiscal quarter with month-end.
                for q in quarters:
                    if abs((date.fromisoformat(q["year"]) - end).days) <= 7:
                        q.update(filing, year=q["year"])
                        break
                else:
                    quarters.append({**dict.fromkeys(required), **filing})
            quarters.sort(key=lambda q: q["year"])
    if quarters:
        result["quarters"] = quarters[-5:]
        result["source"] += f"（单季截至 {quarters[-1]['year']}，EPS 为每股金额）"
    return result


def _technicals(bars):
    rows = [["指标", "数值", "交易日或比较基准"]]
    last = bars[-1]
    for days in (10, 20, 60):
        if len(bars) >= days:
            window = bars[-days:]
            average = mean(bar["Close"] for bar in window)
            rows.append(
                [
                    f"{days} 日均线",
                    f"{average:,.2f}",
                    f"收盘较均线 {last['Close'] / average - 1:+.2%}",
                ]
            )
    # Exclude the last session from the breakout and volume benchmarks.
    if len(bars) >= 21:
        prior = bars[-21:-1]
        for key, label, extreme in (("Low", "低点", min), ("High", "高点", max)):
            if all(bar[key] is not None and bar[key] > 0 for bar in prior):
                bar = extreme(prior, key=lambda b: b[key])
                rows.append([f"此前 20 日盘中{label}", f"{bar[key]:,.2f}", bar["date"]])
        if all(bar["Volume"] is not None and bar["Volume"] > 0 for bar in bars[-21:]):
            baseline = median(bar["Volume"] for bar in prior)
            rows.append(
                [
                    "当日成交量（股）",
                    f"{last['Volume']:,.0f}",
                    f"此前 20 日中位数 {baseline:,.0f} 股的 {last['Volume'] / baseline:.2f} 倍",
                ]
            )
    return rows if len(rows) > 1 else []


def _session_end(metadata, tz):
    try:
        end = metadata["currentTradingPeriod"]["regular"]["end"]
        if not isinstance(end, datetime):
            end = _unix_time(end)
        if end is None or end is pd.NaT:
            return None
        if end.tzinfo is None:
            return end.replace(tzinfo=tz)
        return end.astimezone(tz)
    except (KeyError, TypeError, IndexError, ValueError, OverflowError):
        return None


def _regular_close(metadata, symbol, started, tz, end):
    stamp = metadata.get("regularMarketTime")
    if not isinstance(stamp, datetime):
        stamp = _unix_time(stamp)
    if (
        stamp is None
        or stamp is pd.NaT
        or stamp.tzinfo is None
        or stamp > started
        or metadata.get("symbol") != symbol
    ):
        return None, None
    stamp = stamp.astimezone(tz)
    day = stamp.date()
    today = started.astimezone(tz).date()
    latest = (
        today
        if end and end.date() == today and started >= end
        else today - timedelta(days=1)
    )
    while latest.weekday() >= 5:
        latest -= timedelta(days=1)
    if day != latest:
        return None, None
    if end is not None and end.date() == day:
        close = end.time()
    elif day < today and str(tz) == "America/New_York":
        # Yahoo rolls currentTradingPeriod to the next session overnight.
        # Without a dated schedule don't infer an early close.
        close = time(16)
    else:
        return None, None
    # Closing prints may be timestamped a few seconds after the bell.
    if stamp.time().replace(second=0, microsecond=0) != close:
        return None, None
    price = _safe_float(metadata.get("regularMarketPrice"))
    if price is None or price <= 0:
        return day, None
    # Yahoo's decimal midpoint can fall just below a cent tie in binary.
    if _safe_float(metadata.get("priceHint")) == 2:
        cents = (Decimal(str(price)) * 100).to_integral_value(rounding=ROUND_HALF_UP)
        price = float(cents / 100)
    return day, price


def _prices(symbol):
    ticker = yf.Ticker(symbol)
    # A request started during trading may return after the close.
    started = _now()
    frame = ticker.history(period="1y", auto_adjust=False, timeout=10)
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        raise ValueError(f"Yahoo Finance 无 {symbol} 行情")
    metadata = _optional(ticker, "history_metadata")
    if not isinstance(metadata, Mapping):
        metadata = {}
    tz = getattr(frame.index, "tz", None)
    if tz is None and frame.index.dtype == object:
        # A single malformed timestamp can turn a DatetimeIndex into an Index.
        tz = next(
            (s.tzinfo for s in frame.index if isinstance(s, datetime) and s.tzinfo),
            None,
        )
    zone = _text(metadata.get("exchangeTimezoneName"))
    if tz is None and zone:
        try:
            tz = ZoneInfo(zone)
        except (ValueError, ZoneInfoNotFoundError):
            pass
    if tz is None:
        tz = CN  # Naive daily labels use Beijing dates: don't trust server time.
    today = started.astimezone(tz).date()
    end = _session_end(metadata, tz)
    quote_day, quote_price = _regular_close(metadata, symbol, started, tz, end)
    if end is not None and end.date() != today:
        end = None
    by_day = {}
    missing = {}
    partial = False
    for stamp, row in frame.iterrows():
        if not isinstance(stamp, date) or stamp is pd.NaT:
            partial = True
            continue
        day = stamp.date() if isinstance(stamp, datetime) else stamp
        if day > today or (day == today and end is None):
            partial = True
            continue
        if day == today and started < end:
            continue  # never mix a running intraday bar with closing prices
        price = _safe_float(row.get("Close"))
        bar = {
            "date": day.isoformat(),
            **{
                key: _safe_float(row.get(key))
                for key in ("Open", "High", "Low", "Volume")
            },
        }
        if price is None or price <= 0:
            missing[day] = bar
            continue
        # Last valid observation wins; a session counts once in every window.
        partial |= day in by_day
        by_day[day] = dict(bar, Close=float(f"{price:.8g}"))
    # A year of Yahoo bars can end with valid OHLC except for a NaN Close.
    # Require a matching session and price range; never invent a daily bar.
    candidate = missing.get(quote_day)
    repaired = (
        quote_price is not None
        and candidate is not None
        and quote_day == max(missing)
        and (not by_day or quote_day > max(by_day))
        and candidate["Low"] is not None
        and candidate["High"] is not None
        and 0 < candidate["Low"] <= quote_price <= candidate["High"]
    )
    if repaired:
        by_day[quote_day] = dict(candidate, Close=quote_price)
        del missing[quote_day]
    bars = [by_day[day] for day in sorted(by_day)]
    history = [[bar["date"], bar["Close"]] for bar in bars]
    if not history:
        raise ValueError(f"Yahoo Finance 无 {symbol} 已收盘价格")
    latest, price = history[-1]
    volumes = {}
    for bar in bars:
        if bar["Volume"] is not None and bar["Volume"] > 0:
            volumes.setdefault(bar["date"][:7], []).append(bar["Volume"])
    result = {
        "price": price,
        "monthly_volume": {m: round(mean(v)) for m, v in volumes.items()},
        "recent": [
            b
            for b in bars[-20:]
            if all(b[k] is not None and b[k] > 0 for k in ("Open", "High", "Low"))
            and b["Low"]
            <= min(b["Open"], b["Close"])
            <= max(b["Open"], b["Close"])
            <= b["High"]
        ],
        "currency": _text(metadata.get("currency")),
        "history": history,
        "technicals": _technicals(bars),
        "date": latest,
        "source": f"Yahoo Finance · {symbol} 日线收盘、高低价及成交量（拆股调整，不含股息再投资）",
    }
    if repaired:
        result["source"] += (
            f"；{latest} 日线缺收盘价，以当日常规交易收盘报价补齐（已核对日内区间）"
        )
    warnings = []
    if not result["currency"]:
        warnings.append("行情币种缺失。")
    if partial:
        warnings.append("已剔除日期异常、重复或未确认收盘的日线。")
    gaps = missing.keys() - by_day.keys()
    if quote_day and quote_day > max(by_day):
        gaps.add(quote_day)
    if gaps:
        warnings.append(
            f"{len(gaps)} 个交易日缺有效收盘价（最近 {max(gaps)}），可用收盘截至 {latest}。"
        )
    if (today - max(by_day)).days > 7:
        warnings.append(f"最近收盘 {latest} 已超过一周。")
    if warnings:
        result["warning"] = "".join(warnings)
    return result


def _multiple(quote, key, eps_key):
    pe = _safe_float(quote.get(key))
    eps = _safe_float(quote.get(eps_key))
    if (eps is not None and eps <= 0) or (pe is not None and pe < 0):
        return "不适用（盈利非正）"
    if pe and pe > 0:
        return f"{pe:.2f} 倍"
    # Only reconstruct a trailing multiple from a same-currency regular quote.
    # Yahoo's forward EPS can refer to a different forecast horizon.
    price = _safe_float(quote.get("regularMarketPrice"))
    if (
        key == "trailingPE"
        and eps
        and price
        and price > 0
        and quote.get("currency")
        and quote["currency"] == quote.get("financialCurrency")
        and isfinite(price / eps)
    ):
        return f"{price / eps:.2f} 倍（现价÷滚动 EPS）"
    return "暂无"


def _ratios(quote):
    """Numeric trailing multiples for relative valuation.

    Skip cross-currency listings: Yahoo can mix quote and statement currencies.
    """
    if not quote.get("currency") or quote["currency"] != quote.get("financialCurrency"):
        return {}
    eps = _safe_float(quote.get("trailingEps"))
    price = _safe_float(quote.get("regularMarketPrice"))
    pe = _safe_float(quote.get("trailingPE"))
    if pe is None and eps and price and price > 0:
        pe = price / eps
    values = {
        "pe": None if eps is not None and eps <= 0 else pe,
        "ev_ebitda": _safe_float(quote.get("enterpriseToEbitda")),
        "ev_sales": _safe_float(quote.get("enterpriseToRevenue")),
        "pb": _safe_float(quote.get("priceToBook")),
    }
    return {k: v for k, v in values.items() if v is not None and isfinite(v) and v > 0}


async def _comparables(symbol, selection):
    codes = (
        _peers(symbol)
        if selection is None
        else [code for code in selection if code != symbol]
    )
    quotes = await asyncio.gather(*map(_info, codes), return_exceptions=True)
    result = {
        "source": "Yahoo Finance · 公司整体估值倍数，非产品分部估值"
        if codes
        else "未选出有充分依据的上市同业，不作倍数对照",
        "date": _today(),
        "multiples": {},
    }
    failures = []
    for code, quote in zip(codes, quotes):
        if not isinstance(quote, Mapping):
            failures.append(f"{code} 行情获取失败")
            continue
        stamp = _unix_time(quote.get("regularMarketTime"))
        trailing = _multiple(quote, "trailingPE", "trailingEps")
        forward = _multiple(quote, "forwardPE", "forwardEps")
        if stamp is None or "暂无" in (trailing, forward):
            _CACHE.pop(("info", code), None)
        if stamp is None:
            failures.append(f"{code} 缺少有效行情日期")
            continue
        ratios = _ratios(quote)
        if not ratios and trailing == forward == "暂无":
            failures.append(f"{code} 滚动和预期市盈率均缺失")
            continue
        quote_date = stamp.astimezone(CN).date()
        result[code] = (
            f"{quote_date} · 滚动市盈率 {trailing}，预期市盈率 {forward}"
        )
        if ratios:
            result["multiples"][code] = dict(date=str(quote_date), **ratios)
    if failures:
        result["warning"] = "；".join(failures) + "。"
    return result


def _annual_estimates(symbol):
    # yfinance 1.9's public estimate frames discard endDate and broadcast
    # the first currency across periods. Keep the underlying per-period data.
    try:
        module = yf.Ticker(symbol)._analysis._fetch_earnings_trend()
    except Exception:  # noqa: BLE001 - private API, keep the basic quote on failure
        return []
    if not isinstance(module, Mapping) or not isinstance(module.get("trend"), list):
        return []
    methodology = (_text(module.get("defaultMethodology")) or "").lower()
    basis = {"gaap": "GAAP", "nongaap": "non-GAAP"}.get(methodology, "口径未注明")
    estimates = []
    for item in module["trend"]:
        if not isinstance(item, Mapping) or item.get("period") not in ("0y", "+1y"):
            continue
        try:
            end = date.fromisoformat(item["endDate"])
        except (KeyError, ValueError, TypeError):
            continue
        values = {}
        currencies = set()
        for name, field in (("earnings", "eps"), ("revenue", "revenue")):
            estimate = item.get(name + "Estimate")
            if not isinstance(estimate, Mapping):
                continue
            currency = _text(estimate.get(name + "Currency"))
            avg = estimate.get("avg")
            if not re.fullmatch("[A-Z]{3}", currency or "") or not isinstance(
                avg, Mapping
            ):
                continue
            value = _safe_float(avg.get("raw"))
            if value is not None:
                currencies.add(currency)
                values[field] = value if field == "eps" else value / 1e6
        if len(currencies) == 1:
            label = f"Yahoo Finance · {end} 财年分析师均值"
            if "eps" in values:
                label += f"（EPS {basis}）"
            estimates.append(
                dict(year=end.year, currency=currencies.pop(), basis=label, **values)
            )
    return sorted(estimates, key=lambda e: e["year"])


async def _real(kind, symbol):
    if kind == "prices":
        return await asyncio.to_thread(_prices, symbol)
    info = await _info(symbol)
    currency = _text(info.get("financialCurrency"))
    if kind == "financials":
        if not currency:
            _CACHE.pop(("info", symbol), None)
        return await asyncio.to_thread(_financials, symbol, currency)
    if kind == "profile":
        result = {
            "name": _text(info.get("longName")) or _text(info.get("shortName")),
            "market": _text(info.get("fullExchangeName"))
            or _text(info.get("exchange")),
            "industry": _text(info.get("industry")),
            "currency": currency,
            "summary": (_text(info.get("longBusinessSummary")) or "")[:1800],
        }
        if symbol in MEMORY:
            result["memory_producer"] = True
        if not all(result.values()):
            _CACHE.pop(("info", symbol), None)
        if not result["name"]:
            raise ValueError(f"Yahoo Finance 无 {symbol} 公司名")
        if not all(result.values()):
            result["warning"] = "公司资料存在缺项。"
        result["peers"] = _peers(symbol)
        return dict(
            source=f"Yahoo Finance · {symbol} 公司资料（采集日）",
            date=_today(),
            **result,
        )
    result = {
        "平均目标价": _safe_float(info.get("targetMeanPrice")),
        "报价币种": _text(info.get("currency")),
        "分析师人数": _safe_float(info.get("numberOfAnalystOpinions")),
        "本财年预期 EPS": _safe_float(info.get("epsCurrentYear")),
        "远期 EPS": _safe_float(info.get("forwardEps")),
    }
    if None in result.values():
        _CACHE.pop(("info", symbol), None)
        result["warning"] = "市场预期不完整，未用自主预测补齐。"
    estimates = await asyncio.to_thread(_annual_estimates, symbol)
    if estimates:
        result["estimates"] = estimates
    return dict(
        source=f"Yahoo Finance · {symbol} 分析师预期（采集日，非公司指引）",
        date=_today(),
        **result,
    )


async def fetch(kind: str, symbol: str, *, selection=None) -> dict:
    if kind not in ("profile", "financials", "prices", "peers", "consensus"):
        raise ValueError("未知数据类型")
    code = _symbol(symbol.strip().upper())
    if kind == "peers":
        # Cache individual quotes, never the composition of a research-specific basket.
        return await _comparables(code, selection)
    return deepcopy(await _cached(kind, code, lambda: _real(kind, code)))
