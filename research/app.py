import asyncio
import json
import logging
import os
import sqlite3
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, SecretStr
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import data, workflow
from .analysts import Settings
from .exports import export

STATIC = Path(__file__).parent / "static"
logger = logging.getLogger(__name__)
workers = {}
listeners = {}


@asynccontextmanager
async def lifespan(app):
    folder = Path(os.getenv("RESEARCH_HOME", Path.home() / ".finrobot-research"))
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = app.state.db = sqlite3.connect(folder / "research.db")
    (folder / "research.db").chmod(0o600)
    db.executescript("""CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, body TEXT);
    CREATE TABLE IF NOT EXISTS settings(id INTEGER PRIMARY KEY,config TEXT,secret TEXT);""")
    for (row,) in db.execute(
        "SELECT body FROM jobs WHERE json_extract(body,'$.status') IN ('Pending','Running')"
    ).fetchall():
        job = json.loads(row)
        stop(job, "Failed", "服务中断，请确认后重试未完成任务")
    yield
    active = list(workers.values())
    for task in active:
        task.cancel()
    await asyncio.gather(*active, return_exceptions=True)
    db.close()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)
app.add_middleware(
    TrustedHostMiddleware,
    allowed_hosts=os.getenv("RESEARCH_HOSTS", "localhost,127.0.0.1,testserver").split(
        ","
    ),
)
app.mount("/static", StaticFiles(directory=STATIC))


@app.middleware("http")
async def protect(request: Request, call_next):
    if (
        request.method not in ("GET", "HEAD")
        and request.headers.get("X-Research") != "1"
    ):
        return Response(status_code=403)
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'"
    )
    return response


@app.exception_handler(RequestValidationError)
async def invalid(request, exc):
    return JSONResponse(
        {"detail": "请检查输入：" + str(exc.errors()[0]["loc"][-1])}, 422
    )


def save(job):
    body = json.dumps(job, ensure_ascii=False, allow_nan=False)
    with app.state.db as db:
        db.execute("INSERT OR REPLACE INTO jobs VALUES (?,?)", (job["id"], body))
    for queue in listeners.get(job["id"], []):
        if queue.full():
            queue.get_nowait()
        queue.put_nowait((body, job["status"]))


def stop(job, state, reason):
    for s in job["steps"].values():
        if s["status"] in workflow.ACTIVE:
            s.update(
                status="Cancelled" if s["status"] == "Pending" else state,
                error=reason,
                end=workflow.now(),
            )
    job.update(status=state, end=workflow.now(), error=reason)
    save(job)


def settings():
    row = app.state.db.execute("SELECT config,secret FROM settings").fetchone()
    if row:
        return json.loads(row[0]), row[1]
    return Settings(
        base=os.getenv("LLM_BASE", "https://api.openai.com/v1"),
        model=os.getenv("LLM_MODEL", "gpt-4.1-mini"),
    ).model_dump(mode="json"), os.getenv("LLM_KEY", "")


@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/settings")
async def preferences():
    cfg, key = settings()
    return dict(**cfg, configured=bool(key))


class Update(Settings):
    key: SecretStr = SecretStr("")
    clear: bool = False


@app.put("/api/settings")
async def update(form: Update):
    old, secret = settings()
    cfg = form.model_dump(mode="json", exclude={"key", "clear"})
    if old["base"] != cfg["base"] or form.clear:
        secret = ""
    with app.state.db as db:
        db.execute(
            "INSERT OR REPLACE INTO settings VALUES (1,?,?)",
            (json.dumps(cfg), form.key.get_secret_value().strip() or secret),
        )
    return await preferences()


@app.get("/api/search")
async def search(q: str):
    try:
        return await asyncio.wait_for(
            data.search(q.strip()[:80], settings()[0]["source"] == "Mock"), 15
        )
    except Exception as exc:  # noqa: BLE001 - never expose vendor responses
        logger.warning("search failed: %s", type(exc).__name__)
        raise HTTPException(502, "证券查询失败，请检查数据源") from None


@app.get("/api/jobs")
async def history():
    keys = (
        "id",
        "symbol",
        "name",
        "market",
        "start",
        "end",
        "depth",
        "status",
        "mock",
        "question",
    )
    fields = ",".join(f"json_extract(body,'$.{key}')" for key in keys)
    return [
        dict(zip(keys, row))
        for row in app.state.db.execute(
            f"SELECT {fields} FROM jobs ORDER BY coalesce(json_extract(body,'$.end'),json_extract(body,'$.start')) DESC, rowid DESC"
        )
    ]


@app.get("/api/jobs/{id}")
async def get(id: str):
    row = app.state.db.execute("SELECT body FROM jobs WHERE id=?", (id,)).fetchone()
    if not row:
        raise HTTPException(404, "研究记录不存在")
    return json.loads(row[0])


def launch(job, cfg, key):
    id = job["id"]
    if not job["mock"] and not key:
        raise HTTPException(400, "请先在设置中填写 API Key")
    if id in workers:
        raise HTTPException(409, "任务执行中")
    job.update(config=cfg, status="Pending", end=None)
    job.pop("error", None)
    save(job)

    async def worker():
        try:
            await workflow.run(job, key, save)
        except Exception as exc:  # noqa: BLE001 - persist terminal state on unexpected worker errors
            logger.error("workflow %s: %s", id, type(exc).__name__)
            stop(job, "Failed", "工作流异常，请重试")

    task = workers[id] = asyncio.create_task(worker())
    task.add_done_callback(lambda _: workers.pop(id, None))
    return {"id": id}


class Query(BaseModel):
    symbol: str = Field(pattern=r"^[A-Za-z0-9.\-]{1,20}$")
    question: str = Field("", max_length=2000)
    depth: Literal["标准", "深入"]
    source: Literal["Mock", "Yahoo"]


@app.post("/api/jobs")
async def create(q: Query):
    options = await search(q.symbol)
    matches = [x for x in options if x["symbol"] == q.symbol.upper()]
    if len(matches) != 1:
        raise HTTPException(400, "请从搜索结果确认证券")
    cfg, key = settings()
    if q.source != cfg["source"]:
        raise HTTPException(409, "数据源已变更，请刷新页面")
    item = matches[0]
    job = {
        "id": uuid.uuid4().hex,
        "symbol": item["symbol"],
        "name": item["name"],
        "market": item["market"],
        "depth": q.depth,
        "question": q.question,
        "mock": cfg["source"] == "Mock",
        "start": workflow.now(),
        "steps": workflow.tasks(),
        "tokens": 0,
        "cost": 0,
        "unknown": False,
    }
    return launch(job, cfg, key)


@app.post("/api/jobs/{id}/retry")
async def retry(id: str, step: str = ""):
    job = await get(id)
    cfg, key = settings()
    if (
        job["status"] not in ("Failed", "Partial", "Cancelled")
        or cfg["source"] != job["config"]["source"]
    ):
        raise HTTPException(409, "只能使用原数据源恢复未完成的研究")
    steps = job["steps"]
    if step and steps.get(step, {}).get("status") not in (
        "Failed",
        "Cancelled",
        "Partial",
    ):
        raise HTTPException(400, "不可重试此步骤")
    fresh = workflow.tasks()
    targets = (
        {step} if step else {k for k, s in steps.items() if s["status"] == "Partial"}
    )
    for k, s in steps.items():
        if s["status"] not in workflow.DONE or targets & (
            {k} | workflow.ancestors(steps, k)
        ):
            steps[k] = fresh[k]
    return launch(job, cfg, key)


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
    with app.state.db as db:
        db.execute("DELETE FROM jobs WHERE id=?", (id,))
    return {"id": id}


@app.get("/api/jobs/{id}/events")
async def stream(id: str):
    await get(id)

    async def events():
        queue = asyncio.Queue(maxsize=32)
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
                        yield ": ping\n\n"
        finally:
            listeners[id].remove(queue)
            if not listeners[id]:
                del listeners[id]

    return StreamingResponse(
        events(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"}
    )


@app.get("/api/jobs/{id}/export/{fmt}")
async def download(id: str, fmt: Literal["html", "md", "pdf", "docx"]):
    job = await get(id)
    if job["status"] not in workflow.DONE:
        raise HTTPException(409, "报告尚未生成")
    result = await asyncio.to_thread(export, job["steps"]["report"]["result"], fmt)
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
            "Content-Disposition": f'attachment; filename="{job["symbol"]}-{id}.{fmt}"'
        },
    )
