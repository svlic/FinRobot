import asyncio
import json
from threading import Event

import httpx
import pytest
from fastapi.testclient import TestClient

from research import analysts, data
from research.app import app


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("RESEARCH_HOME", str(tmp_path))
    monkeypatch.delenv("LLM_KEY", raising=False)


def create(client):
    response = client.post(
        "/api/jobs",
        json={
            "symbol": "NVDA",
            "question": "现金流？",
        },
    )
    assert response.status_code == 200
    return "/api/jobs/" + response.json()["id"]


def finish(client, path):
    events = client.get(path + "/events")
    assert events.headers["content-type"].startswith("text/event-stream")
    return json.loads(events.text.strip().split("data: ")[-1])


def test_versions_persist_and_delete_independently():
    with TestClient(app, base_url="http://research.lan:8787") as c:
        assert c.get("/", follow_redirects=False).status_code == 200
        a = create(c)
        b = create(c)
        assert a != b
        for path in (a, b):
            job = finish(c, path)
            assert job["status"] == "Completed"
            report = job["steps"]["report"]["result"]
            assert report["mock"] and len(report["sections"]) == 14
            assert "28.97" in report["sections"][0]["text"]
    with TestClient(app) as c:
        assert len(c.get("/api/jobs").json()) == 2
        assert c.delete(a).is_success and c.get(a).status_code == 404
        assert "28.97" in c.get(b + "/export/md").text


def test_cancel_and_reuse(monkeypatch):
    started = Event()
    original = data.fetch

    async def blocked(kind, symbol, mock):
        if kind == "financials":
            started.set()
            await asyncio.Event().wait()
        return await original(kind, symbol, mock)

    monkeypatch.setattr(data, "fetch", blocked)
    with TestClient(app) as c:
        path = create(c)
        assert started.wait(3)
        assert c.delete(path).status_code == 409
        assert c.post(path + "/cancel").is_success
        cancelled = finish(c, path)
        assert cancelled["status"] == "Cancelled"
        monkeypatch.setattr(data, "fetch", original)
        assert c.post(path + "/retry").is_success
        job = finish(c, path)
        assert job["status"] == "Completed"
        assert cancelled["steps"]["plan"] == job["steps"]["plan"]


def test_optional_failure_and_retry(monkeypatch):
    original = data.fetch

    async def offline(kind, symbol, mock):
        if kind == "news":
            raise TimeoutError
        return await original(kind, symbol, mock)

    monkeypatch.setattr(data, "fetch", offline)
    with TestClient(app) as c:
        c.put("/api/settings", json={"retries": 0})
        path = create(c)
        partial = finish(c, path)
        assert (
            partial["status"] == "Partial"
            and "请求超时" in c.get(path + "/export/md").text
        )
        monkeypatch.setattr(data, "fetch", original)
        assert c.post(path + "/retry?step=news").is_success
        assert finish(c, path)["status"] == "Completed"
        assert "请求超时" not in c.get(path + "/export/md").text


@pytest.mark.parametrize("outcome", ["cited", "uncited", "unsupported"])
def test_model_controls_web_search(monkeypatch, outcome):
    searches = []
    contexts = []

    async def model(self, url, **kwargs):
        assert kwargs["json"]["model"] == "shared-model"
        assert kwargs["headers"] == {"Authorization": "Bearer test"}
        if url.endswith("/responses"):
            searches.append((url, kwargs["json"]["tools"]))
            part = {"type": "output_text", "text": "核查结果"}
            if outcome == "cited":
                part["annotations"] = [
                    {
                        "type": "url_citation",
                        "url": "https://example.org/ir",
                        "title": "公告",
                    }
                ]
            return httpx.Response(
                404 if outcome == "unsupported" else 200,
                request=httpx.Request("POST", url),
                json={"output": [{"type": "message", "content": [part]}]},
            )
        assert url == "https://model.example/v1/chat/completions"
        instruction, context = kwargs["json"]["messages"]
        contexts.append(json.loads(context["content"])["materials"])
        step = next(
            k
            for k, fields in analysts.SCOPES.items()
            if json.dumps(fields, ensure_ascii=False) in instruction["content"]
        )
        values = dict.fromkeys(analysts.SCOPES[step], "依据 [profile]")
        if step == "quality":
            values["assumptions"] = {
                "growth": 0.1,
                "wacc": 0.1,
                "terminal_growth": 0.02,
                "tax_rate": 0.2,
            }
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={
                "choices": [{"message": {"content": json.dumps(values)}}],
                "usage": {"total_tokens": 20, "cost": 1},
            },
        )

    async def fixture_data(kind, symbol, mock):
        assert not mock and kind != "news"
        return data._mock(kind, symbol)

    monkeypatch.setattr(data, "fetch", fixture_data)
    monkeypatch.setattr(httpx.AsyncClient, "post", model)
    with TestClient(app) as c:
        old = {
            "provider": "Gemini",
            "lead": "old-lead",
            "fundamental": "old-fundamental",
            "finance": "old-finance",
            "source": "Mock",
            "search": "关闭",
            "depth": "标准",
            "language": "English",
            "budget": 0.01,
            "rate": 1,
        }
        c.portal.call(
            app.state.db.execute,
            "INSERT INTO settings VALUES (1,?,?)",
            (
                json.dumps(
                    {
                        **old,
                        "base": "https://model.example/v1/",
                        "model": "shared-model",
                    }
                ),
                "test",
            ),
        )
        cfg = c.get("/api/settings").json()
        assert cfg["configured"] and not old.keys() & cfg.keys()
        path = create(c)
        job = finish(c, path)
        cited = outcome == "cited"
        assert job["status"] == ("Completed" if cited else "Partial")
        assert not {"tokens", "cost", "unknown"} & job.keys()
        assert searches == [
            ("https://model.example/v1/responses", [{"type": "web_search"}])
        ]
        assert len(contexts) == 5
        for context in contexts[1:]:
            assert ("https://example.org/ir" in context["news"]) == cited
            assert ("摘要" in context["news"]) == cited
        report = c.get(path + "/export/md").text
        assert ("https://example.org/ir" in report) == cited
        assert ("核查结果" in report) == cited
        if not cited:
            assert "未接受" in report or "未返回" in report


def test_credentials_and_invalid_citations(monkeypatch):
    calls = []

    async def fixture_data(kind, symbol, mock):
        return data._mock(kind, symbol)

    async def model(self, url, *, json, headers):
        calls.append((url, headers["Authorization"], json["model"]))
        content = '{"plan":"错误引用 [invented]"}'
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={
                "choices": [{"message": {"content": content}}],
            },
        )

    monkeypatch.setattr(data, "fetch", fixture_data)
    monkeypatch.setattr(httpx.AsyncClient, "post", model)
    with TestClient(app) as c:
        cfg = {
            "base": "http://model:8080/v1",
            "key": "private-test",
            "model": "test-model",
            "retries": 0,
        }
        assert c.put("/api/settings", json={"key": "private-test"}).status_code == 422
        assert (
            c.put("/api/settings", json={**cfg, "provider": "other"}).status_code == 422
        )
        saved = c.put("/api/settings", json=cfg)
        assert saved.json()["configured"] and "private-test" not in saved.text
        path = create(c)
        job = finish(c, path)
        assert job["status"] == "Failed" and "格式" in job["steps"]["plan"]["error"]
        assert calls == [
            (
                "http://model:8080/v1/chat/completions",
                "Bearer private-test",
                "test-model",
            )
        ]
        assert "private-test" not in c.get(path).text
        assert not c.put(
            "/api/settings", json={"base": "https://other.example/v1"}
        ).json()["configured"]
