"""Responses API: keep hosted tool activity separate from model-written text."""

import asyncio
import json
import re
from urllib.parse import urlsplit


class ResearchError(Exception):
    """A safe, actionable error that retrying the same request won't fix."""

    def __init__(self, message, *, terminal=False):
        super().__init__(message)
        self.terminal = terminal


class ComplexityError(ResearchError):
    """The model explicitly reported an input or output size limit."""


def _response_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", value):
        raise ResearchError("后台响应 ID 缺失或无效，无法安全恢复，请核实请求状态")
    return value


def _check_limits(body):
    for field, key in (("error", "code"), ("incomplete_details", "reason")):
        detail = body.get(field)
        if isinstance(detail, dict) and detail.get(key) in (
            "max_output_tokens",
            "context_length_exceeded",
        ):
            raise ComplexityError("请求超出模型上下文或输出限制，请缩减研究内容")


def _read_response(response, search, retrieving):
    if retrieving and response.status_code in (404, 410):
        raise ResearchError(
            "后台响应不存在或已过期，无法恢复，未重新提交请求", terminal=True
        )
    if not retrieving and response.status_code == 413:
        raise ComplexityError("请求内容过大（HTTP 413），请缩减研究内容")
    if response.status_code in (400, 403, 404, 405, 422, 501):
        try:
            _check_limits(response.json())
        except (ValueError, AttributeError, RecursionError):
            pass
        feature = (
            "/responses + web_search 原生联网" if search else "/responses 整理研究结果"
        )
        raise ResearchError(
            f"接口拒绝 {feature} 请求（HTTP {response.status_code}），请检查模型、地址及权限"
        )
    response.raise_for_status()
    try:
        body = response.json()
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, dict):
        raise ResearchError("接口未返回有效的 /responses 数据，无法核验原生联网能力")
    return body


async def _retrieve(client, response_id, search):
    response = await client.get(f"responses/{response_id}")
    body = _read_response(response, search, retrieving=True)
    if body.get("id", response_id) != response_id:
        raise ResearchError("后台响应 ID 不匹配，无法安全恢复")
    return body


async def respond(
    client,
    model,
    instructions,
    context,
    *,
    search=False,
    background=False,
    unit=None,
    checkpoint=None,
):
    response_id = unit.get("response_id") if unit is not None else None
    if response_id is not None:
        body = await _retrieve(client, _response_id(response_id), search)
    else:
        payload = {
            "model": model,
            "instructions": instructions,
            "input": json.dumps(context, ensure_ascii=False, separators=(",", ":")),
            "store": False,
        }
        if search:
            payload.update(
                tools=[{"type": "web_search", "external_web_access": True}],
                tool_choice="required",
            )
        if background:
            if unit is None or checkpoint is None:
                raise ResearchError("后台请求需要保存恢复状态，未提交请求")
            payload.update(background=True, store=True)
        response = await client.post("responses", json=payload)
        body = _read_response(response, search, retrieving=False)
        if background:
            if not body.get("id"):
                _check_limits(body)
            response_id = unit["response_id"] = _response_id(body.get("id"))
            checkpoint()

    while (
        response_id
        and body.get("status") in ("queued", "in_progress")
        and not body.get("error")
    ):
        await asyncio.sleep(2)
        body = await _retrieve(client, response_id, search)

    _check_limits(body)
    if response_id and "status" not in body and "output" not in body:
        raise ResearchError("后台请求状态不明，已保留原请求")
    status = body.get("status", "completed")
    if status == "expired":
        raise ResearchError("后台响应已过期，无法恢复，未重新提交请求", terminal=True)
    if status != "completed" or body.get("error"):
        if response_id:
            raise ResearchError(
                "后台请求失败、已取消或未完成，请核实请求状态",
                terminal=status in ("failed", "cancelled", "incomplete"),
            )
        raise ResearchError("模型未完成 /responses 请求，请检查模型联网权限和输出限制")

    return _output(body)


def _output(body):
    try:
        output = body["output"]
        messages = [item for item in output if item["type"] == "message"]
        final = [item for item in messages if item.get("phase") == "final_answer"]
        parts = [
            p
            for item in final or messages
            for p in item["content"]
            if p["type"] == "output_text"
        ]
        text = "\n".join(p["text"] for p in parts).strip()
        calls = []
        for item in output:
            if item["type"] == "web_search_call":
                action = item.get("action") or {}
                calls.append(
                    {
                        "status": item.get("status"),
                        **{
                            k: action[k]
                            for k in ("type", "queries", "query", "url", "pattern")
                            if k in action
                        },
                    }
                )
        links = {}
        for part in parts:
            for a in part.get("annotations") or []:
                if not isinstance(a, dict) or a.get("type") != "url_citation":
                    continue
                url = a.get("url")
                if not isinstance(url, str) or re.search(r"[\s\x00-\x1f\x7f\\]", url):
                    continue
                try:
                    parsed = urlsplit(url)
                    port = parsed.port
                except ValueError:
                    continue
                if (
                    parsed.scheme in ("https", "http")
                    and parsed.hostname
                    and parsed.username is None
                    and port != 0
                ):
                    title = a.get("title")
                    links[url] = (
                        title
                        if isinstance(title, str) and title.strip()
                        else parsed.hostname
                    )
        # Reject data that cannot be persisted before mutating the checkpoint.
        json.dumps((text, calls, links), ensure_ascii=False, allow_nan=False).encode()
        return text, calls, links
    except (ValueError, KeyError, AttributeError, TypeError, RecursionError):
        raise ResearchError(
            "模型已结束生成，但结果格式异常，请确认后恢复研究", terminal=True
        ) from None


def references(steps, names):
    return {
        ref: link
        for name in names
        for turn in steps[name].get("rounds", [])
        for ref, link in turn["citations"].items()
    }
