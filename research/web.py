"""Responses API: keep hosted tool activity separate from model-written text."""

import json
from urllib.parse import urlsplit


class ResearchError(Exception):
    """A safe, actionable error that retrying the same request won't fix."""


async def respond(client, model, instructions, context, *, search=False):
    payload = {
        "model": model,
        "instructions": instructions,
        "input": json.dumps(context, ensure_ascii=False),
        "store": False,
    }
    if search:
        payload.update(
            tools=[{"type": "web_search", "external_web_access": True}],
            tool_choice="required",
        )
    response = await client.post("responses", json=payload)
    if response.status_code in (400, 403, 404, 405, 422, 501):
        feature = (
            "/responses + web_search 原生联网" if search else "/responses 整理研究结果"
        )
        raise ResearchError(
            f"接口拒绝 {feature} 请求（HTTP {response.status_code}），请检查模型、地址及权限"
        )
    response.raise_for_status()
    try:
        body = response.json()
        if body.get("status", "completed") != "completed" or body.get("error"):
            raise ResearchError(
                "模型未完成 /responses 请求，请检查模型联网权限和输出限制"
            )
        output = body["output"]
        parts = [
            p
            for item in output
            if item["type"] == "message"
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
            for a in part.get("annotations", []):
                if a["type"] != "url_citation":
                    continue
                url = a["url"]
                parsed = urlsplit(url)
                if (
                    parsed.scheme in ("https", "http")
                    and parsed.hostname
                    and not parsed.username
                    and not any(c.isspace() for c in url)
                ):
                    links[url] = a.get("title") or parsed.hostname
        return text, calls, links
    except (ValueError, KeyError, AttributeError, TypeError):
        raise ResearchError(
            "接口未返回有效的 /responses 数据，无法核验原生联网能力"
        ) from None


def references(steps, names):
    return {
        ref: link
        for name in names
        for turn in steps[name].get("rounds", [])
        for ref, link in turn["citations"].items()
    }
