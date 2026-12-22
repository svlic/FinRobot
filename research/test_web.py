import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from research.web import ComplexityError, ResearchError, respond


def run(handler, **kwargs):
    async def request():
        async with httpx.AsyncClient(
            base_url="https://model.example/v1/", transport=httpx.MockTransport(handler)
        ) as client:
            return await respond(client, "model", "task", {}, **kwargs)

    return asyncio.run(request())


def test_sync_does_not_store():
    def handler(request):
        payload = json.loads(request.content)
        assert request.method == "POST"
        assert payload["store"] is False and "background" not in payload
        return httpx.Response(200, json={"id": "resp_sync", "output": []})

    unit = {}
    assert run(handler, unit=unit, checkpoint=pytest.fail) == ("", [], {})
    assert not unit


def test_background_checkpoint_then_resume_without_reposting(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    unit, saved, methods = {}, [], []

    def handler(request):
        methods.append(request.method)
        if len(methods) == 1:
            payload = json.loads(request.content)
            assert payload["background"] is True and payload["store"] is True
            assert payload["tools"][0]["type"] == "web_search"
            return httpx.Response(200, json={"id": "resp_1", "status": "queued"})
        assert saved == [{"response_id": "resp_1"}]
        assert request.url.path == "/v1/responses/resp_1"
        if len(methods) == 2:
            raise httpx.ReadTimeout("poll timed out")
        if len(methods) == 3:
            return httpx.Response(200, json={"status": "in_progress"})
        citation = {"type": "url_citation", "url": "https://example.org"}
        part = {"type": "output_text", "text": "结果", "annotations": [citation]}
        output = [
            {"type": "web_search_call", "status": "completed"},
            {"type": "message", "content": [part]},
        ]
        return httpx.Response(200, json={"status": "completed", "output": output})

    with pytest.raises(httpx.ReadTimeout):
        run(
            handler,
            background=True,
            search=True,
            unit=unit,
            checkpoint=lambda: saved.append(unit.copy()),
        )
    assert unit == {"response_id": "resp_1"}
    assert run(handler, unit=saved[0]) == (
        "结果",
        [{"status": "completed"}],
        {"https://example.org": "example.org"},
    )
    assert methods == ["POST", "GET", "GET", "GET"]
    assert saved == [unit]


@pytest.mark.parametrize(
    "output",
    [
        None,
        [{"type": "message", "content": [{"type": "output_text", "text": "\ud800"}]}],
        [{"type": "web_search_call", "action": {"query": float("nan")}}],
    ],
)
def test_malformed_finished_background_output_is_terminal(output):
    def handler(request):
        assert request.method == "GET"
        body = {"status": "completed", "output": output}
        return httpx.Response(200, content=json.dumps(body))

    with pytest.raises(ResearchError, match="格式异常") as error:
        run(handler, unit={"response_id": "resp_1"})
    assert error.value.terminal


def test_uncertain_response_does_not_discard_saved_request():
    with pytest.raises(ResearchError) as error:
        run(
            lambda request: httpx.Response(200, json={}), unit={"response_id": "resp_1"}
        )
    assert not error.value.terminal


@pytest.mark.parametrize(
    "code,status",
    [
        (404, ""),
        (410, ""),
        (200, "expired"),
        (200, "failed"),
        (200, "cancelled"),
        (200, "incomplete"),
    ],
)
def test_terminal_error_never_reposts_or_leaks_details(code, status):
    unit = {"response_id": "resp_1"}

    def handler(request):
        assert request.method == "GET"
        return httpx.Response(
            code, json={"status": status, "error": {"message": "secret"}}
        )

    with pytest.raises(ResearchError) as error:
        run(handler, background=True, unit=unit)
    assert type(error.value) is ResearchError
    assert "secret" not in str(error.value)
    assert unit == {"response_id": "resp_1"}


@pytest.mark.parametrize("value", ["", "../admin", "a?query", "a%2Fb", "a#b", 12])
def test_invalid_saved_id_never_sends_request(value):
    with pytest.raises(ResearchError, match="ID"):
        run(pytest.fail, unit={"response_id": value})


@pytest.mark.parametrize("value", [None, "../admin"])
def test_invalid_new_id_never_polled(value):
    def handler(request):
        assert request.method == "POST"
        return httpx.Response(200, json={"status": "queued", "id": value})

    with pytest.raises(ResearchError, match="ID"):
        run(handler, background=True, unit={}, checkpoint=pytest.fail)


def test_background_limit_checkpointed_even_when_immediately_incomplete():
    unit, saved = {}, []
    body = {
        "id": "resp_1",
        "status": "incomplete",
        "incomplete_details": {"reason": "max_output_tokens"},
    }
    with pytest.raises(ComplexityError):
        run(
            lambda request: httpx.Response(200, json=body),
            background=True,
            unit=unit,
            checkpoint=lambda: saved.append(unit.copy()),
        )
    assert saved == [{"response_id": "resp_1"}]


@pytest.mark.parametrize("code", [400, 413])
def test_context_limit_http_error(code):
    body = {"error": {"code": "context_length_exceeded", "message": "secret"}}
    with pytest.raises(ComplexityError) as error:
        run(lambda request: httpx.Response(code, json=body if code == 400 else {}))
    assert "secret" not in str(error.value)


def test_final_answer_keeps_valid_sources_despite_bad_annotations():
    annotations = [None, {"type": "url_citation"}]
    annotations.extend(
        {"type": "url_citation", "url": url}
        for url in (
            "https://example.org/ir",
            "http://[invalid",
            "https://x:bad",
            "https://:pw@x",
            "javascript:alert(1)",
        )
    )
    output = [
        {"type": "web_search_call", "status": "completed"},
        {
            "type": "message",
            "phase": "commentary",
            "content": [{"type": "output_text", "text": "正在核实"}],
        },
        {
            "type": "message",
            "phase": "final_answer",
            "content": [
                {"type": "output_text", "text": "已核实", "annotations": annotations}
            ],
        },
    ]
    assert run(
        lambda request: httpx.Response(200, json={"output": output}), search=True
    ) == (
        "已核实",
        [{"status": "completed"}],
        {"https://example.org/ir": "example.org"},
    )
