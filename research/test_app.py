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


def configure(client, **options):
    cfg = {
        "base": "https://model.example/v1",
        "model": "test",
        "key": "test",
        "retries": 0,
    }
    assert client.put("/api/settings", json={**cfg, **options}).is_success


def test_plan_timeout_review_disconnect_and_resume(monkeypatch):
    searches, formats = [], []

    async def model(client, model, instructions, context, *, search, unit, **kwargs):
        step = (
            next(
                k
                for k, fields in analysts.SCOPES.items()
                if json.dumps(fields, ensure_ascii=False) in instructions
            )
            if search
            else None
        )
        if search:
            searches.append((step, context.get("follow_up")))
            if len(searches) == 1:
                raise httpx.ReadTimeout("idle")
            text = "已核实主营收入"
            if step == "plan" and len(searches) == 2:
                text += "\nFOLLOW_UP: 新产品的收入占比？"
            if step == "review":
                assert len(context["materials"]["financials"]["rows"]) == 1
            return (
                text,
                [{"status": "completed"}],
                {f"https://example.org/{len(searches)}": "披露"},
            )
        fields = unit["fields"]
        step = next(
            k for k, scope in analysts.SCOPES.items() if fields.keys() <= scope.keys()
        )
        formats.append((step, list(fields)))
        if step == "review":
            if len(fields) == 4:
                raise TimeoutError
            if "judgement" in fields:
                if formats.count((step, list(fields))) == 1:
                    raise httpx.ReadError("disconnected")
                assert context["completed_fields"] == {
                    "risk": "risk [review:1]",
                    "gap": "gap [review:1]",
                }
                assert context["notes"] == "已核实主营收入"
                assert (
                    context["references"]["review:1"]["url"] == "https://example.org/8"
                )
        values = {k: f"{k} [{step}:1]" for k in fields}
        if step == "quality":
            values["assumptions"] = {
                "growth": 0.12,
                "wacc": 0.1,
                "terminal_growth": 0.025,
                "tax_rate": 0.2,
            }
        return json.dumps(values), [], {}

    monkeypatch.setattr(analysts, "respond", model)
    with TestClient(app) as c:
        configure(c)
        path = create(c)
        job = finish(c, path)
        plan = job["steps"]["plan"]
        assert plan["units"][0]["status"] == "Partial"
        assert "空闲" in plan["units"][0]["error"]
        assert len(plan["rounds"]) == 3 and searches[3][1] == "新产品的收入占比？"
        review = job["steps"]["review"]
        assert "网络中断" in review["error"] and set(review["draft"]) == {"risk", "gap"}
    with TestClient(app) as c:
        assert c.post(path + "/retry?step=review").is_success
        job = finish(c, path)
        assert job["status"] == "Completed"
        assert job["steps"]["plan"] == plan
        assert len(searches) == 8 and formats.count(("review", ["risk", "gap"])) == 1
        assert r"judgement \[review:1\]" in c.get(path + "/export/md").text


def test_restart_recovers_pending_background_request(monkeypatch):
    polling = Event()
    requests = []

    async def model(self, request, **kwargs):
        requests.append(request.method)
        if len(requests) == 1:
            body = {"id": "resp_plan", "status": "queued"}
        elif len(requests) == 2:
            polling.set()
            await asyncio.Event().wait()
        elif len(requests) == 3:
            assert request.url.path == "/v1/responses/resp_plan"
            part = {
                "type": "output_text",
                "text": "首次披露",
                "annotations": [
                    {"type": "url_citation", "url": "https://example.org/ir"}
                ],
            }
            body = {
                "id": "resp_plan",
                "output": [
                    {"type": "web_search_call", "status": "completed"},
                    {"type": "message", "content": [part]},
                ],
            }
        else:
            assert (
                json.loads(json.loads(request.content)["input"])["notes"] == "首次披露"
            )
            return httpx.Response(401, request=request)
        return httpx.Response(200, request=request, json=body)

    monkeypatch.setattr(httpx.AsyncClient, "send", model)
    with TestClient(app) as c:
        configure(c, background=True)
        path = create(c)
        assert polling.wait(5)
        assert (
            c.get(path).json()["steps"]["plan"]["units"][0]["response_id"]
            == "resp_plan"
        )
    with TestClient(app) as c:
        assert finish(c, path)["status"] == "Failed"
        configure(c, base="https://other.example/v1")
        assert c.post(path + "/retry").status_code == 409
        configure(c)
        assert c.post(path + "/retry").is_success
        plan = finish(c, path)["steps"]["plan"]
        assert requests == ["POST", "GET", "GET", "POST"]
        assert plan["requests"] == 2 and plan["units"][0]["notes"] == "首次披露"
        assert "401" in plan["error"]


def test_deadline_and_request_budget_survive_resume(monkeypatch):
    calls = []

    async def blocked(*args, **kwargs):
        calls.append(args[3].get("follow_up"))
        if len(calls) == 1:
            await asyncio.Event().wait()
        raise TimeoutError

    monkeypatch.setattr(analysts, "respond", blocked)
    monkeypatch.setattr(analysts, "MAX_REQUESTS", 3)
    with TestClient(app) as c:
        configure(c, timeout=5)
        path = create(c)
        plan = finish(c, path)["steps"]["plan"]
        assert "时限" in plan["error"] and len(set(calls)) == 3
        assert c.post(path + "/retry").is_success
        plan = finish(c, path)["steps"]["plan"]
        assert "预算" in plan["error"] and len(calls) == 3


def test_branching_followups_keep_evidence_and_stop_at_depth_limit(monkeypatch):
    topics = []
    snapshots = []

    async def model(client, model, instructions, context, *, search, **kwargs):
        if not search:
            snapshots.append(context)
            raise httpx.ReadError("offline")
        topic = context.get("follow_up", "root")
        topics.append(topic)
        children = {"root": ["A", "B"], "A": ["B", "C"], "B": [], "C": ["D"]}
        text = topic + " 的依据" + "".join("\nFOLLOW_UP: " + q for q in children[topic])
        return (
            text,
            [{"status": "completed"}],
            {
                "https://example.org/shared": "公告",
                f"https://example.org/{topic}": topic,
            },
        )

    monkeypatch.setattr(analysts, "respond", model)
    with TestClient(app) as c:
        configure(c)
        path = create(c)
        plan = finish(c, path)["steps"]["plan"]
        assert plan["unresolved"] == ["D"]
        assert c.post(path + "/retry").is_success
        finish(c, path)
    assert topics == ["root", "A", "B", "C"]
    assert len(snapshots) == 2 and snapshots[0] == snapshots[1]
    assert snapshots[1]["notes"].split("\n\n") == [f"{t} 的依据" for t in topics]
    assert snapshots[1]["evidence"][-1]["refs"] == ["plan:1", "plan:5"]
