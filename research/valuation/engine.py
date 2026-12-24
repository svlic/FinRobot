"""Valuation engine orchestrator: statements -> tables, TTM DCF, multiples, or cycle."""

from itertools import pairwise

from .cycle import Cycle, Filing, _actuals, anchor, disclosed, run_cycle
from .dcf import run_dcf, ttm_base
from .format import (
    _date,
    _dcf_issue,
    _diff,
    _fmt,
    _method,
    _number,
    _pct,
    _ratio,
    _statements,
)
from .relative import relative_inputs, run_relative


def _trailing(quarters, quote, price, currency):
    recent = [q for q in quarters if q["year"] <= str(quote)][-12:]
    rows = [["四季截至", "摊薄 EPS 合计", f"固定收盘价（{currency}）", "市盈率"]]
    for end in range(4, len(recent) + 1):
        window = recent[end - 4 : end]
        if any(_number(q.get("eps")) is None for q in window):
            continue
        dates = [_date(q["year"]) for q in window]
        if not all(dates) or any(
            not 75 <= (b - a).days <= 107 for a, b in pairwise(dates)
        ):
            continue
        eps = sum(q["eps"] for q in window)
        rows.append(
            [window[-1]["year"], _fmt(eps), _fmt(price), _fmt(_ratio(price, eps))]
        )
    if (
        len(rows) > 1
        and rows[-1][0] == recent[-1]["year"]
        and (quote - _date(recent[-1]["year"])).days <= 135
    ):
        return {
            "title": "滚动盈利对市盈率的影响",
            "rows": rows,
            "note": (
                f"均按 {quote} 收盘价计算，只比较盈利更新的影响，不代表历史成交倍数。"
                f"共纳入可用连续四季滚动窗口 {len(rows) - 1} 期（受数据源历史季报覆盖期限制）；单季摊薄 EPS 加总可能与年报不同。"
            ),
        }
    return None


def _history(rows, currency):
    profits = [
        ["财年末", "收入", "同比", "EBIT", "营业利润率", "净利润", "同比", "净利率"]
    ]
    flows = [
        [
            "财年末",
            "经营现金流",
            "经营现金流/净利",
            "资本开支",
            "自由现金流",
            "折旧摊销",
            "ΔNWC",
        ]
    ]
    balance = [["财年末", "现金", "债务", "净负债", "股数（百万）"]]
    prev = {}
    for row in rows:
        year, rev, ni = row["year"], row["revenue"], row["net_income"]
        end, prior = _date(year), _date(prev.get("year"))
        if not (end and prior and 350 <= (end - prior).days <= 380):
            prev = {}
        profits.append(
            [
                year,
                _fmt(rev),
                _pct(_diff(_ratio(rev, prev.get("revenue")), 1)),
                _fmt(row["ebit"]),
                _pct(_ratio(row["ebit"], rev)),
                _fmt(ni),
                _pct(_diff(_ratio(ni, prev.get("net_income")), 1)),
                _pct(_ratio(ni, rev)),
            ]
        )
        flows.append(
            [
                year,
                _fmt(row["ocf"]),
                _pct(_ratio(row["ocf"], ni)),
                _fmt(row["capex"]),
                _fmt(_diff(row["ocf"], row["capex"])),
                _fmt(row["da"]),
                _fmt(row["delta_nwc"]),
            ]
        )
        balance.append(
            [
                year,
                _fmt(row["cash"]),
                _fmt(row["debt"]),
                _fmt(_diff(row["debt"], row["cash"])),
                _fmt(row["shares"]),
            ]
        )
        prev = row
    return [
        {"title": f"{title}（百万 {currency}）", "rows": data}
        for title, data in [
            ("历史盈利能力", profits),
            ("现金流质量", flows),
            ("负债与股本", balance),
        ]
    ]


def _latest_quarter_line(quarters, quote, currency):
    eligible = [
        q
        for q in quarters or []
        if isinstance(q, dict)
        and _date(q.get("year"))
        and (not quote or q["year"] <= str(quote))
    ]
    if not eligible:
        return None
    latest = eligible[-1]
    rev = _number(latest.get("revenue"))
    ni = _number(latest.get("net_income"))
    eps = _number(latest.get("eps"))
    if rev is None and ni is None and eps is None:
        return None
    parts = []
    if rev is not None:
        parts.append(f"收入 {_fmt(rev)}")
    if ni is not None:
        parts.append(f"净利润 {_fmt(ni)}")
    metric = "，".join(parts)
    if metric:
        metric += f"（百万 {currency}）"
    if eps is not None:
        metric += ("，" if metric else "") + f"摊薄 EPS {_fmt(eps)} {currency}"
    return f"最新单季（截至 {latest['year']}）：{metric}。"


def calculate(
    profile: dict,
    financials: dict,
    prices: dict,
    assumptions: dict | None,
    consensus=None,
    peers=None,
    selected=None,
) -> dict:
    reported_currency, statements = _statements(financials)
    currency = reported_currency or "币种未知"
    fields = [
        "revenue",
        "net_income",
        "ebit",
        "da",
        "capex",
        "ocf",
        "cash",
        "debt",
        "shares",
        "delta_nwc",
    ]
    rows = [
        dict({k: _number(r.get(k)) for k in fields}, year=str(r.get("year") or "—"))
        for r in statements
    ]
    if not rows:
        return {
            "summary": "无年度财报。",
            "tables": [],
            "notes": "不插补财务数据。",
            "warning": "缺少历史财报，无法估值。",
        }
    tables = _history(rows, currency)
    row = rows[-1]
    if not isinstance(prices, dict):
        prices = {}
    price = _number(prices.get("price"))
    end, quote = _date(row["year"]), _date(prices.get("date"))

    summary = []
    # Prioritize latest disclosed quarter before annual baseline (Edit 1 + C3).
    if q_line := _latest_quarter_line(financials.get("quarters", []), quote, currency):
        summary.append(q_line)
    summary.append(
        f"最近年报（{row['year']} 财年末）：收入 {_fmt(row['revenue'])}，净利润 {_fmt(row['net_income'])}（百万 {currency}）。"
    )
    notes = [
        "【财务口径】历史自由现金流=经营现金流−资本开支；净负债=债务−现金。— 表示缺失或不适用，非正基数不计算比率。"
    ]
    if selected is None:  # Keep the recomputation of older checkpoints identical.
        notes.append("【同业口径】仅计算本公司倍数，不含同业比较。")
    warnings = []
    cycle = None
    dcf_latest_q = None
    as_of = row["year"]

    if not reported_currency or not end:
        warnings.append("财报币种或期末日期不明，不能可靠估值。")
    else:
        if (
            currency != prices.get("currency")
            or not price
            or price < 0
            or not quote
            or quote < end
        ):
            price = None
            warnings.append("行情缺失、日期无效或币种不一致，未比较现价或反推增长。")
        else:
            summary.append(f"{quote} 收盘价 {_fmt(price)} {currency}。")
            if (quote - end).days > 550:
                warnings.append("最新财报期末距行情日超过 550 天，估值基数可能过时。")
            if trailing := _trailing(
                financials.get("quarters", []), quote, price, currency
            ):
                tables.append(trailing)
            if row["shares"] and row["shares"] > 0:
                cap = price * row["shares"]
                tables.append(
                    {
                        "title": "现价倍数（最新财年，非滚动口径）",
                        "rows": [
                            [
                                "行情日",
                                f"股价（{currency}）",
                                f"估算市值（百万 {currency}）",
                                "市盈率",
                                "市销率",
                            ],
                            [
                                str(quote),
                                _fmt(price),
                                _fmt(cap),
                                _fmt(_ratio(cap, row["net_income"])),
                                _fmt(_ratio(cap, row["revenue"])),
                            ],
                        ],
                    }
                )
                notes.append(
                    "【市值口径】估算市值=行情日股价×财报股数，未调整其后股本变动；市盈率与市销率分别除以全年净利和收入。"
                )
        method = _method(profile, statements[-1])
        if method == "property" and selected in (None, "none"):
            warnings.append("该行业的融资或折旧口径不宜套用一般企业 FCFF，未做 DCF。")
        elif method == "financial":
            notes.append(
                "【行业口径】金融业务的融资口径不宜套用一般企业 FCFF，未做 DCF。"
            )
            equity = _number(statements[-1].get("common_equity"))
            book = _ratio(equity, row["shares"])
            if book is None or book <= 0:
                warnings.append("普通股权益或股数缺失或非正，未计算市净率。")
            else:
                pb_line = f"期末每股普通股净资产 {_fmt(book)} {currency}。"
                if price:
                    pb_line += f"现价对应市净率 {_fmt(price / book)} 倍。"
                summary.append(pb_line)
                notes.append(
                    f"【净资产口径】期末普通股权益 {_fmt(equity)} 百万 {currency}÷同期普通股股数=每股普通股净资产，不含期后资本变动。"
                )
        elif method == "turnaround":
            notes.append(
                "【行业口径】基年 EBIT 非正，固定利润率无法模拟扭亏，未做 DCF。"
            )
            burn = _diff(row["capex"], row["ocf"])
            if burn is None or row["cash"] is None or row["cash"] < 0:
                warnings.append(
                    "经营现金流、资本开支或现金数据不足，未估算现金覆盖期。"
                )
            elif burn <= 0:
                summary.append("基年自由现金流非负，无法据此推算现金耗尽时间。")
            else:
                months = row["cash"] * 12 / burn
                summary.append(
                    f"基年现金净消耗 {_fmt(burn)} 百万 {currency}，期末现金按此速度可覆盖 {_fmt(months)} 个月。"
                )
                notes.append(
                    "【现金消耗口径】现金净消耗=年度资本开支−经营现金流。静态覆盖月数不考虑后续融资、到期还债和支出变化，不代表实际资金耗尽日期。"
                )
        if selected == "none":
            summary.append("缺少适用且可复核的估值依据，暂不给出每股估值。")
        elif selected not in (None, "dcf", "cycle"):
            rel_as_of = run_relative(
                selected,
                relative_inputs(profile, financials, prices, peers or {}),
                price,
                currency,
                tables,
                summary,
                warnings,
            )
            if rel_as_of:
                as_of = rel_as_of
        elif method == "incomplete":
            warnings.append(
                _dcf_issue(statements[-1]) or "行业信息无效，无法选择估值方法。"
            )
        elif method != "dcf":
            pass  # Older financial, property and turnaround reports have no model.
        elif not isinstance(assumptions, dict):
            warnings.append("缺少折现模型假设，未做 DCF。")
        elif selected and (selected == "cycle") != ("cycle" in assumptions):
            warnings.append("所选方法与折现参数不一致，暂停估值。")
        elif "cycle" in assumptions:
            cycle = {}
            summary = ["周期模型依据不足，不给出估值或仓位上限。"]
            if assumptions["cycle"] is not None:
                issue = "周期参数或股本路径无效。"
                try:
                    actual = None
                    c = Cycle.model_validate(assumptions["cycle"])
                    if c.outlook:
                        quarters = disclosed(financials.get("quarters", []), c.filings)
                        actual = anchor(row, quarters, str(quote) if quote else None)
                        if actual is None and (
                            any(q["year"] > row["year"] for q in quarters)
                            or (quote and (quote - end).days > 135)
                        ):
                            issue = (
                                "季报不完整，无法可靠分离已实现现金流，暂停给出估值。"
                            )
                            raise ValueError(issue)
                    cycle = run_cycle(
                        row, currency, price, assumptions, consensus, c, actual
                    )
                    if actual:
                        rows_used = [
                            q
                            for q in quarters
                            if row["year"] < q["year"] <= actual["year"]
                        ]
                        cycle["actuals"] = _actuals(rows_used, currency)
                        cycle["latest_quarter"] = rows_used[-1]
                        as_of = actual["year"]
                except (ValueError, KeyError, TypeError, ArithmeticError):
                    cycle = {}
                    warnings.append(issue)
            if cycle:
                summary = [cycle.pop("summary")]
                notes.append(cycle.pop("notes"))
                if not cycle.get("as_of") and any(
                    r[4] == "—" for r in cycle["scenarios"][1:]
                ):
                    warnings.append(
                        "部分情景稳态现金流非正，无法量化完整下行风险，不据此定仓。"
                    )
            else:
                warnings.append("缺少可复核的分产品路径，未以固定增速模型替代。")
        else:
            # Prefer latest complete 4-quarter TTM base over stale annual filing (C0 + C1).
            # Also merge any web-cited 10-Q filings supplied by the analyst to fill Yahoo gaps.
            q_rows = financials.get("quarters", [])
            dcf_latest_q = None
            if raw_filings := assumptions.get("filings"):
                try:
                    parsed_filings = [Filing.model_validate(x) for x in raw_filings]
                    q_rows = sorted(
                        disclosed(q_rows, parsed_filings), key=lambda x: x["year"]
                    )
                    if q_rows and q_rows[-1].get("source"):
                        dcf_latest_q = q_rows[-1]
                except (ValueError, TypeError):
                    warnings.append(
                        "补充季报字段未通过一致性校验，沿用原始数据源季报。"
                    )
            has_capex_norm = _number(assumptions.get("target_capex_pct")) is not None
            ttm_row, ttm_note = ttm_base(
                row, q_rows, quote, allow_high_capex=has_capex_norm
            )
            if ttm_note:
                notes.append(f"【估值基期】{ttm_note}")
            dcf_as_of = run_dcf(
                tables,
                summary,
                notes,
                warnings,
                ttm_row or row,
                currency,
                price,
                assumptions,
                annual_row=row if ttm_row else None,
            )
            if dcf_as_of:
                as_of = dcf_as_of

    result = {
        "summary": "\n".join(summary),
        "as_of": as_of,
        "tables": tables,
        "notes": "\n".join(notes),
    }
    if cycle is not None:
        result["cycle"] = cycle
    if dcf_latest_q is not None:
        result["latest_quarter"] = dcf_latest_q
    if warnings:
        result["warning"] = "".join(warnings)
    return result
