"""Composable report builder: narrative structure, inline tables, chart gating, and prioritized audit."""

from __future__ import annotations

import json
import re
from datetime import datetime

from ..data import CN
from ..prompts import SCOPES
from ..web import references
from .dag import SOURCES, calculate_valuation

_FUTURE_HINTS = re.compile(
    r"(Q\+[1-4]|FY\d{2}Q[1-4]|财报发布后|后续|未来|下季|下半年|2027|2028|2029|首次公开S-1|预计交付|预计到账)"
)


def _quarterly_trend(rows, currency):
    # A line across a missing quarter would imply a continuous series.
    history = []
    for row in reversed(rows[-12:]):
        if row.get("revenue") is None:
            break
        if history:
            days = (
                datetime.fromisoformat(history[-1]["year"])
                - datetime.fromisoformat(row["year"])
            ).days
            if not 75 <= days <= 107:
                break
        history.append(row)
    if len(history) < 2:
        return None
    history.reverse()
    chart = {
        "labels": [q["year"][:7] for q in history],
        "name": "收入",
        "values": [q["revenue"] for q in history],
        "title": f"单季收入走势（百万 {currency}）",
    }
    if all(q.get("net_income") is not None for q in history):
        chart.update(
            title=f"单季收入与净利润（百万 {currency}）",
            series=[{"name": "净利润", "values": [q["net_income"] for q in history]}],
        )
    elif (
        history[0]["revenue"] > 0
        and (history[0].get("eps") or 0) > 0
        and all(q.get("eps") is not None for q in history)
    ):

        def index(key):
            return [round(q[key] / history[0][key] * 100, 1) for q in history]

        chart.update(
            title="单季收入与摊薄 EPS 走势（首季＝100）",
            values=index("revenue"),
            series=[{"name": "摊薄 EPS", "values": index("eps")}],
        )
    return chart


def quarterly_results(fin, date, supplement=None):
    rows = [q for q in fin.get("quarters", []) if q["year"] <= date]
    if not rows:
        return [], None
    if supplement and supplement["year"] == rows[-1]["year"]:
        rows[-1] = supplement
    latest = rows[-1]
    end = datetime.fromisoformat(latest["year"])

    def prior(days):
        return next(
            (
                q
                for q in reversed(rows)
                if abs((end - datetime.fromisoformat(q["year"])).days - days) <= 16
            ),
            {},
        )

    prev, year = prior(91), prior(365)
    table = [
        [
            "指标",
            latest["year"] + latest.get("source", ""),
            prev.get("year", "上季"),
            "环比",
            year.get("year", "上年同期"),
            "同比",
        ]
    ]
    for key, name in [
        ("revenue", "收入"),
        ("gross_profit", "毛利润"),
        ("ebit", "EBIT"),
        ("net_income", "净利润"),
        ("eps", "摊薄 EPS"),
        ("ocf", "经营现金流"),
        ("capex", "资本开支"),
    ]:
        current = latest.get(key)
        if current is None:
            continue
        row = [name, f"{current:,.2f}"]
        for q in (prev, year):
            x = q.get(key)
            row.extend(
                [
                    f"{x:,.2f}" if x is not None else "—",
                    f"{current / x - 1:+.1%}" if x and x > 0 else "—",
                ]
            )
        table.append(row)
        if key == "gross_profit" and (latest.get("revenue") or 0) > 0:
            margin = current / latest["revenue"]
            row = ["毛利率", f"{margin:.1%}"]
            for q in (prev, year):
                if q.get("gross_profit") is None or (q.get("revenue") or 0) <= 0:
                    row.extend(["—", "—"])
                else:
                    old = q["gross_profit"] / q["revenue"]
                    row.extend([f"{old:.1%}", f"{(margin - old) * 100:+.1f} 个百分点"])
            table.append(row)
    currency = fin.get("currency") or "币种未知"
    return [
        {
            "title": f"单季业绩（百万 {currency}，每股除外）",
            "rows": table,
            "note": "缺少可比季度或基数非正时不计算增速。",
        }
    ], _quarterly_trend(rows, currency)


def _lead(text: str) -> str:
    first = (
        re.split(r"[。！？\n]", re.sub(r"\[[^]]+\]", "", text))[0]
        .strip()
        .removeprefix("结论：")
    )
    return first if 5 <= len(first) <= 40 else ""


def _body_after(title: str, text: str) -> str:
    rest = text.removeprefix(title + "。").strip()
    return rest if rest and not rest.startswith("[") else text


def _exhibit(d: dict, step: str, field: str, title: str) -> list[dict]:
    rows = d[step].get(field)
    if not rows:  # No verified rows, or a checkpoint from an older study.
        return []
    headers = list(SCOPES[step][field])
    width = len(rows[0])
    if width < len(headers):
        headers = headers[:width]
    elif width > len(headers):
        headers = headers + [f"列{n}" for n in range(len(headers) + 1, width + 1)]
    return [{"title": title, "rows": [headers, *rows], "narrative": True}]


def _snapshot(d: dict, key: str, title: str, headers: list[str]) -> list[dict]:
    rows = []
    for name, value in d[key].items():
        if (
            name in ("date", "source", "warning", "estimates", "multiples")
            or (key == "peers" and name == "currency")
            or value is None
        ):
            continue
        if isinstance(value, float):
            value = f"{value:,.2f}" if not value.is_integer() else int(value)
        rows.append([name, str(value)])
    return (
        [{"title": title, "rows": [headers, *rows], "narrative": True}] if rows else []
    )


def _format_chapter(
    d: dict, topics: list[dict], owner: str, default: str, *paragraphs: str | None
) -> tuple[str, str, list[dict]]:
    """Place the core chapter narrative first, followed by clean heading+paragraph subsections (C2/C3)."""
    findings = {title: body for title, *body in d[owner].get("findings", [])}
    main_text = [p for p in paragraphs if p]
    heading = _lead(main_text[0]) if main_text else ""
    subsections: list[dict] = []
    for topic in topics:
        if topic["owner"] != owner or topic["title"] not in findings:
            continue
        answer, evidence, counter, impact = findings[topic["title"]]
        if not heading:
            heading = _lead(answer)
        body = "\n".join(
            part.strip()
            for part in (answer, evidence, counter, impact)
            if part and part.strip()
        )
        subsections.append({"title": topic["title"], "text": body})
    return heading or default, "\n".join(main_text), subsections


def _attach_historical_charts(historical_tables: list[dict], fin: dict) -> list[dict]:
    """Attach multi-year trend charts directly onto each historical financial table (C5 + C6)."""
    tables = [dict(t) for t in historical_tables]
    rows = fin.get("rows", [])
    currency = fin.get("currency") or "币种未知"

    # Table 0: 历史盈利能力 -> 历年收入与净利润走势 + 历年利润率走势
    if len(tables) >= 1:
        series = [x for x in rows if x.get("revenue") is not None]
        profit_charts: list[dict] = []
        if series:
            rev_chart: dict = {
                "title": f"历年收入（百万 {currency}）",
                "labels": [x["year"] for x in series],
                "name": "收入",
                "values": [x["revenue"] for x in series],
            }
            if len(series) >= 2 and all(
                x.get("net_income") is not None for x in series
            ):
                rev_chart.update(
                    title=f"历年收入与净利润走势（百万 {currency}）",
                    series=[
                        {
                            "name": "净利润",
                            "values": [x["net_income"] for x in series],
                        }
                    ],
                )
            profit_charts.append(rev_chart)
            margin_rows = [x for x in series if x["revenue"] > 0]
            if margin_rows:
                margin_specs = [
                    ("毛利率", "gross_profit"),
                    ("营业利润率", "ebit"),
                    ("净利率", "net_income"),
                ]
                available = [
                    (
                        name,
                        [round(100 * x[key] / x["revenue"], 2) for x in margin_rows],
                    )
                    for name, key in margin_specs
                    if all(x.get(key) is not None for x in margin_rows)
                    and (key == "gross_profit" or len(margin_rows) >= 2)
                ]
                if available:
                    first_name, first_vals = available[0]
                    margin_chart: dict = {
                        "title": (
                            "历年盈利能力走势（%）"
                            if len(available) > 1
                            else f"历年{first_name}（%）"
                        ),
                        "labels": [x["year"] for x in margin_rows],
                        "name": first_name,
                        "values": first_vals,
                    }
                    if len(available) > 1:
                        margin_chart["series"] = [
                            {"name": name, "values": vals}
                            for name, vals in available[1:]
                        ]
                    profit_charts.append(margin_chart)
        if profit_charts:
            tables[0]["charts"] = profit_charts

    # Table 1: 现金流质量 -> 历年经营现金流、资本开支与自由现金流走势
    if len(tables) >= 2:
        cf_rows = [
            x for x in rows if x.get("ocf") is not None and x.get("capex") is not None
        ]
        if len(cf_rows) >= 2:
            tables[1]["charts"] = [
                {
                    "title": f"历年现金流与资本开支走势（百万 {currency}）",
                    "labels": [x["year"] for x in cf_rows],
                    "name": "经营现金流",
                    "values": [round(x["ocf"], 2) for x in cf_rows],
                    "series": [
                        {
                            "name": "资本开支",
                            "values": [round(x["capex"], 2) for x in cf_rows],
                        },
                        {
                            "name": "自由现金流",
                            "values": [
                                round(x["ocf"] - x["capex"], 2) for x in cf_rows
                            ],
                        },
                    ],
                }
            ]

    # Table 2: 负债与股本 -> 历年现金、总债务与净负债走势
    if len(tables) >= 3:
        bs_rows = [
            x for x in rows if x.get("cash") is not None and x.get("debt") is not None
        ]
        if len(bs_rows) >= 2:
            tables[2]["charts"] = [
                {
                    "title": f"历年现金、总债务与净负债走势（百万 {currency}）",
                    "labels": [x["year"] for x in bs_rows],
                    "name": "现金",
                    "values": [round(x["cash"], 2) for x in bs_rows],
                    "series": [
                        {
                            "name": "总债务",
                            "values": [round(x["debt"], 2) for x in bs_rows],
                        },
                        {
                            "name": "净负债",
                            "values": [
                                round(x["debt"] - x["cash"], 2) for x in bs_rows
                            ],
                        },
                    ],
                }
            ]

    return tables


def _build_audit_lines(
    job: dict, topics: list[dict], *, max_per_bucket: int = 5
) -> list[str]:
    """Classify and prioritize unresolved items into current disclosure gaps vs future tracking (C15)."""
    audit: list[str] = []
    if job["question"]:
        audit.append("【研究要求】" + job["question"])
    if topics:
        audit.append("【核心研究议题】")
        for i, topic in enumerate(topics, 1):
            audit.append(f"{i}. {topic['title']}：{topic['question']}")

    # Prioritize review -> quality -> business -> industry; exclude plan's overflow unresolved
    # since plan's research questions are handed off to downstream topics, while always keeping
    # genuinely deferred (failed/timed-out) follow-ups.
    priority_order = ("review", "quality", "business", "industry")
    steps = job["steps"]
    ordered_sources: list[list[str]] = []
    for key in priority_order:
        if key not in steps:
            continue
        step = steps[key]
        pending = [u["title"] for u in step.get("units", []) if u.get("deferred")]
        ordered_sources.append(
            list(dict.fromkeys(pending + step.get("unresolved", [])))
        )
    if "plan" in steps:
        plan_step = steps["plan"]
        plan_deferred = [
            u["title"] for u in plan_step.get("units", []) if u.get("deferred")
        ]
        plan_items = (
            plan_deferred
            if topics
            else list(dict.fromkeys(plan_deferred + plan_step.get("unresolved", [])))
        )
        if plan_items:
            ordered_sources.append(plan_items)

    seen: set[str] = set()
    current_gaps: list[str] = []
    future_items: list[str] = []
    for raw_list in ordered_sources:
        for raw_q in raw_list:
            clean_q = re.sub(
                r"https?://\S+|\[[^\]]*\]", "", raw_q, flags=re.IGNORECASE
            ).strip()
            norm = clean_q.casefold()
            if not clean_q or norm in seen:
                continue
            seen.add(norm)
            if _FUTURE_HINTS.search(clean_q):
                future_items.append(clean_q)
            else:
                current_gaps.append(clean_q)

    if current_gaps:
        audit.append("【当前公开披露缺口（按影响优先级排序）】")
        for i, q in enumerate(current_gaps[:max_per_bucket], 1):
            audit.append(f"P{i} 待核实：{q}")
        if len(current_gaps) > max_per_bucket:
            audit.append(
                f"（其余 {len(current_gaps) - max_per_bucket} 项次要公开披露缺口已归档于研究过程记录）"
            )
    if future_items:
        audit.append("【未来财报与事件待跟踪（按时间与重要性排序）】")
        for i, q in enumerate(future_items[:max_per_bucket], 1):
            audit.append(f"T{i} 待跟踪：{q}")
        if len(future_items) > max_per_bucket:
            audit.append(
                f"（其余 {len(future_items) - max_per_bucket} 项远期跟踪项已归档于研究过程记录）"
            )
    return audit


def _renumber_citations(sections: list[dict], job: dict, d: dict) -> dict[str, str]:
    refs = references(job["steps"], d)
    body = json.dumps(sections, ensure_ascii=False)
    canonical: dict[str, str] = {}
    aliases: dict[str, str] = {}
    for key, link in refs.items():
        if f"[{key}]" in body:
            aliases[key] = canonical.setdefault(link["url"], key)

    sources_text = (
        "\n".join(
            f"[{k}] {title} · {d[k]['date']} · {d[k]['source']}"
            for k, title in SOURCES.items()
        )
        + "\n[valuation] 程序复算 · 见盈利预测与估值情景及附录"
        + "".join(
            f"\n[{ref}] {refs[ref]['title']} · {refs[ref]['url']}"
            for ref in canonical.values()
        )
        + "\n仅供研究，不构成投资建议。"
    )
    sections.append({"title": "数据来源", "text": sources_text, "tables": []})

    numbers = {
        key: str(n)
        for n, key in enumerate([*SOURCES, "valuation", *canonical.values()], 1)
    }

    def footnotes(text: str) -> str:
        return re.sub(
            r"\[([a-z]+(?::\d+)?)\]",
            lambda m: f"[{numbers.get(aliases.get(m[1], m[1]), m[1])}]",
            text,
        )

    for section in sections:
        section["text"] = footnotes(section["text"])
        if section.get("subsections"):
            section["subsections"] = [
                {
                    "title": footnotes(sub["title"]),
                    "text": footnotes(sub["text"]),
                }
                for sub in section["subsections"]
            ]
        for chart in [section.get("chart"), *section.get("charts", [])]:
            if chart:
                chart["labels"] = [footnotes(x) for x in chart["labels"]]
        new_tables = []
        for table in section["tables"]:
            updated = dict(
                table,
                rows=[[footnotes(cell) for cell in row] for row in table["rows"]],
            )
            for chart in [updated.get("chart"), *updated.get("charts", [])]:
                if chart:
                    chart["labels"] = [footnotes(x) for x in chart["labels"]]
            new_tables.append(updated)
        section["tables"] = new_tables
    return {n: key for key, n in numbers.items()}


def compose(job: dict, d: dict) -> dict:
    fin, market, v = d["financials"], d["prices"], d["valuation"]
    if calculate_valuation(d) != v:
        raise ValueError("估值复算结果不一致")
    sections: list[dict] = []

    def add(title, text, tables=None, topic=None, subsections=None):
        section = {
            "title": title,
            "text": _body_after(title, text),
            "tables": tables or [],
        }
        if subsections:
            section["subsections"] = subsections
        if topic:
            section["kicker"] = f"{len(sections) + 1:02}　{topic}"
        sections.append(section)

    warnings = "；".join(
        f"{SOURCES.get(k, '估值')}：{x['warning']}"
        for k, x in d.items()
        if x.get("warning") and k != "peers"
    )
    b, i, q, r = d["business"], d["industry"], d["quality"], d["review"]
    topics = d["plan"].get("topics", [])
    cycle = v.get("cycle")
    timed = cycle and cycle.get("as_of")
    headline = _lead(r["abstract"])
    abstract = _body_after(headline, r["abstract"])
    strategy = _exhibit(d, "review", "strategy", "交易情景与风险控制")
    overview = (
        [
            {
                "title": "三种经营情景下的每股价值"
                if timed
                else "周期估值情景 · 自主假设，未赋概率（EPS 为经营近似值）",
                "note": cycle.get("note", ""),
                "rows": cycle["scenarios"],
            }
        ]
        if cycle
        else []
    )
    add(
        "执行摘要与仓位策略",
        abstract
        + "\n"
        + v["summary"]
        + "[valuation]"
        + ("\n数据局限：" + warnings if warnings else ""),
        overview if timed else overview + strategy,
        "投资判断" if timed else None,
    )

    # --- Business model vs quarterly performance & medium/long-term outlook (C4) ---
    latest_q_supp = v.get("latest_quarter") or (
        cycle.get("latest_quarter") if cycle else None
    )
    quarterly, trend = quarterly_results(fin, market["date"], latest_q_supp)
    segments = _exhibit(d, "business", "segments", "业务拆解与跟踪指标")
    updates = "\n".join(filter(None, [b.get("growth"), b["events"]]))
    if trend:
        biz_title, biz_text, biz_subs = _format_chapter(
            d, topics, "business", "业务模式与盈利结构", b["company"]
        )
        add(biz_title, biz_text, segments, "业务模式", biz_subs)
        add("单季业绩与中长期展望", updates, quarterly, "业绩展望")
        sections[-1]["chart"] = trend
    else:
        biz_title, biz_text, biz_subs = _format_chapter(
            d, topics, "business", "业务模式与业绩展望", b["company"], updates
        )
        add(biz_title, biz_text, segments + quarterly, "业务与业绩", biz_subs)

    # --- Industry supply/demand & competition ---
    peers = _snapshot(d, "peers", "上市同业估值", ["代码", "日期与市盈率口径"])
    peer_note = d["peers"].get("warning", "")
    if peers:
        table = peers[0]
        if selection := d["plan"].get("comparables"):
            table["rows"][0].insert(1, "可比业务与边界")
            for row in table["rows"][1:]:
                row.insert(1, selection[row[0]])
        table["note"] = "市盈率采用公司整体盈利，不代表单项业务。" + peer_note
    else:
        peer_note = peer_note or "未选出有充分依据的上市同业，不作倍数对照。"
    ind_title, ind_text, ind_subs = _format_chapter(
        d,
        topics,
        "industry",
        "行业供需与竞争对照",
        i["industry"],
        i["competition"],
        peer_note if not peers else None,
    )
    add(
        ind_title,
        ind_text,
        _exhibit(d, "industry", "comparison", "核心竞争对手")
        + _exhibit(d, "industry", "capacity", "产能释放与供需时间线")
        + _exhibit(d, "industry", "balance", "同口径供需增速")
        + peers,
        "供需与竞争",
        ind_subs,
    )
    # Require >= 2 periods to plot a trend chart.
    if (balance := i.get("balance")) and len(balance) >= 2:
        sections[-1]["chart"] = {
            "title": "行业供需增速对照（%）",
            "labels": [x[0] for x in balance],
            "name": "有效供给",
            "values": [float(x[1][:-1]) for x in balance],
            "series": [{"name": "需求", "values": [float(x[2][:-1]) for x in balance]}],
        }

    # --- Financial quality: pair each historical financial table with its trend charts (C5 + C6) ---
    historical_tables = _attach_historical_charts(v["tables"][:3], fin)
    qual_title, qual_text, qual_subs = _format_chapter(
        d, topics, "quality", "盈利质量与资本结构", q["quality"]
    )
    add(
        qual_title,
        qual_text,
        _exhibit(d, "quality", "cycles", "历史周期与本轮对照")
        + _exhibit(d, "quality", "drivers", "利润与现金流的关键变化")
        + historical_tables,
        "盈利质量",
        qual_subs,
    )

    # --- Valuation tables routing: place forecast & bridge inline in Valuation section (C16) ---
    core_valuation: list[dict] = []
    scenarios: list[dict] = []
    workings: list[dict] = []
    for table in v["tables"][3:]:
        if table["title"].startswith("滚动盈利"):
            sections[-1]["tables"].insert(0, table)
        elif table["title"].startswith(("自主预测", "基准估值")):
            core_valuation.append(table)
        elif table["title"].startswith("同业"):
            scenarios.insert(0, table)
        elif table["title"].startswith(("收入增速情景", "现价倍数", "每股价值敏感性")):
            scenarios.append(table)
        else:
            workings.append(table)

    method_rationale = i.get("method_rationale")
    if timed:
        forecast, paths, drivers, bridge, grid, limits = cycle["tables"]
        add(
            _lead(q["forecast"]) or "从已披露业绩推算全年盈利",
            "\n".join(filter(None, [method_rationale, q["forecast"]])),
            [cycle[k] for k in ("actuals", "guidance") if k in cycle] + [forecast],
            "盈利预测",
        )
        sections[-1]["chart"] = cycle["bridge_chart"]
        add(
            "三种经营路径如何改变现金流",
            paths["note"],
            [dict(paths, note=""), drivers],
            "经营情景",
        )
        sections[-1]["charts"] = cycle["charts"]
        add(
            _lead(r.get("pricing", "")) or "现价要求怎样的长期盈利能力",
            r.get("pricing", ""),
            [bridge, grid],
            "反向估值",
        )
        add(
            "长期买入上限随盈利能力变化",
            v["summary"] + "[valuation]",
            [limits, *strategy],
            "短线交易与长期建仓",
        )
        workings.extend([cycle["inputs"], *scenarios])
    else:
        add(
            "盈利预测与估值情景",
            "\n".join(
                filter(None, [method_rationale, q["forecast"], r.get("pricing")])
            ),
            (cycle["tables"] if cycle else []) + core_valuation + scenarios,
            "估值分析",
        )
        if cycle:
            sections[-1]["charts"] = cycle["charts"]

    # --- Market expectations ---
    gaps = cycle["gaps"] if cycle else []
    add(
        _lead(r["gap"]) or "券商评级与市场预期差",
        r["gap"]
        + (
            "\n缺少可匹配的同财年同币种预期，不用远期或跨周期盈利替代。"
            if len(gaps) == 1
            else ""
        ),
        (
            [
                {
                    "title": f"同财年预期差（{fin['currency']}，经营EPS与券商口径可能不同）",
                    "rows": gaps,
                }
            ]
            if len(gaps) > 1
            else []
        )
        + _exhibit(d, "review", "brokers", "公开评级与目标价")
        + _snapshot(d, "consensus", "市场一致预期快照", ["指标", "数值"]),
        "市场预期",
    )

    # --- Technicals & volume/price (C12: candlesticks optional, default off) ---
    currency = market.get("currency") or "币种未知"
    technicals = market.get("technicals")
    add(
        _lead(r.get("technicals", "")) or "技术面与量价验证",
        f"{market['date']} 收盘 {market['price']:,.2f} {currency}。[prices]"
        + ("\n" + r["technicals"] if r.get("technicals") else ""),
        [{"title": f"已收盘日线（{currency}）", "rows": technicals}]
        if technicals
        else [],
        "量价验证",
    )
    monthly = {day[:7]: (day, price) for day, price in market["history"]}
    if len(monthly) >= 2:
        sections[-1]["chart"] = {
            "title": f"各月末次可用收盘价（{currency}）",
            "labels": [day for day, _ in monthly.values()],
            "values": [round(price, 2) for _, price in monthly.values()],
        }
    volume = market.get("monthly_volume")
    if volume and len(volume) >= 2:
        sections[-1]["charts"] = [
            {
                "title": "各月有效交易日日均成交量（万股）",
                "labels": list(volume),
                "values": [round(vol / 10000, 2) for vol in volume.values()],
            }
        ]
    bars = market.get("recent")
    if bars and job.get("config", {}).get("include_candles"):
        sections[-1].setdefault("charts", []).append(
            {
                "title": f"近期已收盘日K（{currency}）",
                "kind": "candles",
                "labels": [bar["date"][5:] for bar in bars],
                "name": "收盘",
                "values": [bar["Close"] for bar in bars],
                "series": [
                    {"name": name, "values": [bar[k] for bar in bars]}
                    for k, name in [("Open", "开盘"), ("High", "最高"), ("Low", "最低")]
                ],
            }
        )

    # --- Risks & catalysts ---
    add(
        "判断失效条件与未来四季催化剂",
        r["risk"] + "\n" + r["judgement"],
        _exhibit(d, "review", "checkpoints", "下期财报验证清单")
        + _exhibit(d, "review", "calendar", "未来四季度验证时间线"),
        "风险与跟踪",
    )

    # --- Structured appendix: methodology + prioritized gaps (C14 + C15 + C16) ---
    audit_text = "\n".join(_build_audit_lines(job, topics))
    add(
        "附录：估值口径与研究审计",
        "\n".join(filter(None, [v["notes"], audit_text])),
        workings,
    )

    citations = _renumber_citations(sections, job, d)
    as_of = v.get("as_of") or timed or fin["date"]
    return {
        "title": f"{job['name']}（{job['symbol']}）投资研究报告",
        "headline": headline,
        "mock": job["mock"],
        "sections": sections,
        "citations": citations,
        "subtitle": f"行情截至 {market['date']} · 估值基期截至 {as_of} · 生成于 {datetime.now(CN):%Y-%m-%d %H:%M}",
    }
