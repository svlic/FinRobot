"""Yahoo Finance snapshots. Financial statement units: millions, including shares."""

import asyncio
import re
import tempfile
from copy import deepcopy
from datetime import UTC, datetime
from math import isfinite
from pathlib import Path
from statistics import mean, median
from time import monotonic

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
_PEERS = {
    "NVDA": ["AMD", "AVGO", "INTC"],
    "AMD": ["NVDA", "INTC", "AVGO"],
    "MSFT": ["GOOGL", "AMZN", "ORCL"],
    "AAPL": ["MSFT", "GOOGL", "DELL"],
    "TSLA": ["GM", "F", "RIVN"],
    "0700.HK": ["9988.HK", "3690.HK"],
}
_CACHE = {}
_PENDING = {}


def _today():
    return datetime.now(UTC).date().isoformat()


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
        name = quote.get("longname") or quote.get("shortname")
        if quote.get("quoteType") != "EQUITY" or not name or not quote.get("symbol"):
            continue
        try:
            symbol = _symbol(quote["symbol"])
        except ValueError:
            continue
        results.append(
            {
                "symbol": symbol,
                "name": name,
                "market": quote.get("exchDisp") or quote.get("exchange"),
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
    if symbol in _STORAGE:
        return [peer for peer in _STORAGE if peer != symbol]
    return _PEERS.get(symbol, [])


def _safe_float(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if isfinite(number) else None


def _quote(symbol):
    info = yf.Ticker(symbol).info
    if not info or info.get("symbol") != symbol or info.get("quoteType") != "EQUITY":
        raise ValueError(f"Yahoo Finance 未确认股票 {symbol}")
    return info


async def _info(symbol):
    return await _cached("info", symbol, lambda: asyncio.to_thread(_quote, symbol))


def _line(frame, *names):
    if frame is not None and not frame.empty:
        for name in names:
            if name in frame.index:
                return frame.loc[name]
    return {}


def _financials(symbol, currency):
    ticker = yf.Ticker(symbol)
    income, cf, balance = ticker.income_stmt, ticker.cashflow, ticker.balance_sheet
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
    common_equity = _line(balance, "Common Stock Equity")
    rows = []
    for col in income.columns[:5]:
        fields = {key: _safe_float(line.get(col)) for key, line in lines.items()}
        if fields["revenue"] is None and fields["net_income"] is None:
            continue  # Yahoo often adds an empty trailing year
        if fields["capex"] is not None:
            fields["capex"] = abs(fields["capex"])
        # Cash-flow statement sign is the opposite of investment in NWC.
        change = _safe_float(nwc.get(col))
        if change is not None:
            fields["delta_nwc"] = -change
        equity = _safe_float(common_equity.get(col))
        if equity is not None:
            fields["common_equity"] = equity
        row = {k: v / 1e6 if v is not None else None for k, v in fields.items()}
        rows.append(dict(year=str(col.date() if hasattr(col, "date") else col), **row))
    if not rows:
        raise ValueError(f"Yahoo Finance 无 {symbol} 年度财报")
    rows.sort(key=lambda r: r["year"])
    result = {
        "rows": rows,
        "currency": currency,
        "date": rows[-1]["year"],
        "source": f"Yahoo Finance · {symbol} 年报（供应商期末标签，百万货币单位及百万期末普通股）",
    }
    if not currency or len(rows) < 2 or any(None in r.values() for r in rows):
        result["warning"] = "财报币种、期数或字段不足，空值非零。"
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


def _prices(symbol):
    ticker = yf.Ticker(symbol)
    frame = ticker.history(period="1y", auto_adjust=False, timeout=10)
    if frame.empty:
        raise ValueError(f"Yahoo Finance 无 {symbol} 行情")
    metadata = ticker.history_metadata
    end = metadata.get("currentTradingPeriod", {}).get("regular", {}).get("end")
    now = datetime.now(frame.index.tz)
    closed = isinstance(end, datetime) and end.date() == now.date() and now >= end
    bars = []
    for stamp, row in frame.sort_index().iterrows():
        price = _safe_float(row["Close"])
        if not price or price < 0:
            continue
        if stamp.date() > now.date() or (stamp.date() == now.date() and not closed):
            continue  # never mix a running intraday bar with closing prices
        bars.append(
            {
                "date": stamp.date().isoformat(),
                "Close": float(f"{price:.8g}"),
                **{key: _safe_float(row.get(key)) for key in ("High", "Low", "Volume")},
            }
        )
    history = [[bar["date"], bar["Close"]] for bar in bars]
    if not history:
        raise ValueError(f"Yahoo Finance 无 {symbol} 已收盘价格")
    date, price = history[-1]
    result = {
        "price": price,
        "currency": metadata.get("currency"),
        "history": history,
        "technicals": _technicals(bars),
        "date": date,
        "source": f"Yahoo Finance · {symbol} 日线收盘、高低价及成交量（拆股调整，不含股息再投资）",
    }
    if (
        not result["currency"]
        or (now.date() - datetime.fromisoformat(date).date()).days > 7
    ):
        result["warning"] = "行情币种缺失或最近收盘已超过一周。"
    return result


async def _comparables(symbol):
    codes = _peers(symbol)
    quotes = await asyncio.gather(*map(_info, codes), return_exceptions=True)
    result = {
        "source": "Yahoo Finance · 人工选取的业务可比样本（非直接竞争者清单，采集日）",
        "date": _today(),
    }
    missing = not codes
    for code, quote in zip(codes, quotes):
        if not isinstance(quote, dict) or not quote.get("regularMarketTime"):
            missing = True
            continue
        date = (
            datetime.fromtimestamp(quote["regularMarketTime"], UTC).date().isoformat()
        )
        multiples = [_safe_float(quote.get(k)) for k in ("trailingPE", "forwardPE")]
        missing |= None in multiples
        trailing, forward = (
            f"{pe:.2f} 倍" if pe is not None else "暂无" for pe in multiples
        )
        result[code] = f"{date} UTC · 滚动市盈率 {trailing}，预期市盈率 {forward}"
    if missing:
        result["warning"] = "缺少可比样本或部分市盈率不可用。"
    return result


async def _real(kind, symbol):
    if kind == "prices":
        return await asyncio.to_thread(_prices, symbol)
    if kind == "peers":
        return await _comparables(symbol)
    info = await _info(symbol)
    currency = info.get("financialCurrency")
    if kind == "financials":
        return await asyncio.to_thread(_financials, symbol, currency)
    if kind == "profile":
        result = {
            "name": info.get("longName") or info.get("shortName"),
            "market": info.get("fullExchangeName") or info.get("exchange"),
            "industry": info.get("industry"),
            "currency": currency,
            "summary": (info.get("longBusinessSummary") or "")[:1800],
            "peers": _peers(symbol),
        }
        if not result["name"]:
            raise ValueError(f"Yahoo Finance 无 {symbol} 公司名")
        if not all(result.values()):
            result["warning"] = "部分公司资料或可比样本缺失。"
        return dict(
            source=f"Yahoo Finance · {symbol} 公司资料（采集日；同业为人工选择）",
            date=_today(),
            **result,
        )
    result = {
        "平均目标价": _safe_float(info.get("targetMeanPrice")),
        "报价币种": info.get("currency"),
        "分析师人数": _safe_float(info.get("numberOfAnalystOpinions")),
        "本财年预期 EPS": _safe_float(info.get("epsCurrentYear")),
        "远期 EPS": _safe_float(info.get("forwardEps")),
    }
    if None in result.values():
        result["warning"] = "市场预期不完整，未用自主预测补齐。"
    return dict(
        source=f"Yahoo Finance · {symbol} 分析师预期（采集日，非公司指引）",
        date=_today(),
        **result,
    )


async def fetch(kind: str, symbol: str) -> dict:
    if kind not in ("profile", "financials", "prices", "peers", "consensus"):
        raise ValueError("未知数据类型")
    code = _symbol(symbol.strip().upper())
    return deepcopy(await _cached(kind, code, lambda: _real(kind, code)))
