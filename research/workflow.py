import asyncio
import json
import logging
import re
from datetime import UTC, datetime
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
    "peers": "竞争对手",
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


def now():
    return datetime.now(UTC).isoformat(timespec="seconds")


def tasks():
    specs = [
        ("profile", "确认公司与行业", "tool", []),
        ("plan", "制定研究计划", "lead", ["profile"]),
        *(
            (k, "采集" + SOURCES[k], "tool", ["plan"])
            for k in ("financials", "peers", "prices", "consensus")
        ),
        ("business", "分析商业模式与事件", "fundamental", ["financials"]),
        ("industry", "比较行业与竞争优势", "fundamental", ["peers"]),
        (
            "quality",
            "评估财务质量与预测假设",
            "finance",
            ["financials", "consensus", "prices"],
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


def compose(job, d):
    p, fin, market, v = d["profile"], d["financials"], d["prices"], d["valuation"]
    check = valuation.calculate(p, fin, market, d["quality"]["assumptions"])
    if check != v:
        raise ValueError("估值复算结果不一致")
    sections = []

    def add(title, text, tables=None):
        sections.append({"title": title, "text": text, "tables": tables or []})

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
            if name in ("date", "source", "warning") or value is None:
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
        if x.get("warning")
    )
    b, i, q, r = d["business"], d["industry"], d["quality"], d["review"]
    add(
        "执行摘要与仓位策略",
        r["abstract"]
        + "\n"
        + v["summary"]
        + ("\n数据局限：" + warnings if warnings else ""),
        exhibit("review", "strategy", "交易情景与风险控制"),
    )
    findings = {
        title: body
        for branch in (b, i, q)
        for title, *body in branch.get("findings", [])
    }
    for topic in d["plan"].get("topics", []):
        answer, evidence, counter, impact = findings[topic["title"]]
        add(
            topic["title"],
            f"{topic['question']}\n{answer}\n{evidence}\n反证与局限：{counter}\n对判断的影响：{impact}",
        )
    add(
        "业务模式与最新业绩",
        "\n".join(filter(None, [b["company"], b.get("growth"), b["events"]])),
        exhibit("business", "segments", "业务拆解与跟踪指标"),
    )
    add(
        "盈利质量与资本结构",
        q["quality"],
        exhibit("quality", "drivers", "利润与现金流的关键变化"),
    )
    add(
        "行业供需与竞争对照",
        i["industry"] + "\n" + i["competition"],
        exhibit("industry", "comparison", "核心竞争对手")
        + snapshot("peers", "可比公司估值", ["代码", "日期与市盈率口径"]),
    )
    scenarios, workings = [], []
    for table in v["tables"][3:]:
        if table["title"].startswith(("收入增速情景", "现价倍数", "每股价值敏感性")):
            scenarios.append(table)
        else:
            workings.append(table)
    add(
        "盈利预测与估值情景",
        "\n".join(filter(None, [q["forecast"], r.get("pricing")])),
        scenarios,
    )
    add(
        "券商评级与市场预期差",
        r["gap"],
        exhibit("review", "brokers", "公开评级与目标价")
        + snapshot("consensus", "市场一致预期快照", ["指标", "数值"]),
    )
    currency = market.get("currency") or "币种未知"
    technicals = market.get("technicals")
    add(
        "技术面与量价验证",
        f"{market['date']} 收盘 {market['price']:,.2f} {currency}。[prices]"
        + ("\n" + r["technicals"] if r.get("technicals") else ""),
        [{"title": f"已收盘日线（{currency}）", "rows": technicals}]
        if technicals
        else [],
    )
    monthly = {day[:7]: (day, price) for day, price in market["history"]}
    sections[-1]["chart"] = {
        "title": f"各月末次可用收盘价（{currency}）",
        "labels": [day for day, _ in monthly.values()],
        "values": [round(price, 2) for _, price in monthly.values()],
    }
    risks = [r["risk"], r["judgement"]]
    for step in job["steps"].values():
        for unit in step.get("units", []):
            if unit.get("deferred"):
                # Unverified follow-ups are questions, never a source of citations.
                question = re.sub(
                    r"https?://\S+|\[[^\]]*\]", "", unit["title"], flags=re.IGNORECASE
                )
                risks.append("补充核查未完成：" + " ".join(question.split()))
    add(
        "风险与下期财报复核",
        "\n".join(risks),
        exhibit("review", "checkpoints", "下期财报验证清单"),
    )
    add("附录：历史财务与估值计算", v["notes"], v["tables"][:3] + workings)
    series = [x for x in fin["rows"] if x.get("revenue") is not None]
    if series:
        sections[-1]["chart"] = {
            "title": f"营业收入（百万 {fin.get('currency') or '币种未知'}）",
            "labels": [str(x["year"]) for x in series],
            "values": [x["revenue"] for x in series],
        }
    refs = references(job["steps"], d)
    body = json.dumps(sections, ensure_ascii=False)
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
            if f"[{ref}]" in body
        )
        + "\n仅供研究，不构成投资建议。",
    )
    return {
        "title": f"{job['name']}（{job['symbol']}）投资研究报告",
        "mock": job["mock"],
        "sections": sections,
        "subtitle": f"行情截至 {market['date']} · 估值基年截至 {fin['date']} · 生成于 {datetime.now(UTC):%Y-%m-%d %H:%M UTC}"
        + (f"\n研究要求：{job['question']}" if job["question"] else ""),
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
                return await asyncio.wait_for(
                    data.fetch(k, job["symbol"]), cfg["timeout"]
                )
            if k == "valuation":
                return valuation.calculate(
                    d["profile"],
                    d["financials"],
                    d["prices"],
                    d["quality"]["assumptions"],
                )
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
