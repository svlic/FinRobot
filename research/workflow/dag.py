"""Composable DAG workflow engine, step specs, and snapshot validation."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from math import isfinite

import httpx

from .. import valuation
from ..data import CN
from ..web import ResearchError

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

PIPELINE_SPECS = (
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
)


def now() -> str:
    return datetime.now(CN).isoformat(timespec="seconds")


def tasks() -> dict[str, dict]:
    return {
        k: {
            "title": t,
            "role": ROLES[r],
            "actor": r,
            "deps": list(d),
            "status": "Pending",
            "attempts": 0,
        }
        for k, t, r, d in PIPELINE_SPECS
    }


def ancestors(steps: dict, k: str) -> set[str]:
    return {
        parent for dep in steps[k]["deps"] for parent in [dep, *ancestors(steps, dep)]
    }


def calculate_valuation(d: dict) -> dict:
    return valuation.calculate(
        d["profile"],
        d["financials"],
        d["prices"],
        d["quality"]["assumptions"],
        d["consensus"],
        d["peers"],
        d["quality"].get("method"),
    )


def check_snapshot(kind: str, result: dict) -> None:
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


async def run(job: dict, key: str, save) -> None:
    # Resolve analyze/compose/data via package so monkeypatches in tests work transparently.
    from . import analyze as run_analyze
    from . import compose as build_report
    from . import data as market_data

    cfg = job["config"]
    steps = job["steps"]
    limit = asyncio.Semaphore(cfg["concurrency"])
    job.update(status="Running", end=None)
    save(job)

    async def execute(k: str) -> None:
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
                    market_data.fetch(k, job["symbol"], **options), cfg["timeout"]
                )
            if k == "valuation":
                return calculate_valuation(d)
            if k == "report":
                return build_report(job, d)
            return await run_analyze(k, job, d, key, save)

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
