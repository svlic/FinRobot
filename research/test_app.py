import asyncio
import json
from threading import Event

import httpx
import pytest
from fastapi.testclient import TestClient

from research import analysts, data, workflow
from research.app import app


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("RESEARCH_HOME", str(tmp_path))
    for name in ("LLM_BASE", "LLM_MODEL", "LLM_KEY"):
        monkeypatch.delenv(name, raising=False)

    async def fetch(kind, symbol):
        row = {
            "year": "2025-12-31",
            "revenue": 80000,
            "net_income": 28800,
            "ebit": 36000,
            "da": 1200,
            "capex": 2200,
            "ocf": 29700,
            "delta_nwc": 300,
            "cash": 10000,
            "debt": 6000,
            "shares": 20000,
        }
        values = {
            "profile": {"industry": "半导体", "market": "NASDAQ"},
            "financials": {"rows": [dict(row, year="2024-12-31", revenue=60000), row]},
            "prices": {"price": 52, "history": [[row["year"], 52]]},
            "peers": {"AMD": "21"},
            "consensus": {"平均目标价": 56},
        }
        return dict(source=symbol, date=row["year"], currency="USD", **values[kind])

    monkeypatch.setattr(data, "fetch", fetch)


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("LLM_BASE", "https://model.example/v1")
    monkeypatch.setenv("LLM_MODEL", "test")
    monkeypatch.setenv("LLM_KEY", "test")

    async def analyze(step, job, data, key, save):
        result = dict.fromkeys(analysts.SCOPES[step], "测试")
        if step == "quality":
            result["assumptions"] = {
                "growth": 0.12,
                "wacc": 0.1,
                "terminal_growth": 0.025,
                "tax_rate": 0.2,
            }
        return result

    monkeypatch.setattr(workflow, "analyze", analyze)


def test_unconfigured_search_but_no_research():
    with TestClient(app) as c:
        assert c.get("/api/search?q=AAPL").json()[0]["symbol"] == "AAPL"
        response = c.post("/api/jobs", json={"symbol": "NVDA"})
        assert response.status_code == 400 and "API Key" in response.text
        assert c.get("/api/jobs").json() == []


def test_legacy_requests_cannot_start_paid_research(configured):
    with TestClient(app) as c:
        response = c.post("/api/jobs", json={"symbol": "NVDA", "source": "Mock"})
        assert response.status_code == 422
        job = {"id": "old", "mock": True, "status": "Failed"}
        c.portal.call(
            app.state.db.execute,
            "INSERT INTO jobs VALUES (?,?)",
            ("old", json.dumps(job)),
        )
        assert c.post("/api/jobs/old/retry").status_code == 409
        assert c.get("/api/jobs/old").json() == job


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


def test_versions_persist_and_delete_independently(configured):
    with TestClient(app, base_url="http://research.lan:8787") as c:
        assert c.get("/", follow_redirects=False).status_code == 200
        a = create(c)
        b = create(c)
        assert a != b
        for path in (a, b):
            job = finish(c, path)
            assert job["status"] == "Completed"
            report = job["steps"]["report"]["result"]
            assert not report["mock"] and len(report["sections"]) == 14
            assert "28.97" in report["sections"][0]["text"]
    with TestClient(app) as c:
        assert len(c.get("/api/jobs").json()) == 2
        assert c.delete(a).is_success and c.get(a).status_code == 404
        assert "28.97" in c.get(b + "/export/md").text


def test_cancel_and_reuse(monkeypatch, configured):
    started = Event()
    original = data.fetch

    async def blocked(kind, symbol):
        if kind == "financials":
            started.set()
            await asyncio.Event().wait()
        return await original(kind, symbol)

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


def test_optional_failure_and_retry(monkeypatch, configured):
    original = data.fetch

    async def offline(kind, symbol):
        if kind == "consensus":
            raise TimeoutError
        return await original(kind, symbol)

    monkeypatch.setattr(data, "fetch", offline)
    with TestClient(app) as c:
        c.put(
            "/api/settings",
            json={"base": "https://model.example/v1", "model": "test", "retries": 0},
        )
        path = create(c)
        partial = finish(c, path)
        assert (
            partial["status"] == "Partial"
            and "请求超时" in c.get(path + "/export/md").text
        )
        monkeypatch.setattr(data, "fetch", original)
        assert c.post(path + "/retry?step=consensus").is_success
        assert finish(c, path)["status"] == "Completed"
        assert "请求超时" not in c.get(path + "/export/md").text


@pytest.mark.parametrize(
    "outcome",
    [
        "cited",
        "uncited",
        "unsupported",
        "ignored",
        "failed",
        "unsafe",
        "incomplete",
        "loop",
    ],
)
def test_model_controls_web_search(monkeypatch, outcome):
    searches = []
    contexts = {}

    async def model(self, request, **kwargs):
        payload = json.loads(request.content)
        assert str(request.url) == "https://model.example/v1/responses"
        assert payload["model"] == "shared-model" and not payload["store"]
        assert request.headers["Authorization"] == "Bearer test"
        context = json.loads(payload["input"])
        step = next(
            k
            for k, fields in analysts.SCOPES.items()
            if json.dumps(fields, ensure_ascii=False) in payload["instructions"]
        )
        if "tools" in payload:
            assert payload["tools"] == [
                {"type": "web_search", "external_web_access": True}
            ]
            assert payload["tool_choice"] == "required"
            searches.append(step)
            contexts.setdefault(step, []).append(context)
            follow = "follow_up" in context
            text = "核查结果"
            if outcome == "loop" or (step == "business" and not follow):
                text += "\nFOLLOW_UP: 有退货吗？"
            url = f"https://example.org/{step}/" + ("returns" if follow else "ir")
            part = {"type": "output_text", "text": text}
            if outcome != "uncited":
                part["annotations"] = [
                    {
                        "type": "url_citation",
                        "url": "javascript:alert(1)" if outcome == "unsafe" else url,
                        "title": "公告",
                    }
                ]
            output = [{"type": "message", "content": [part]}]
            if outcome != "ignored":
                output.insert(
                    0,
                    {
                        "type": "web_search_call",
                        "status": "failed" if outcome == "failed" else "completed",
                        "action": {
                            "type": "search",
                            "queries": ["客户退货" if follow else "财报"],
                        },
                    },
                )
            return httpx.Response(
                404 if outcome == "unsupported" else 200,
                request=request,
                json={
                    "status": "incomplete" if outcome == "incomplete" else "completed",
                    "output": output,
                },
            )
        values = dict.fromkeys(analysts.SCOPES[step], f"2026 年依据 [{step}:1]")
        if step == "business":
            values["events"] = "退货风险 [business:2]"
        if step == "quality":
            values["assumptions"] = {
                "growth": 0.1,
                "wacc": 0.1,
                "terminal_growth": 0.02,
                "tax_rate": 0.2,
            }
        return httpx.Response(
            200,
            request=request,
            json={
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {"type": "output_text", "text": json.dumps(values)}
                        ],
                    }
                ]
            },
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", model)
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
        assert job["status"] == ("Completed" if cited else "Failed")
        assert not {"tokens", "cost", "unknown"} & job.keys()
        if not cited:
            assert searches == ["plan"] * (2 if outcome == "loop" else 1)
            assert "联网" in job["steps"]["plan"]["error"]
            assert c.get(path + "/export/md").status_code == 409
            return
        assert sorted(searches) == sorted([*analysts.SCOPES, "business"])
        second = contexts["business"][1]
        assert second["notes"] == "核查结果" and second["follow_up"] == "有退货吗？"
        assert set(second["references"]) == {"plan:1", "business:1"}
        assert "business" not in contexts["industry"][0]["materials"]
        review = contexts["review"][0]
        assert (
            "business:2" in review["references"]
            and "tables" not in review["materials"]["valuation"]
        )
        assert "history" not in review["materials"]["prices"]
        turns = job["steps"]["business"]["rounds"]
        assert turns[1]["calls"][0]["queries"] == ["客户退货"]
        report = c.get(path + "/export/md").text
        assert (
            "https://example.org/business/returns" in report and "2026 年依据" in report
        )
        assert "核查结果" not in report


def test_credentials_and_invalid_citations(monkeypatch):
    calls = []

    async def model(self, request, **kwargs):
        payload = json.loads(request.content)
        calls.append(
            (str(request.url), request.headers["Authorization"], payload["model"])
        )
        part = {
            "type": "output_text",
            "text": '{"plan":"错误引用 [plan:1] [invented]"}',
        }
        output = [{"type": "message", "content": [part]}]
        if "tools" in payload:
            output.insert(0, {"type": "web_search_call", "status": "completed"})
            part["annotations"] = [
                {"type": "url_citation", "url": "https://example.org"}
            ]
        return httpx.Response(200, request=request, json={"output": output})

    monkeypatch.setattr(httpx.AsyncClient, "send", model)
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
        assert (
            calls
            == [
                (
                    "http://model:8080/v1/responses",
                    "Bearer private-test",
                    "test-model",
                )
            ]
            * 2
        )
        assert "private-test" not in c.get(path).text
        assert not c.put(
            "/api/settings", json={"base": "https://other.example/v1"}
        ).json()["configured"]
