import asyncio
import json
from threading import Event

import httpx
import pytest
from fastapi.testclient import TestClient

from research import data
from research.app import app


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("RESEARCH_HOME", str(tmp_path))
    monkeypatch.delenv("LLM_KEY", raising=False)


def create(client, source="Mock"):
    response = client.post(
        "/api/jobs",
        json={
            "symbol": "NVDA",
            "depth": "深入",
            "source": source,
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
            assert job["status"] == "Completed" and job["tokens"] == 0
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


def test_budget_credentials_and_invalid_citations(monkeypatch):
    calls = []

    async def fixture_data(kind, symbol, mock):
        return data._mock(kind, symbol)

    async def model(self, url, *, json, headers):
        calls.append((url, headers["Authorization"], json["model"]))
        content = (
            '{"plan":"研究现金流 [profile]"}'
            if len(calls) == 1
            else '{"plan":"错误引用 [invented]"}'
        )
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={
                "choices": [{"message": {"content": content}}],
                "usage": {"total_tokens": 20, "cost": 0.1},
            },
        )

    monkeypatch.setattr(data, "fetch", fixture_data)
    monkeypatch.setattr(httpx.AsyncClient, "post", model)
    with TestClient(app) as c:
        cfg = {
            "base": "http://model:8080/v1",
            "source": "Yahoo",
            "key": "private-test",
            "lead": "test-lead",
            "budget": 0.1,
            "retries": 0,
        }
        assert "private-test" not in c.put("/api/settings", json=cfg).text
        path = create(c, "Yahoo")
        job = finish(c, path)
        assert job["status"] == "Failed" and job["tokens"] == 20 and job["cost"] == 0.1
        assert "预算" in job["steps"]["quality"]["error"]
        assert calls == [
            (
                "http://model:8080/v1/chat/completions",
                "Bearer private-test",
                "test-lead",
            )
        ]
        assert "private-test" not in c.get(path).text
        assert "格式" in finish(c, create(c, "Yahoo"))["steps"]["plan"]["error"]
        assert not c.put(
            "/api/settings", json={"base": "https://other.example/v1"}
        ).json()["configured"]
