import asyncio
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from math import isfinite

import httpx

from . import data, valuation
from .analysts import SCOPES, analyze
from .web import ResearchError, references

logger = logging.getLogger(__name__)
SOURCES = {
    "profile": "公司档案",
    "financials": "历年财报",
    "prices": "市场行情",
    "peers": "同业估值",
    "consensus": "一致预期",
}
OPTIONAL = {"peers", "consensus"}
ROLES = {
    "lead": "研究主管",
    "fundamental": "公司与行业分析师",
    "finance": "财务估值分析师",
    "tool": "计算工具",
}
DONE = {"Completed", "Partial"}
ACTIVE = {"Pending", "Running", "Retrying"}


CN = timezone(timedelta(hours=8))


def now():
    return datetime.now(CN).isoformat(timespec="seconds")


def tasks():
    specs = [
        ("profile", "确认公司与行业", "tool", []),
        ("plan", "制定研究计划", "lead", ["profile"]),
        *(
            (k, "采集" + SOURCES[k], "tool", ["plan"])
            for k in ("financials", "peers", "prices", "consensus")
        ),
        ("business", "分析商业模式与事件", "fundamental", ["financials"]),
        (
            "industry",
            "比较行业与选择估值方法",
            "fundamental",
            ["peers", "financials", "prices"],
        ),
        (
            "quality",
            "评估财务质量与预测假设",
            "finance",
            ["business", "industry", "consensus", "prices"],
        ),
        ("valuation", "计算估值与隐含预期", "tool", ["quality"]),
        (
            "review",
            "审查反证与投资判断",
            "lead",
            ["business", "industry", "valuation"],
        ),
        ("report", "核对数字并编制报告", "tool", ["review"]),
    ]
    return {
        k: {
            "title": t,
            "role": ROLES[r],
            "actor": r,
            "deps": d,
            "status": "Pending",
            "attempts": 0,
        }
        for k, t, r, d in specs
    }


def _quarterly_trend(rows, currency):
    # A line across a missing quarter would imply a continuous series.
    history = []
    for row in reversed(rows[-8:]):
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


def calculate_valuation(d):
    return valuation.calculate(
        d["profile"],
        d["financials"],
        d["prices"],
        d["quality"]["assumptions"],
        d["consensus"],
        d["peers"],
        d["quality"].get("method"),
    )


def compose(job, d):
    fin, market, v = d["financials"], d["prices"], d["valuation"]
    if calculate_valuation(d) != v:
        raise ValueError("估值复算结果不一致")
    sections = []

    def lead(text):
        first = (
            re.split(r"[。！？\n]", re.sub(r"\[[^]]+\]", "", text))[0]
            .strip()
            .removeprefix("结论：")
        )
        return first if 5 <= len(first) <= 40 else ""

    def body_after(title, text):
        rest = text.removeprefix(title + "。").strip()
        return rest if rest and not rest.startswith("[") else text

    def add(title, text, tables=None, topic=None):
        section = {
            "title": title,
            "text": body_after(title, text),
            "tables": tables or [],
        }
        if topic:
            section["kicker"] = f"{len(sections) + 1:02}　{topic}"
        sections.append(section)

    def exhibit(step, field, title):
        rows = d[step].get(field)
        if not rows:  # No verified rows, or a checkpoint from an older study.
            return []
        return [
            {"title": title, "rows": [SCOPES[step][field], *rows], "narrative": True}
        ]

    def snapshot(key, title, headers):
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
            [{"title": title, "rows": [headers, *rows], "narrative": True}]
            if rows
            else []
        )

    warnings = "；".join(
        f"{SOURCES.get(k, '估值')}：{x['warning']}"
        for k, x in d.items()
        if x.get("warning") and k != "peers"
    )
    b, i, q, r = d["business"], d["industry"], d["quality"], d["review"]
    cycle = v.get("cycle")
    timed = cycle and cycle.get("as_of")
    headline = lead(r["abstract"])
    abstract = body_after(headline, r["abstract"])
    strategy = exhibit("review", "strategy", "交易情景与风险控制")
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
    audit = []
    if job["question"]:
        audit.append("研究要求：" + job["question"])
    topics = d["plan"].get("topics", [])
    for topic in topics:
        audit.append(f"{topic['title']}：{topic['question']}")

    def chapter(owner, default, *paragraphs):
        findings = {title: body for title, *body in d[owner].get("findings", [])}
        parts = []
        heading = lead(paragraphs[0]) or default
        for topic in topics:
            if topic["owner"] != owner:
                continue
            answer, evidence, counter, impact = findings[topic["title"]]
            if not parts:
                heading = lead(answer) or heading
            parts.append(
                f"{answer}\n{evidence}\n投资影响：{impact}\n反证与局限：{counter}"
            )
        return heading, "\n".join(filter(None, [*parts, *paragraphs]))

    quarterly, trend = quarterly_results(
        fin, market["date"], cycle.get("latest_quarter") if cycle else None
    )
    segments = exhibit("business", "segments", "业务拆解与跟踪指标")
    updates = "\n".join(filter(None, [b.get("growth"), b["events"]]))
    if trend:
        add(*chapter("business", "业务模式", b["company"]), segments, "业务模式")
        add("单季业绩与最新进展", updates, quarterly, "业绩跟踪")
        sections[-1]["chart"] = trend
    else:
        add(
            *chapter("business", "业务模式与最新业绩", b["company"], updates),
            quarterly + segments,
            "业务与业绩",
        )
    peers = snapshot("peers", "上市同业估值", ["代码", "日期与市盈率口径"])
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
    add(
        *chapter(
            "industry",
            "行业供需与竞争对照",
            i["industry"],
            i["competition"],
            peer_note if not peers else None,
        ),
        exhibit("industry", "comparison", "核心竞争对手")
        + exhibit("industry", "capacity", "产能释放与供需时间线")
        + exhibit("industry", "balance", "同口径供需增速")
        + peers,
        "供需与竞争",
    )
    if balance := i.get("balance"):
        sections[-1]["chart"] = {
            "title": "行业供需增速对照（%）",
            "labels": [x[0] for x in balance],
            "name": "有效供给",
            "values": [float(x[1][:-1]) for x in balance],
            "series": [{"name": "需求", "values": [float(x[2][:-1]) for x in balance]}],
        }
    add(
        *chapter("quality", "盈利质量与资本结构", q["quality"]),
        exhibit("quality", "cycles", "历史周期与本轮对照")
        + exhibit("quality", "drivers", "利润与现金流的关键变化"),
        "盈利质量",
    )
    series = [x for x in fin["rows"] if x.get("revenue") is not None]
    if series:
        charts = [
            {
                "title": f"历年收入（百万 {fin.get('currency') or '币种未知'}）",
                "labels": [x["year"] for x in series],
                "values": [x["revenue"] for x in series],
            }
        ]
        margins = [
            x for x in series if x["revenue"] > 0 and x.get("gross_profit") is not None
        ]
        if margins:
            charts.append(
                {
                    "title": "历年毛利率（%）",
                    "labels": [x["year"] for x in margins],
                    "values": [
                        round(100 * x["gross_profit"] / x["revenue"], 2)
                        for x in margins
                    ],
                }
            )
        sections[-1]["charts"] = charts
    scenarios, workings = [], []
    for table in v["tables"][3:]:
        if table["title"].startswith("滚动盈利"):
            sections[-1]["tables"].insert(0, table)
        elif table["title"].startswith("同业"):
            scenarios.insert(0, table)
        elif table["title"].startswith(("收入增速情景", "现价倍数", "每股价值敏感性")):
            scenarios.append(table)
        else:
            workings.append(table)
    if timed:
        forecast, paths, drivers, bridge, grid, limits = cycle["tables"]
        add(
            lead(q["forecast"]) or "从已披露业绩推算全年盈利",
            q["forecast"],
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
            lead(r.get("pricing", "")) or "现价要求怎样的长期盈利能力",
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
            "\n".join(filter(None, [q["forecast"], r.get("pricing")])),
            (cycle["tables"] if cycle else []) + scenarios,
        )
        if cycle:
            sections[-1]["charts"] = cycle["charts"]
    gaps = cycle["gaps"] if cycle else []
    add(
        lead(r["gap"]) or "券商评级与市场预期差",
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
        + exhibit("review", "brokers", "公开评级与目标价")
        + snapshot("consensus", "市场一致预期快照", ["指标", "数值"]),
        "市场预期",
    )
    currency = market.get("currency") or "币种未知"
    technicals = market.get("technicals")
    add(
        lead(r.get("technicals", "")) or "技术面与量价验证",
        f"{market['date']} 收盘 {market['price']:,.2f} {currency}。[prices]"
        + ("\n" + r["technicals"] if r.get("technicals") else ""),
        [{"title": f"已收盘日线（{currency}）", "rows": technicals}]
        if technicals
        else [],
        "量价验证",
    )
    monthly = {day[:7]: (day, price) for day, price in market["history"]}
    sections[-1]["chart"] = {
        "title": f"各月末次可用收盘价（{currency}）",
        "labels": [day for day, _ in monthly.values()],
        "values": [round(price, 2) for _, price in monthly.values()],
    }
    volume = market.get("monthly_volume")
    if volume:
        sections[-1]["charts"] = [
            {
                "title": "各月有效交易日日均成交量（万股）",
                "labels": list(volume),
                "values": [round(v / 10000, 2) for v in volume.values()],
            }
        ]
    bars = market.get("recent")
    if bars:
        sections[-1].setdefault("charts", []).append(
            {
                "title": f"近期已收盘日K（{currency}）",
                "kind": "candles",
                "labels": [b["date"][5:] for b in bars],
                "name": "收盘",
                "values": [b["Close"] for b in bars],
                "series": [
                    {"name": name, "values": [b[k] for b in bars]}
                    for k, name in [("Open", "开盘"), ("High", "最高"), ("Low", "最低")]
                ],
            }
        )
    for step in job["steps"].values():
        pending = [u["title"] for u in step.get("units", []) if u.get("deferred")]
        for question in dict.fromkeys(pending + step.get("unresolved", [])):
            audit.append("待核实：" + question)
    add(
        "判断失效条件与未来四季催化剂",
        r["risk"] + "\n" + r["judgement"],
        exhibit("review", "checkpoints", "下期财报验证清单")
        + exhibit("review", "calendar", "未来四季度验证时间线"),
        "风险与跟踪",
    )
    questions = re.sub(
        r"https?://\S+|\[[^\]]*\]", "", "\n".join(audit), flags=re.IGNORECASE
    )
    add(
        "附录：历史财务与估值计算",
        v["notes"] + "\n" + questions,
        v["tables"][:3] + workings,
    )
    refs = references(job["steps"], d)
    body = json.dumps(sections, ensure_ascii=False)
    canonical = {}
    aliases = {}
    for key, link in refs.items():
        if f"[{key}]" in body:
            aliases[key] = canonical.setdefault(link["url"], key)
    add(
        "数据来源",
        "\n".join(
            f"[{k}] {title} · {d[k]['date']} · {d[k]['source']}"
            for k, title in SOURCES.items()
        )
        + "\n[valuation] 程序复算 · 见盈利预测与估值情景及附录"
        + "".join(
            f"\n[{ref}] {link['title']} · {link['url']}"
            for ref, link in refs.items()
            if aliases.get(ref) == ref
        )
        + "\n仅供研究，不构成投资建议。",
    )
    numbers = {
        key: str(n)
        for n, key in enumerate([*SOURCES, "valuation", *canonical.values()], 1)
    }

    def footnotes(text):
        return re.sub(
            r"\[([a-z]+(?::\d+)?)\]",
            lambda m: f"[{numbers.get(aliases.get(m[1], m[1]), m[1])}]",
            text,
        )

    for section in sections:
        section["text"] = footnotes(section["text"])
        if section.get("chart"):
            section["chart"]["labels"] = [
                footnotes(x) for x in section["chart"]["labels"]
            ]
        section["tables"] = [
            dict(
                table, rows=[[footnotes(cell) for cell in row] for row in table["rows"]]
            )
            for table in section["tables"]
        ]
    return {
        "title": f"{job['name']}（{job['symbol']}）投资研究报告",
        "headline": headline,
        "mock": job["mock"],
        "sections": sections,
        "citations": {n: key for key, n in numbers.items()},
        "subtitle": f"行情截至 {market['date']} · 估值基期截至 {timed or fin['date']} · 生成于 {datetime.now(CN):%Y-%m-%d %H:%M}",
    }


def ancestors(steps, k):
    return {
        parent for dep in steps[k]["deps"] for parent in [dep, *ancestors(steps, dep)]
    }


def check_snapshot(kind, result):
    if not isinstance(result, dict) or not all(
        isinstance(result.get(key), str) and result[key].strip()
        for key in ("source", "date")
    ):
        raise ValueError("缺少来源或日期")
    if kind == "financials":
        rows = result.get("rows")
        if (
            not isinstance(rows, list)
            or not rows
            or not all(
                isinstance(row, dict)
                and isinstance(row.get("year"), str)
                and row["year"].strip()
                and (
                    row.get("revenue") is not None or row.get("net_income") is not None
                )
                and all(
                    row.get(k) is None or type(row[k]) in (int, float)
                    for k in ("revenue", "net_income")
                )
                for row in rows
            )
            or rows[-1]["year"] != result["date"]
        ):
            raise ValueError("年度财报为空或格式异常")
    if kind == "prices":
        history = result.get("history")
        if (
            not history
            or type(result["price"]) not in (int, float)
            or history[-1] != [result["date"], result["price"]]
            or not all(
                isinstance(day, str)
                and type(price) in (int, float)
                and isfinite(price)
                and price > 0
                for day, price in history
            )
        ):
            raise ValueError("收盘价与日线不一致")


async def run(job, key, save):
    cfg = job["config"]
    steps = job["steps"]
    limit = asyncio.Semaphore(cfg["concurrency"])
    job.update(status="Running", end=None)
    save(job)

    async def execute(k):
        s = steps[k]
        deps = ancestors(steps, k)
        d = {name: step["result"] for name, step in steps.items() if name in deps}
        s["sources"] = [v["source"] for v in d.values() if v.get("source")]

        async def perform():
            if k in SOURCES:
                options = {}
                if k == "peers" and "comparables" in d["plan"]:
                    options["selection"] = d["plan"]["comparables"]
                return await asyncio.wait_for(
                    data.fetch(k, job["symbol"], **options), cfg["timeout"]
                )
            if k == "valuation":
                return calculate_valuation(d)
            if k == "report":
                return compose(job, d)
            return await analyze(k, job, d, key, save)

        async with limit:
            s["start"] = now()
            retries = cfg["retries"] if k in SOURCES else 0
            for n in range(retries + 1):
                s.update(
                    status="Running" if not n else "Retrying",
                    attempts=s["attempts"] + 1,
                )
                save(job)
                if n:
                    await asyncio.sleep(2 ** (n - 1))
                try:
                    result = await perform()
                    if k in SOURCES:
                        check_snapshot(k, result)
                    json.dumps(result, ensure_ascii=False, allow_nan=False).encode()
                except Exception as exc:  # noqa: BLE001 - isolate errors from each external provider
                    error = {
                        "valuation": "估值计算失败，请核对财报、行情和假设",
                        "report": "报告编制或估值复核失败，未发布本次结果",
                    }.get(k, "数据缺失或返回格式异常")
                    if isinstance(exc, ResearchError):
                        error = str(exc)
                    elif isinstance(exc, (TimeoutError, httpx.TimeoutException)):
                        error = "请求超时"
                    elif isinstance(exc, httpx.HTTPStatusError):
                        error = f"服务返回 HTTP {exc.response.status_code}"
                    elif isinstance(exc, httpx.RequestError):
                        error = "无法连接服务"
                    logger.warning("%s %s: %s", job["id"], k, type(exc).__name__)
                    s["error"] = error
                    if n < retries and not isinstance(exc, ResearchError):
                        continue
                    if k not in OPTIONAL:
                        s.update(status="Failed", end=now())
                        save(job)
                        return
                    result = {"warning": error, "source": "未获取", "date": now()[:10]}
                else:
                    s.pop("error", None)
                if k in SOURCES:
                    s["sources"] = [result["source"]]
                s.pop("draft", None)
                s.update(
                    status="Partial" if result.get("warning") else "Completed",
                    end=now(),
                    result=result,
                )
                save(job)
                return

    running = {}
    try:
        while True:
            for k, s in steps.items():
                if (
                    k not in running
                    and s["status"] == "Pending"
                    and all(steps[x]["status"] in DONE for x in s["deps"])
                ):
                    running[k] = asyncio.create_task(execute(k))
            if not running:
                break
            finished, _ = await asyncio.wait(
                running.values(), return_when=asyncio.FIRST_COMPLETED
            )
            for task in finished:
                task.result()
            running = {k: t for k, t in running.items() if t not in finished}
    finally:
        for t in running.values():
            t.cancel()
        await asyncio.gather(*running.values(), return_exceptions=True)
    states = {s["status"] for s in steps.values()}
    if steps["report"]["status"] in DONE:
        job.pop("previous_report", None)
    job.update(
        status="Failed"
        if "Failed" in states
        else "Partial"
        if "Partial" in states
        else "Completed",
        end=now(),
    )
    save(job)
