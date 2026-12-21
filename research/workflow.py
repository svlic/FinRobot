import asyncio
import json
import logging
from datetime import UTC, datetime

import httpx

from . import data, valuation
from .analysts import analyze

logger = logging.getLogger(__name__)
SOURCES = {
    "profile": "公司档案",
    "financials": "历年财报",
    "prices": "市场行情",
    "news": "近期新闻",
    "peers": "竞争对手",
    "consensus": "一致预期",
}
OPTIONAL = {"news", "peers", "consensus"}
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
    ]
    specs.extend(
        (k, "采集" + SOURCES[k], "tool", ["plan"])
        for k in ("news", "financials", "peers", "prices", "consensus")
    )
    specs.extend(
        [
            ("business", "分析商业模式与事件", "fundamental", ["news", "financials"]),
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
    )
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
    rows = fin["rows"]
    sections = []

    def add(title, text, tables=None):
        sections.append({"title": title, "text": text, "tables": tables or []})

    def details(k):
        return "\n".join(
            f"{key}：{val if val is not None else '暂无'}"
            for key, val in d[k].items()
            if key not in ("date", "source")
        )

    warnings = "；".join(
        f"{SOURCES.get(k, k)}：{x['warning']}" for k, x in d.items() if x.get("warning")
    )
    b, i, q, r = d["business"], d["industry"], d["quality"], d["review"]
    add(
        "核心投资摘要",
        r["abstract"]
        + "\n"
        + v["summary"]
        + ("\n数据局限：" + warnings if warnings else ""),
    )
    add(
        "公司概况与商业模式",
        f"{p['market']} · {p['industry']} · {fin['currency']}\n" + b["company"],
    )
    add("行业发展及市场空间", i["industry"])
    add("竞争格局与竞争优势", i["competition"] + "\n" + details("peers"))
    add(
        "历史财务表现",
        f"财年截至 {rows[-1]['year']}，金额单位：百万 {fin['currency']}。",
        v["tables"][:1],
    )
    series = [x for x in rows if x.get("revenue") is not None]
    if series:
        sections[-1]["chart"] = {
            "title": "营业收入",
            "labels": [str(x["year"]) for x in series],
            "values": [x["revenue"] for x in series],
        }
    add("盈利质量与现金流", q["quality"], v["tables"][1:3])
    add("未来增长驱动力", b["growth"])
    forecast = [t for t in v["tables"][3:] if t["title"].startswith("自主预测")]
    labels = {
        "growth": "年收入增长率",
        "tax_rate": "税率",
        "terminal_growth": "永续增长率",
        "wacc": "WACC",
    }
    add(
        "盈利预测",
        q["forecast"]
        + "\n自主假设（非管理层指引）："
        + "，".join(f"{labels[k]} {a:.2%}" for k, a in q["assumptions"].items()),
        forecast,
    )
    add(
        "估值及情景分析",
        v["summary"] + "\n" + v["notes"],
        [t for t in v["tables"][3:] if t not in forecast],
    )
    add(
        "市场预期与预期差",
        f"{market['date']} · {market['price']} {market['currency']}\n"
        + r["gap"]
        + "\n"
        + details("consensus"),
    )
    monthly = {day[:7]: (day, price) for day, price in market["history"]}
    sections[-1]["chart"] = {
        "title": f"各月末次可用收盘价（{market['currency']}）",
        "labels": [day for day, _ in monthly.values()],
        "values": [price for _, price in monthly.values()],
    }
    add("潜在催化剂", b["events"] + "\n" + details("news"))
    add("风险及反方观点", r["risk"])
    add("综合投资判断", r["judgement"])
    add(
        "数据来源",
        "\n".join(
            f"[{k}] {title} · {d[k]['date']} · {d[k]['source']}"
            for k, title in SOURCES.items()
        )
        + "\n仅供研究，不构成投资建议。",
    )
    return {
        "title": f"{job['name']}（{job['symbol']}）深度研究",
        "mock": job["mock"],
        "sections": sections,
        "subtitle": f"行情截止 {market['date']} · 生成于 {datetime.now(UTC):%Y-%m-%d %H:%M UTC} · {job['depth']}研究\n研究要求：{job['question'] or '综合研究'}",
    }


def ancestors(steps, k):
    return {
        parent for dep in steps[k]["deps"] for parent in [dep, *ancestors(steps, dep)]
    }


class BudgetError(Exception):
    pass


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

        def usage(u):
            tokens = u.get("total_tokens") or 0
            job["tokens"] += tokens
            s["tokens"] = s.get("tokens", 0) + tokens
            cost = u.get("cost")
            if cost is None and cfg["rate"] and tokens:
                cost = tokens * cfg["rate"] / 1e6
            if cost is None:
                job["unknown"] = True
            else:
                job["cost"] += cost
            save(job)

        async def perform():
            if k in SOURCES:
                if k == "news" and cfg["search"] == "关闭":
                    return {
                        "source": "已关闭",
                        "date": now()[:10],
                        "info": "未检索新闻",
                    }
                return await data.fetch(k, job["symbol"], job["mock"])
            if k == "valuation":
                return valuation.calculate(
                    d["profile"],
                    d["financials"],
                    d["prices"],
                    d["quality"]["assumptions"],
                )
            if k == "report":
                return compose(job, d)
            if cfg["budget"] and (job["unknown"] or job["cost"] >= cfg["budget"]):
                raise BudgetError
            return await analyze(k, s["actor"], job, d, key, usage)

        async with limit:
            s["start"] = now()
            for n in range(cfg["retries"] + 1):
                s.update(
                    status="Running" if not n else "Retrying",
                    attempts=s["attempts"] + 1,
                )
                save(job)
                if n:
                    await asyncio.sleep(2 ** (n - 1))
                try:
                    result = await asyncio.wait_for(perform(), cfg["timeout"])
                    json.dumps(result, allow_nan=False)
                except Exception as exc:  # noqa: BLE001 - isolate errors from each external provider
                    error = "数据缺失或返回格式异常"
                    if isinstance(exc, BudgetError):
                        error = "已达到预算或费用未知，停止后续调用"
                    elif isinstance(exc, (TimeoutError, httpx.TimeoutException)):
                        error = "请求超时"
                    elif isinstance(exc, httpx.HTTPStatusError):
                        error = f"服务返回 HTTP {exc.response.status_code}"
                    elif isinstance(exc, httpx.RequestError):
                        error = "无法连接服务"
                    elif str(exc).startswith("模型输出"):
                        error = "模型输出未通过格式和数字检查"
                    logger.warning("%s %s: %s", job["id"], k, type(exc).__name__)
                    s["error"] = error
                    if n < cfg["retries"] and not isinstance(exc, BudgetError):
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
    job.update(
        status="Failed"
        if "Failed" in states
        else "Partial"
        if "Partial" in states
        else "Completed",
        end=now(),
    )
    save(job)
