"""FastAPI web entrypoint: settings, prompt config, jobs, SSE streaming, and exports."""

import asyncio
import json
import logging
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import data, workflow
from .config import PromptUpdate, SettingsUpdate
from .exports import export
from .prompts import PROMPT_INDEX, list_prompt_specs
from .storage import Store
from .web import references

STATIC = Path(__file__).parent / "static"
logger = logging.getLogger(__name__)
workers: dict[str, asyncio.Task] = {}
listeners: dict[str, set[asyncio.Queue]] = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    store = app.state.store = Store.open()
    app.state.db = store.db
    for job in store.active_jobs():
        stop(job, "Failed", "服务中断，请确认后重试未完成任务")
    yield
    active = list(workers.values())
    for task in active:
        task.cancel()
    await asyncio.gather(*active, return_exceptions=True)
    store.close()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=STATIC))


@app.exception_handler(RequestValidationError)
async def invalid(request, exc):
    return JSONResponse(
        {"detail": "请检查输入：" + str(exc.errors()[0]["loc"][-1])}, 422
    )


def save(job: dict) -> None:
    body = app.state.store.save_job(job)
    for queue in listeners.get(job["id"], []):
        if queue.full():
            queue.get_nowait()
        queue.put_nowait((body, job["status"]))


def stop(job: dict, state: str, reason: str) -> None:
    for s in job["steps"].values():
        if s["status"] in workflow.ACTIVE:
            for unit in s.get("units", []):
                if unit["status"] in ("Running", "Retrying"):
                    unit.update(status=state, error=reason)
                    s["events"].append(reason)
            s.update(
                status="Cancelled" if s["status"] == "Pending" else state,
                error=reason,
                end=workflow.now(),
            )
    job.update(status=state, end=workflow.now(), error=reason)
    save(job)


def settings() -> tuple[dict, str]:
    return app.state.store.load_settings()


@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/settings")
async def preferences():
    cfg, key = settings()
    return dict(**cfg, configured=bool(key))


@app.put("/api/settings")
async def update(form: SettingsUpdate):
    old, secret = settings()
    cfg = form.model_dump(mode="json", exclude={"key", "clear"})
    if old["base"] != cfg["base"] or form.clear:
        secret = ""
    secret = form.key.get_secret_value().strip() or secret
    cfg["model"] = cfg["model"].strip()
    if secret and not (cfg["base"] and cfg["model"]):
        raise HTTPException(422, "请填写 Base URL 和模型名称")
    app.state.store.save_settings(cfg, secret)
    return await preferences()


@app.get("/api/prompts")
async def get_prompts():
    overrides = app.state.store.load_prompt_overrides()
    return {"items": list_prompt_specs(overrides)}


@app.put("/api/prompts")
async def update_prompts(body: PromptUpdate):
    try:
        overrides = app.state.store.save_prompt_overrides(body.overrides)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return {"items": list_prompt_specs(overrides)}


@app.delete("/api/prompts")
async def reset_all_prompts():
    overrides = app.state.store.reset_prompts()
    return {"items": list_prompt_specs(overrides)}


@app.delete("/api/prompts/{key:path}")
async def reset_prompt(key: str):
    if key not in PROMPT_INDEX:
        raise HTTPException(404, "Prompt 配置项不存在")
    overrides = app.state.store.reset_prompts(key)
    return {"items": list_prompt_specs(overrides)}


@app.get("/api/search")
async def search(q: str):
    try:
        return await asyncio.wait_for(data.search(q.strip()[:80]), 15)
    except Exception as exc:  # noqa: BLE001 - never expose vendor responses
        logger.warning("search failed: %s", type(exc).__name__)
        raise HTTPException(502, "证券查询失败，请检查数据源") from None


@app.get("/api/jobs")
async def history():
    return app.state.store.list_jobs()


@app.get("/api/jobs/{id}")
async def get(id: str):
    job = app.state.store.get_job(id)
    if not job:
        raise HTTPException(404, "研究记录不存在")
    return job


def launch(job: dict) -> dict:
    cfg, key = settings()
    if not (cfg["base"] and cfg["model"] and key):
        raise HTTPException(400, "请先在设置中填写 Base URL、模型名称和 API Key")
    id = job["id"]
    if id in workers:
        raise HTTPException(409, "任务执行中")
    if any(
        u.get("response_id") for s in job["steps"].values() for u in s.get("units", [])
    ) and any(cfg[k] != job["config"][k] for k in ("base", "model")):
        raise HTTPException(409, "后台请求尚未取回，请恢复原模型和接口地址后继续")
    overrides = app.state.store.load_prompt_overrides()
    job.update(config=cfg, status="Pending", end=None)
    if overrides:
        job["prompts"] = overrides
    else:
        job.pop("prompts", None)
    job.pop("error", None)
    save(job)

    async def worker():
        try:
            await workflow.run(job, key, save)
        except (ValueError, TypeError, RecursionError) as exc:
            # A non-serializable in-memory result cannot be saved even as a failure.
            logger.error("workflow %s: %s", id, type(exc).__name__)
            stop(await get(id), "Failed", "结果格式异常，已保留最近一次检查点")
        except Exception as exc:  # noqa: BLE001 - persist terminal state on unexpected worker errors
            logger.error("workflow %s: %s", id, type(exc).__name__)
            stop(job, "Failed", "工作流异常，请重试")

    task = workers[id] = asyncio.create_task(worker())
    task.add_done_callback(lambda _: workers.pop(id, None))
    return {"id": id}


class Query(BaseModel):
    symbol: str = Field(pattern=r"^[A-Za-z0-9.\-]{1,20}$")
    question: str = Field("", max_length=2000)
    source: Literal["Yahoo"] | None = None


@app.post("/api/jobs")
async def create(q: Query):
    options = await search(q.symbol)
    matches = [x for x in options if x["symbol"] == q.symbol.upper()]
    if len(matches) != 1:
        raise HTTPException(400, "请从搜索结果确认证券")
    item = matches[0]
    job = {
        "id": uuid.uuid4().hex,
        "symbol": item["symbol"],
        "name": item["name"],
        "market": item["market"],
        "question": q.question,
        "mock": False,
        "start": workflow.now(),
        "steps": workflow.tasks(),
    }
    return launch(job)


@app.post("/api/jobs/{id}/retry")
async def retry(id: str, step: str = ""):
    job = await get(id)
    if job["mock"] or job["status"] not in ("Failed", "Partial", "Cancelled"):
        raise HTTPException(409, "该研究无法恢复，请新建研究")
    steps = job["steps"]
    if step and steps.get(step, {}).get("status") not in (
        "Failed",
        "Cancelled",
        "Partial",
    ):
        raise HTTPException(400, "不可重试此步骤")
    fresh = workflow.tasks()
    if "news" in steps:
        # Legacy analyses only searched once and cannot supply per-agent citations.
        job["steps"] = fresh
        return launch(job)
    targets = {step} if step else set()
    if not step and job["status"] == "Partial":
        targets = {k for k, s in steps.items() if s["status"] == "Partial"}
    if job["status"] == "Partial" and steps["report"].get("result"):
        job["previous_report"] = {
            "result": steps["report"]["result"],
            "references": references(steps, steps),
        }
    for k, s in steps.items():
        if targets & workflow.ancestors(steps, k) or (
            k in targets and s["status"] == "Partial"
        ):
            if any(u.get("response_id") for u in s.get("units", [])):
                raise HTTPException(
                    409, "下游有未取回的后台请求，请先恢复研究再刷新数据"
                )
            steps[k] = fresh[k]
        elif s["status"] not in workflow.DONE:
            s.update(status="Pending", end=None)
            s.pop("error", None)
    return launch(job)


@app.post("/api/jobs/{id}/cancel")
async def cancel(id: str):
    task = workers.get(id)
    if not task or task.done():
        raise HTTPException(409, "任务已结束")
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    stop(await get(id), "Cancelled", "用户取消")
    return {"id": id}


@app.delete("/api/jobs/{id}")
async def delete(id: str):
    if id in workers:
        raise HTTPException(409, "请先取消任务")
    app.state.store.delete_job(id)
    return {"id": id}


@app.get("/api/jobs/{id}/events")
async def stream(id: str):
    await get(id)

    async def events():
        # Every event is a complete snapshot. Slow clients only need the latest.
        queue: asyncio.Queue = asyncio.Queue(maxsize=1)
        listeners.setdefault(id, set()).add(queue)
        try:
            job = await get(id)
            body, state = json.dumps(job), job["status"]
            while True:
                yield "data: " + body + "\n\n"
                if state not in workflow.ACTIVE:
                    return
                while True:
                    try:
                        body, state = await asyncio.wait_for(queue.get(), 15)
                        break
                    except TimeoutError:
                        yield "event: ping\ndata: {}\n\n"
        finally:
            listeners[id].remove(queue)
            if not listeners[id]:
                del listeners[id]

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"X-Accel-Buffering": "no", "Cache-Control": "no-store"},
    )


@app.get("/api/jobs/{id}/export/{fmt}")
async def download(
    id: str, fmt: Literal["html", "md", "pdf", "docx"], previous: bool = False
):
    job = await get(id)
    if previous:
        if not job.get("previous_report"):
            raise HTTPException(409, "刷新前的报告已被替换，请重新打开研究记录")
        report = job["previous_report"]["result"]
    elif job["status"] in workflow.DONE:
        report = job["steps"]["report"]["result"]
    else:
        raise HTTPException(409, "报告尚未生成")
    result = await asyncio.to_thread(export, report, fmt)
    types = {
        "html": "text/html",
        "md": "text/markdown",
        "pdf": "application/pdf",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    }
    return Response(
        result,
        media_type=types[fmt],
        headers={
            "Content-Disposition": f'attachment; filename="{job["symbol"]}-{id}{"-previous" if previous else ""}.{fmt}"'
        },
    )
