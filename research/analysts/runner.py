"""Composable single-step analyst runner with configurable budgets and checkpoints."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from email.utils import parsedate_to_datetime
from time import monotonic, time

import httpx

from ..config import DEFAULT_SEARCH_BUDGETS
from ..prompts import (
    DEFAULT_PROMPTS,
    FOCUS,
    METHODS,
    build_instructions,
    resolve_prompts,
    scope_for,
)
from ..valuation import framework
from ..web import ComplexityError, ResearchError, references
from .context import context_for, method_for
from .validator import OutputError, validate

MAX_SEARCHES = 6
MAX_DEPTH = 2
MAX_REQUESTS = 12
READ_TIMEOUT = "读取空闲超时，原请求状态未知"
DEADLINE = "执行时限已到"
GATEWAY_TIMEOUT = "网关超时，原请求状态未知"
logger = logging.getLogger(__name__)


def unit(title, depth=0, fields=None, *, topic=None):
    return {
        "title": title,
        "topic": topic,
        "depth": depth,
        "fields": fields,
        "kind": "format" if fields else "search",
        "status": "Pending",
        "attempts": 0,
    }


def _search_limit(step: str, cfg: dict, data: dict) -> int:
    budgets = cfg.get("search_budgets")
    if isinstance(budgets, dict) and step in budgets:
        limit = int(budgets[step])
    else:
        limit = DEFAULT_SEARCH_BUDGETS.get(step, MAX_SEARCHES)
    if step == "quality" and method_for(data) == "cycle":
        # Cycle DCF schedules 2 dedicated search units alongside topic searches.
        limit = max(limit, 5)
    return min(MAX_SEARCHES, max(1, limit))


def _depth_limit(cfg: dict) -> int:
    if "max_depth" in cfg and cfg["max_depth"] is not None:
        return min(MAX_DEPTH, max(0, int(cfg["max_depth"])))
    return MAX_DEPTH


def remaining(state, max_searches=MAX_SEARCHES):
    return max(0, max_searches - sum(u["kind"] == "search" for u in state["units"]))


def record_search(
    step,
    state,
    current,
    text,
    calls,
    links,
    refs,
    *,
    max_searches=MAX_SEARCHES,
    max_depth=MAX_DEPTH,
    max_requests=MAX_REQUESTS,
):
    if not any(c["status"] == "completed" for c in calls):
        raise ResearchError(
            "未收到已完成的 web_search_call，无法确认原生联网，请检查模型和接口支持"
        )
    parts = re.split(r"(?m)^[ \t]*FOLLOW_UP[:：][ \t]*", text)
    notes = parts[0].strip()
    if not notes or not links:
        raise ResearchError(
            "联网请求未返回有效笔记和 url_citation 网页引用，无法核验来源"
        )
    ids = {link["url"]: ref for ref, link in refs.items() if ref.startswith(step + ":")}
    turn = {"topic": current["title"], "calls": calls, "citations": {}}
    if current.get("topic"):
        turn["assignment"] = current["topic"]
    for url, title in links.items():
        ref = ids.setdefault(url, f"{step}:{len(ids) + 1}")
        turn["citations"][ref] = refs.get(ref, {"url": url, "title": title})
    current["notes"] = notes
    state["rounds"].append(turn)
    questions = [p.strip() for p in parts[1:] if p.strip()]
    if questions:
        turn["follow_up"] = "；".join(questions)
    seen = {u["title"].casefold() for u in state["units"] if u is not current}
    seen.update(q.casefold() for q in state.get("unresolved", []))
    # Leave one generation for each queued search and one for the final JSON.
    pending = sum(u["status"] == "Pending" for u in state["units"])
    per_round_cap = 1 if max_depth <= 1 else 2
    slots = min(
        per_round_cap,
        remaining(state, max_searches),
        max_requests - state["requests"] - pending - 1,
    )
    scheduled = 0
    for question in questions:
        key = question[:300].casefold()
        if key in seen:
            continue
        seen.add(key)
        if (
            key == current["title"].casefold()
            or scheduled >= slots
            or current["depth"] >= max_depth
            or len(question) > 300
        ):
            if not state.get("unresolved"):
                state["events"].append(
                    "重复或超出拆解范围的追问已列入待核实问题，整理时披露"
                )
            state.setdefault("unresolved", []).append(question[:300])
        else:
            scheduled += 1
            state["units"].append(
                unit(question, current["depth"] + 1, topic=current.get("topic"))
            )


def defer_follow_up(state, current):
    if (
        current["kind"] != "search"
        or not current["depth"]
        or current.get("response_id")
        or not any(
            turn.get("assignment") == current.get("topic") and turn["citations"]
            for turn in state["rounds"]
        )
    ):
        return False
    current.update(status="Partial", deferred=True)
    gaps = state.setdefault("unresolved", [])
    if current["title"] not in gaps:
        gaps.append(current["title"])
    state["events"].append("补充核查未完成，已列为待核实问题，保留已有证据继续研究")
    return True


def split(
    step, state, current, *, max_searches=MAX_SEARCHES, max_requests=MAX_REQUESTS
):
    depth = current["depth"] + 1
    if depth > MAX_DEPTH:
        return False
    fields = current["fields"]
    pending = sum(u["status"] == "Pending" for u in state["units"])
    available = max_requests - state["requests"] - pending
    if fields and len(fields) > 1 and available >= 2:
        keys = list(fields)
        middle = len(keys) // 2
        children = [
            unit(
                "整理："
                + "、".join(
                    fields[k][0] if isinstance(fields[k], list) else fields[k]
                    for k in group
                ),
                depth,
                {k: fields[k] for k in group},
            )
            for group in (keys[:middle], keys[middle:])
        ]
    elif fields and available >= 1 and not current.get("brief"):
        children = [unit("精简整理：" + current["title"], depth, fields)]
        children[0]["brief"] = True
    elif not fields and remaining(state, max_searches):
        topics = (
            FOCUS[step]
            if depth == 1
            else ["只查一份原始披露中的一项事实：" + current["title"]]
        )
        if depth == 1 and current.get("topic"):
            topics = [
                "查本期与可比期披露：" + current["title"],
                "查反证及替代解释：" + current["title"],
            ]
        children = [
            unit(t, depth, topic=current.get("topic"))
            for t in topics[: remaining(state, max_searches)]
        ]
    else:
        return False
    index = state["units"].index(current) + 1
    state["units"][index:index] = children
    current["status"] = "Partial"
    state["events"].append(
        f"缩小范围，改为 {len(children)} 个子任务"
        + ("，长笔记按轮节选，原文已保留" if fields else "")
    )
    return True


def failure(exc, current, background):
    if isinstance(exc, OutputError):
        return str(exc), "retry"
    if isinstance(exc, ComplexityError):
        current.pop("response_id", None)
        return str(exc), "split"
    if isinstance(exc, ResearchError):
        if exc.terminal:
            current.pop("response_id", None)
        return str(exc), "stop"
    if current.get("response_id"):
        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code not in (
            429,
            500,
            502,
            503,
            504,
        ):
            return f"后台查询返回 HTTP {exc.response.status_code}", "stop"
        return "后台查询中断或超时，已保留原请求", "retry"
    if background and isinstance(exc, (httpx.ReadTimeout, TimeoutError)):
        return "后台提交超时，未取得响应 ID，请核实计费后恢复", "stop"
    if isinstance(exc, httpx.ReadTimeout):
        return READ_TIMEOUT, "split"
    if isinstance(exc, TimeoutError):
        return DEADLINE, "split"
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
        return "网络连接失败或连接超时", "retry"
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code == 504:
            return GATEWAY_TIMEOUT, "stop" if background else "split"
        retryable = code in (429, 503) or (not background and code in (500, 502))
        return f"服务返回 HTTP {code}", "retry" if retryable else "stop"
    if isinstance(exc, httpx.RequestError):
        return "网络中断，原请求状态未知", "stop"
    return "模型输出未通过格式、引用或估值参数检查", "retry"


def retry_delay(exc, attempt):
    delay = 2**attempt
    if isinstance(exc, httpx.HTTPStatusError):
        hint = exc.response.headers.get("Retry-After", "").strip()
        if hint:
            try:
                seconds = (
                    int(hint)
                    if hint.isdecimal()
                    else parsedate_to_datetime(hint).timestamp() - time()
                )
                return max(delay, seconds)
            except (ValueError, OverflowError, OSError, TypeError):
                pass
    return delay


async def analyze(step, job, data, key, save, *, prompts=None):
    # Resolve respond/MAX_REQUESTS via package so monkeypatches on `analysts.respond` work.
    from . import MAX_REQUESTS as pkg_max_requests
    from . import respond as call_respond

    cfg = job["config"]
    state = job["steps"][step]
    effective_prompts = resolve_prompts(
        prompts if prompts is not None else job.get("prompts")
    )
    step_scope = scope_for(step, effective_prompts)
    max_searches = _search_limit(step, cfg, data)
    max_depth = _depth_limit(cfg)

    if "units" not in state:
        assigned = [
            unit(t["question"], topic=t["title"])
            for t in data.get("plan", {}).get("topics", [])
            if t["owner"] == step
        ]
        state.update(
            units=assigned or [unit("核查关键证据：" + state["title"])],
            rounds=[],
            events=[],
            requests=0,
            draft={},
        )
        if step == "review":
            state["units"] = [
                unit("核查核心风险、上行催化与估值方法复核"),
                dict(
                    unit(
                        "检索最新财报后4至6家署名券商及研究机构的评级、目标价、估值方法与核心假设"
                    ),
                    dedicated=True,
                ),
            ]
        elif step == "quality" and method_for(data) == "cycle":
            for question in (
                "用年报和行情复盘前两轮完整周期及本轮，查量价、毛利率峰值持续期、库存天数、扩产、EPS、FCF、股价领先期及高低点PE/PB，检验低PE是否预示回落",
                "查公司最新季报原表，核对年报后各单季收入、EBIT、折旧、资本开支、营运资金增加、期末现金、债务和普通股数及下季指引。核对产品份额、锁价和返还条款、投产与维护预算、折旧寿命、回购限制及正常化再投资依据",
            ):
                state["units"].append(dict(unit(question), dedicated=True))
    else:
        state["events"].append(
            f"从检查点继续：复用 {len(state['rounds'])} 轮联网笔记、{len(state['draft'])} 个字段"
        )
    seconds = cfg["timeout"]
    timeout = httpx.Timeout(seconds, connect=min(15, seconds), read=seconds * 0.9)
    async with httpx.AsyncClient(
        base_url=cfg["base"],
        timeout=timeout,
        headers={"Authorization": f"Bearer {key}"},
    ) as client:
        while True:
            current = next(
                (
                    u
                    for u in state["units"]
                    if u["status"] not in ("Completed", "Partial")
                ),
                None,
            )
            if not current:
                missing = {
                    k: spec for k, spec in step_scope.items() if k not in state["draft"]
                }
                if step == "quality" and "assumptions" not in state["draft"]:
                    missing["forecast"] = step_scope["forecast"]
                if not missing:
                    return state["draft"]
                current = unit("整理研究结论", fields=missing)
                state["units"].append(current)
            search = current["kind"] == "search"
            # Older checkpoints persisted only the timeout message, not the action.
            if (
                current["status"] == "Failed"
                and current.get("error") in (READ_TIMEOUT, DEADLINE, GATEWAY_TIMEOUT)
                and defer_follow_up(state, current)
            ):
                save(job)
                continue
            for n in range(cfg["retries"] + 1):
                if (
                    state["requests"] >= pkg_max_requests - 1
                    and current["status"] in ("Pending", "Retrying")
                    and defer_follow_up(state, current)
                ):
                    state["events"].append("为整理结论保留最后一次生成请求")
                    save(job)
                    break
                context = context_for(step, job, data, current)
                prompt = build_instructions(
                    step,
                    state,
                    current,
                    context.get("valuation_method"),
                    effective_prompts,
                )
                if step == "quality":
                    category = framework(data["profile"], data["financials"])
                    if category != "dcf":
                        prompt += effective_prompts.get(
                            f"method.{category}", METHODS[category]
                        )
                if current.get("feedback"):
                    prompt += f"上次输出未通过校验：{current['feedback']}。只返回本次要求的键。"
                if current.get("response_id"):
                    state["events"].append("查询供应商原请求，未重新提交")
                elif state["requests"] >= pkg_max_requests:
                    current.update(
                        status="Failed", error="已达生成请求预算上限，请新建研究"
                    )
                    raise ResearchError(current["error"])
                else:
                    state["requests"] += 1
                current.update(
                    status="Retrying" if n else "Running",
                    attempts=current["attempts"] + 1,
                )
                current.pop("error", None)
                state["status"] = current["status"]
                save(job)
                start = monotonic()
                try:
                    async with asyncio.timeout(seconds):
                        text, calls, links = await call_respond(
                            client,
                            cfg["model"],
                            prompt,
                            context,
                            search=search,
                            background=cfg.get("background", False),
                            unit=current,
                            checkpoint=lambda: save(job),
                        )
                    current.pop("response_id", None)
                    # Build full refs from saved rounds (wire context strips URLs to save tokens).
                    full_refs = references(job["steps"], [*data, step])
                    if search:
                        record_search(
                            step,
                            state,
                            current,
                            text,
                            calls,
                            links,
                            full_refs,
                            max_searches=max_searches,
                            max_depth=max_depth,
                            max_requests=pkg_max_requests,
                        )
                    else:
                        result = validate(
                            step,
                            text,
                            context["materials"],
                            context["references"],
                            current["fields"],
                            context.get("topic_sources"),
                            completed=state["draft"],
                        )
                        state["draft"].update(result)
                except (
                    ResearchError,
                    TimeoutError,
                    httpx.HTTPError,
                    ValueError,
                ) as exc:
                    error, action = failure(exc, current, cfg.get("background"))
                    if isinstance(exc, OutputError):
                        state["draft"].update(exc.valid)
                        current["fields"] = {
                            k: v
                            for k, v in current["fields"].items()
                            if k not in exc.valid
                        }
                        current["feedback"] = error
                    current.update(status="Failed", error=error)
                    event = f"{current['title']}：{error}"
                    if not state["events"] or state["events"][-1] != event:
                        state["events"].append(event)
                    logger.warning(
                        "%s %s %s depth=%s input_chars=%s elapsed=%.2f %s",
                        job["id"],
                        step,
                        current["kind"],
                        current["depth"],
                        len(json.dumps(context, ensure_ascii=False)),
                        monotonic() - start,
                        type(exc).__name__,
                    )
                    if action == "split" and (
                        defer_follow_up(state, current)
                        or split(
                            step,
                            state,
                            current,
                            max_searches=MAX_SEARCHES,
                            max_requests=pkg_max_requests,
                        )
                    ):
                        save(job)
                        break
                    delay = retry_delay(exc, n)
                    if action == "retry" and n < cfg["retries"] and delay <= seconds:
                        state["status"] = current["status"] = "Retrying"
                        if delay > 2**n:
                            state["events"].append(
                                f"服务要求等待，约 {delay:.0f} 秒后重试"
                            )
                        save(job)
                        await asyncio.sleep(delay)
                        continue
                    transient = (
                        action == "retry" and isinstance(exc, httpx.HTTPError)
                    ) or (
                        not cfg.get("background")
                        and isinstance(
                            exc, (httpx.ReadError, httpx.RemoteProtocolError)
                        )
                    )
                    if search and transient and defer_follow_up(state, current):
                        save(job)
                        break
                    raise ResearchError(error) from exc
                current.pop("feedback", None)
                current.update(status="Completed")
                save(job)
                break


def instructions(step, state, current, method, prompts=None):
    return build_instructions(step, state, current, method, prompts or DEFAULT_PROMPTS)
