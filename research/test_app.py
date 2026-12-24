import asyncio
import json
from threading import Event
from unittest.mock import AsyncMock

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


def model_fields(step, fields):
    result = {}
    for key, spec in fields.items():
        text = f"{key} [{step}:1]"
        result[key] = [[text] * len(spec)] * 3 if isinstance(spec, list) else text
    if "topics" in fields:
        result["topics"] = [
            ["回款与账期", "quality", "回款是否放缓？", "应收账期", "应收增加 [plan:1]"]
        ]
    if "calendar" in fields:
        result["calendar"] = [
            [f"Q+{n}", "季报 [review:1]", "应收变化", "调整营运资金"]
            for n in range(1, 5)
        ]
    if "cycles" in fields:
        result["cycles"] = []
    if "competition" in fields:
        result["method"] = "dcf"
    if "balance" in fields:
        result["balance"] = [["产品A", "-3%", "7.5%", "同期 [industry:1]"]]
    if "findings" in fields:
        result["findings"] = (
            [
                [
                    "回款与账期",
                    "账期延长",
                    "应收增加 [quality:1]",
                    "交付时点变化",
                    "调高营运资金占用",
                ]
            ]
            if step == "quality"
            else []
        )
    if "checkpoints" in fields:
        result["checkpoints"] = [
            [name, "本期 [review:1]", "验证", "影响"] for name in ("应收账期", "毛利率")
        ]
    return result


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("LLM_BASE", "https://model.example/v1")
    monkeypatch.setenv("LLM_MODEL", "test")
    monkeypatch.setenv("LLM_KEY", "test")

    async def analyze(step, job, data, key, save):
        result = model_fields(step, analysts.SCOPES[step])
        if step == "plan":
            result["topics"] = analysts._topics(result["topics"])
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
    assert events.headers["cache-control"] == "no-store"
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
            sections = report["sections"]
            assert not report["mock"] and "28.97" in sections[0]["text"]
            assert sections[0]["tables"][0]["rows"][0][-1] == "失效或退出条件"
            assert any(
                "账期延长" in sub["text"] for sub in sections[3].get("subsections", [])
            )
            assert "回款与账期" in sections[-2]["text"]
            assert sections[1]["tables"][0]["title"] == "业务拆解与跟踪指标"
            assert sections[-3]["tables"][0]["title"] == "下期财报验证清单"
            assert any(
                t["title"].startswith("历史盈利能力") for t in sections[3]["tables"]
            )
            assert any(t["title"].startswith("基准估值") for t in sections[4]["tables"])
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
    "kind,invalid",
    [
        ("prices", {"history": [["2025-12-31", 51]]}),
        ("prices", {"price": True, "history": [["2025-12-31", True]]}),
        ("financials", {"rows": [None]}),
        ("financials", {"rows": [{"year": "2025-12-31", "revenue": "unknown"}]}),
        ("profile", {"summary": "\ud800"}),
    ],
)
def test_bad_required_snapshot_stops_at_source(monkeypatch, configured, kind, invalid):
    original = data.fetch

    async def malformed(k, symbol):
        result = await original(k, symbol)
        return {**result, **invalid} if k == kind else result

    monkeypatch.setattr(data, "fetch", malformed)
    with TestClient(app) as c:
        configure(c)
        path = create(c)
        failed = finish(c, path)
        assert failed["status"] == failed["steps"][kind]["status"] == "Failed"
        assert "result" not in failed["steps"][kind]
        assert c.get(path + "/export/md").status_code == 409
        monkeypatch.setattr(data, "fetch", original)
        assert c.post(path + "/retry").is_success
        assert finish(c, path)["status"] == "Completed"


def test_refresh_keeps_previous_report_and_sources_until_replacement(
    monkeypatch, configured
):
    original = data.fetch
    analyze = workflow.analyze

    async def incomplete(kind, symbol):
        return {} if kind == "peers" else await original(kind, symbol)

    async def review(step, job, *args):
        if step == "review":
            job["steps"][step]["rounds"] = [
                {
                    "citations": {
                        "review:1": {
                            "url": "https://example.org/old",
                            "title": "旧版来源",
                        }
                    }
                }
            ]
        return await analyze(step, job, *args)

    async def fail_review(step, *args):
        if step == "review":
            raise analysts.ResearchError("终审中断")
        return await analyze(step, *args)

    with TestClient(app) as c:
        configure(c)
        monkeypatch.setattr(data, "fetch", incomplete)
        monkeypatch.setattr(workflow, "analyze", review)
        path = create(c)
        job = finish(c, path)
        assert job["status"] == job["steps"]["peers"]["status"] == "Partial"
        old = c.get(path + "/export/md").content
        assert b"https://example.org/old" in old
        monkeypatch.setattr(data, "fetch", original)
        monkeypatch.setattr(workflow, "analyze", fail_review)
        assert c.post(path + "/retry?step=peers").is_success
        assert finish(c, path)["status"] == "Failed"
    with TestClient(app) as c:
        failed = c.get(path).json()
        assert (
            failed["previous_report"]["references"]["review:1"]["title"] == "旧版来源"
        )
        assert failed["steps"]["business"] == job["steps"]["business"]
        assert c.get(path + "/export/md").status_code == 409
        previous = path + "/export/md?previous=true"
        download = c.get(previous)
        assert (
            download.content == old
            and "-previous.md" in download.headers["content-disposition"]
        )
        monkeypatch.setattr(workflow, "analyze", analyze)
        assert c.post(path + "/retry").is_success
        final = finish(c, path)
        assert final["status"] == "Completed" and "previous_report" not in final
        assert c.get(previous).status_code == 409
        assert b"https://example.org/old" not in c.get(path + "/export/md").content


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
            if step == "business":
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
        values = model_fields(step, analysts.SCOPES[step])
        if step == "business":
            values["segments"] = [
                ["产品", "订阅", "2026 年依据 [business:2]", "退货风险"]
            ]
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
            assert searches == ["plan"]
            assert "联网" in job["steps"]["plan"]["error"]
            assert c.get(path + "/export/md").status_code == 409
            return
        assert sorted(searches) == sorted([*analysts.SCOPES, "business", "review"])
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
        assert review["materials"]["valuation"]["scenarios"][2][0] == "基准"
        turns = job["steps"]["business"]["rounds"]
        assert turns[1]["calls"][0]["queries"] == ["客户退货"]
        assert job["steps"]["business"]["unresolved"] == ["有退货吗？"]
        report = c.get(path + "/export/md").text
        assert (
            "https://example.org/business/returns" in report and "2026 年依据" in report
        )
        assert "核查结果" not in report


@pytest.mark.parametrize(
    "row",
    [
        ["机构", "无来源", "DCF", "仅有市场均值 [consensus]"],
        ["机构", "买入 [review:9]", "PE", "假引用"],
        ["机构", "买入 [review:1]", "DCF"],
        ["机构", "买入 [review:1]", "DCF", "https://example.org"],
    ],
)
def test_broker_rows_need_their_own_web_evidence(row):
    fields = analysts.SCOPES["review"]
    values = model_fields("review", fields)
    values["brokers"] = []
    refs = {"review:1": {"url": "https://example.org"}}
    data = {"consensus": {"平均目标价": 56}}
    assert (
        analysts.validate("review", json.dumps(values), data, refs, fields)["brokers"]
        == []
    )
    values["brokers"].append(row)
    with pytest.raises(ValueError):
        analysts.validate("review", json.dumps(values), data, refs, fields)


def test_peer_selection_needs_product_evidence_and_respects_candidates():
    fields = analysts.SCOPES["plan"]

    def plan(candidates, rows):
        raw = json.dumps(dict(model_fields("plan", fields), comparables=rows))
        return analysts.validate(
            "plan", raw, {"profile": {"peers": candidates}}, {"plan:1": {}}, fields
        )["comparables"]

    basis = "直接竞争训练加速器，另有消费业务 [plan:1]"
    assert plan([], [["amd", basis]]) == {"AMD": basis}
    assert plan(["AMD"], []) == {}
    for rows in [
        [["INTC", basis]],
        [["AMD", "同行 [profile]"]],
        [["AMD", basis], ["amd", basis]],
    ]:
        with pytest.raises(analysts.OutputError):
            plan(["AMD"], rows)


def test_quarterly_chart_uses_consecutive_disclosures_only():
    quarters = [
        {"year": "2025-03-31", "revenue": 20, "eps": 3},
        {"year": "2025-09-30", "revenue": 80, "eps": 2, "net_income": 30},
        {"year": "2025-12-31", "revenue": 120, "eps": 2.5},
        {"year": "2026-03-31", "revenue": 170, "eps": 5},
    ]

    def trend():
        return workflow.quarterly_results(
            {"quarters": quarters, "currency": "USD"}, "2025-12-31"
        )[1]

    chart = trend()
    assert chart["labels"] == ["2025-09", "2025-12"] and chart["values"] == [100, 150]
    assert chart["series"][0]["values"] == [100, 125]
    quarters[1]["eps"] = 0
    assert "series" not in trend() and trend()["values"] == [80, 120]
    quarters[2]["net_income"] = -4
    assert trend()["series"][0]["values"] == [30, -4]
    quarters.pop(1)
    assert trend() is None


def test_format_normalizes_only_unambiguous_structure_and_citations():
    fields = analysts.SCOPES["plan"]
    refs = {"plan:1": {}, "plan:2": {}}
    values = model_fields("plan", fields)
    topic = values["topics"][0]
    values["topics"] = [dict(zip(fields["topics"], topic))]
    values["plan"] = ["披露【plan：1， plan:2】", "假设 [ profile ]"]
    raw = "\ufeff```JSON\n" + json.dumps(values) + "\n```\n"
    result = analysts.validate("plan", raw, {"profile": {}}, refs, fields)
    assert result["plan"] == "披露[plan:1][plan:2]\n假设 [profile]"
    assert result["topics"] == analysts._topics([topic])
    for bad in (
        "[plan:1, plan:9]",
        "[plan:1]【plan：9】",
        "[plan:1] [peers]",
        "缺少来源 [",
        "[plan:1] [plan:9",
        "[plan:1] \ud800",
        "[1]",
        "[plan:1] https://example.org",
    ):
        values["plan"] = bad
        with pytest.raises(analysts.OutputError, match="plan"):
            analysts.validate(
                "plan",
                json.dumps(values),
                {"peers": {"source": "未获取"}},
                refs,
                fields,
            )


def test_plan_keeps_topics_across_invalid_output_and_restart(monkeypatch):
    calls = []

    async def model(client, model, instructions, context, *, search, unit, **kwargs):
        if search:
            calls.append("search")
            return (
                "公司披露",
                [{"status": "completed"}],
                {"https://example.org/ir": "公告"},
            )
        calls.append(list(unit["fields"]))
        step = context["evidence"][0]["refs"][0].split(":")[0]
        values = model_fields(step, unit["fields"])
        if step == "plan" and unit["attempts"] <= 2:
            values["plan"] = "未核实 [private-data]"
        elif step == "plan":
            assert "未知引用" in instructions and "private-data" not in instructions
            assert context["completed_fields"]["topics"][0]["metric"] == "应收账期"
            values = {"plan": "已核实 [profile]", "topics": []}
        elif step == "quality":
            values["assumptions"] = {
                "growth": 0.1,
                "wacc": 0.1,
                "terminal_growth": 0.02,
                "tax_rate": 0.2,
            }
        return json.dumps(values), [], {}

    monkeypatch.setattr(analysts, "respond", model)
    with TestClient(app) as c:
        configure(c, retries=1)
        path = create(c)
        plan = finish(c, path)["steps"]["plan"]
        assert plan["status"] == "Failed" and "未知引用" in plan["error"]
        assert "private-data" not in json.dumps(plan)
        assert len(plan["events"]) == 1
        assert list(plan["draft"]) == ["topics"]
        assert c.get(path + "/export/md").status_code == 409
    with TestClient(app) as c:
        assert c.post(path + "/retry").is_success
        job = finish(c, path)
        assert (
            job["status"] == "Completed"
            and "回款与账期" in c.get(path + "/export/md").text
        )
        plan = job["steps"]["plan"]
        assert plan["status"] == "Completed" and len(plan["rounds"]) == 1
        assert calls[:4] == ["search", ["plan", "topics"], ["plan"], ["plan"]]
        assert plan["result"]["plan"] == "已核实 [profile]"
        assert plan["result"]["topics"][0]["metric"] == "应收账期"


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


@pytest.mark.parametrize(
    "industry,financials,topics,method,summary",
    [
        (
            "Banks - Regional",
            {"common_equity": 800000, "ebit": None},
            [
                [
                    "存款成本",
                    "quality",
                    "存款重定价能否改善息差？",
                    "净息差",
                    "负债成本上升 [plan:1]",
                ],
                [
                    "信贷竞争",
                    "industry",
                    "同行是否放宽授信？",
                    "贷款增速",
                    "贷款增长 [plan:1]",
                ],
            ],
            "financial",
            "每股估值 48.00 USD",
        ),
        (
            "Software",
            {"ebit": -100, "ocf": -1800, "net_income": -500},
            [
                [
                    "订阅留存",
                    "business",
                    "续费能否弥补获客成本？",
                    "续费率",
                    "获客变贵 [plan:1]",
                ],
                [
                    "渠道折扣",
                    "business",
                    "折扣能否拉动净增客户？",
                    "净增客户",
                    "经销占比增加 [plan:1]",
                ],
                [
                    "融资窗口",
                    "quality",
                    "资金能否支持下一轮扩张？",
                    "现金余额",
                    "仍在亏损 [plan:1]",
                ],
            ],
            "turnaround",
            "覆盖 30.00 个月",
        ),
    ],
)
def test_agenda_drives_search_review_and_delivery(
    monkeypatch, industry, financials, topics, method, summary
):
    original = data.fetch
    seen = []
    basis = "同一客户群，收入结构不同 [plan:1]"
    selected = "pb" if method == "financial" else "none"

    async def fetch(kind, symbol, *, selection=None):
        result = await original(kind, symbol)
        if kind == "peers":
            assert selection == {"AAA": basis, "BBB": basis}
            result.pop("AMD")
            result.update(
                AAA="样本一",
                BBB="样本二",
                multiples={
                    "AAA": {"date": result["date"], "pb": 1, "pe": 10},
                    "BBB": {"date": result["date"], "pb": 1.4, "pe": 12},
                },
            )
        if kind == "profile":
            result["industry"] = industry
        if kind == "financials":
            result["rows"][-1].update(financials)
        return result

    async def model(client, model, instructions, context, *, search, unit, **kwargs):
        step = next(
            k
            for k, fields in analysts.SCOPES.items()
            if json.dumps(fields, ensure_ascii=False) in instructions
        )
        if step == "industry" and method == "financial":
            assert set(context["method_options"]) == {"pe", "pb", "none"}
        if step in ("quality", "review"):
            assert context["valuation_method"] == selected
            assert "assumptions" not in instructions
            if step == "quality" and selected == "pb":
                assert "可持续 ROE" in instructions
            if step == "review" and selected == "pb":
                assert "同业市净率估值" in context["materials"]["valuation"]
        if search:
            if "assignment" in context:
                t = context["assignment"]
                seen.append((step, unit["title"], t["metric"]))
            return (
                "独立证据",
                [{"status": "completed"}],
                {f"https://example.org/{step}/{len(seen)}": "披露"},
            )
        values = model_fields(step, unit["fields"])
        if step == "plan":
            values["topics"] = topics
            values["comparables"] = [["AAA", basis], ["BBB", basis]]
        elif step == "review":
            for title, owner, *_ in topics:
                assert title in [
                    row[0] for row in context["materials"][owner]["findings"]
                ]
            values["checkpoints"] = [
                [t[3], "基准 [review:1]", "阈值", "影响"] for t in topics
            ]
        else:
            if step == "industry":
                values["method"] = selected
                values["competition"] = (
                    "根据资产质量选择市净率 [industry:1]"
                    if selected == "pb"
                    else "可比样本不足 [industry:1]"
                )
            values["findings"] = [
                [name, "判断", f"依据 [{refs[0]}]", "另一解释", "影响"]
                for name, refs in reversed(context["topic_sources"].items())
            ]
        return json.dumps(values), [], {}

    monkeypatch.setattr(data, "fetch", fetch)
    monkeypatch.setattr(analysts, "respond", model)
    with TestClient(app) as client:
        configure(client)
        path = create(client)
        job = finish(client, path)
        assert job["status"] == "Completed"
        assert sorted(seen) == sorted((t[1], t[2], t[3]) for t in topics)
        assert job["steps"]["quality"]["result"]["assumptions"] is None
        sections = job["steps"]["report"]["result"]["sections"]
        assert summary in sections[0]["text"]
        md = client.get(path + "/export/md").text
        assert "估值方法对照" not in md and "同业市盈率估值" not in md
        assert ("同业市净率估值" in md) == (selected == "pb")
        assert "选法依据与适用边界" not in md
        assert "基本面决定是否参与" not in sections[0]["text"]
        peers = next(t for t in sections[2]["tables"] if t["title"] == "上市同业估值")
        assert peers["rows"][1][1].startswith("同一客户群，收入结构不同 [")
        assert "plan:" not in peers["rows"][1][1]
        assert sum(
            sub["text"].count("另一解释")
            for s in sections[1:4]
            for sub in s.get("subsections", [])
        ) == len(topics)
        for t in topics:
            assert t[0] in sections[-2]["text"]
            assert t[2] in client.get(path + "/export/md").text


def test_reject_cross_topic_evidence_and_missing_recheck():
    fields = {"findings": analysts.FINDINGS}
    sources = {"留存": ["business:1"], "折扣": ["business:2"]}
    refs = {"business:1": {}, "business:2": {}}
    rows = [[name, "判断", "依据 [business:1]", "反证", "影响"] for name in sources]
    for invalid in (rows, rows[:1], []):
        with pytest.raises(ValueError, match="findings.*topic_sources"):
            analysts.validate(
                "business", json.dumps({"findings": invalid}), {}, refs, fields, sources
            )
    fields = {"checkpoints": analysts.SCOPES["review"]["checkpoints"]}
    plan = {"topics": [{"metric": "续费率"}]}
    with pytest.raises(ValueError, match="checkpoints.*专题指标"):
        analysts.validate(
            "review",
            json.dumps(model_fields("review", fields)),
            {"plan": plan},
            {"review:1": {}},
            fields,
        )


def test_topic_split_and_followup_preserve_evidence_on_format_retry(monkeypatch):
    searches = []

    async def model(client, model, instructions, context, *, search, unit, **kwargs):
        if search:
            step = next(
                k
                for k, fields in analysts.SCOPES.items()
                if json.dumps(fields, ensure_ascii=False) in instructions
            )
            text = "本期披露"
            if step == "quality":
                assert context["assignment"]["metric"] == "应收账期"
                searches.append(unit["title"])
                if len(searches) == 1:
                    raise TimeoutError
                if len(searches) == 2:
                    text += "\nFOLLOW_UP: 核查期后收款"
            return (
                text,
                [{"status": "completed"}],
                {f"https://example.org/{step}/{len(searches)}": "披露"},
            )
        step = context["evidence"][0]["refs"][0].split(":")[0]
        values = model_fields(step, unit["fields"])
        if step == "quality":
            assert context["topic_sources"] == {
                "回款与账期": ["quality:1", "quality:2", "quality:3"]
            }
            if unit["attempts"] == 1:
                values["findings"] = []
            else:
                assert "上次输出未通过校验：findings" in instructions
                assert list(unit["fields"]) == ["findings"]
                assert context["completed_fields"]["assumptions"]["growth"] == 0.12
                values["findings"][0][2] = "期后收款 [quality:3]"
            values["assumptions"] = {
                "growth": 0.12,
                "wacc": 0.1,
                "terminal_growth": 0.025,
                "tax_rate": 0.2,
            }
        return json.dumps(values), [], {}

    monkeypatch.setattr(analysts, "respond", model)
    with TestClient(app) as client:
        configure(client, retries=1, max_depth=2)
        job = finish(client, create(client))
        assert job["status"] == "Completed"
        assert len(searches) == 4 and searches[-1] == "核查期后收款"
        report = job["steps"]["report"]["result"]
        number = next(n for n, key in report["citations"].items() if key == "quality:3")
        assert any(
            f"期后收款 [{number}]" in sub["text"]
            for sub in report["sections"][3].get("subsections", [])
        )


@pytest.mark.parametrize("failure", ["timeout", "disconnect", "legacy"])
def test_followup_failure_keeps_evidence_and_discloses_gap(
    monkeypatch, configured, failure
):
    downstream = workflow.analyze
    searches = []
    notes = "原始披露" * 1800

    async def analyze(step, *args):
        if step == "plan":
            return await analysts.analyze(step, *args)
        return await downstream(step, *args)

    async def model(client, model, instructions, context, *, search, unit, **kwargs):
        if search:
            searches.append(unit["depth"])
            if unit["depth"] == 2:
                assert len(context["notes"]) < 2000 and len(context["evidence"]) == 2
                if failure == "legacy":
                    raise analysts.ResearchError("simulate old failure")
                if failure == "disconnect":
                    raise httpx.ReadError("connection lost")
                raise httpx.ReadTimeout("idle")
            question = ["核查客户协议", "核查解约赔偿公式"][unit["depth"]]
            return (
                notes + "\nFOLLOW_UP: " + question,
                [{"status": "completed"}],
                {f"https://example.org/{unit['depth']}": "披露"},
            )
        assert context["unresolved"] == ["核查解约赔偿公式"]
        assert context["notes"] == notes + "\n\n" + notes
        assert set(context["references"]) == {"plan:1", "plan:2"}
        return json.dumps(model_fields("plan", unit["fields"])), [], {}

    monkeypatch.setattr(workflow, "analyze", analyze)
    monkeypatch.setattr(analysts, "respond", model)
    with TestClient(app) as c:
        configure(c, max_depth=2, search_budgets={"plan": 6})
        path = create(c)
        job = finish(c, path)
        if failure == "legacy":
            assert job["status"] == "Failed"
            failed = job["steps"]["plan"]["units"][-1]
            failed.update(error="读取空闲超时，原请求状态未知", attempts=2)
            c.portal.call(
                app.state.db.execute,
                "UPDATE jobs SET body=? WHERE id=?",
                (json.dumps(job), job["id"]),
            )
            assert c.post(path + "/retry").is_success
            job = finish(c, path)
        assert job["status"] == "Completed"
        plan = job["steps"]["plan"]
        assert searches == [0, 1, 2]
        assert plan["units"][2]["deferred"] and plan["units"][3]["kind"] == "format"
        assert "核查解约赔偿公式" in c.get(path + "/export/md").text


def test_timeout_cannot_borrow_another_topics_sources(monkeypatch, configured):
    downstream = workflow.analyze

    async def analyze(step, *args):
        if step == "quality":
            return await analysts.analyze(step, *args)
        result = await downstream(step, *args)
        if step == "plan":
            result["topics"].append(
                {
                    "title": "融资",
                    "question": "再融资成本？",
                    "owner": "quality",
                    "metric": "利率",
                }
            )
        return result

    async def model(client, model, instructions, context, *, search, unit, **kwargs):
        if unit["topic"] == "融资":
            raise TimeoutError
        return "账期数据", [{"status": "completed"}], {"https://example.org/ar": "披露"}

    monkeypatch.setattr(workflow, "analyze", analyze)
    monkeypatch.setattr(analysts, "respond", model)
    with TestClient(app) as c:
        path = create(c)
        job = finish(c, path)
        step = job["steps"]["quality"]
        assert job["status"] == "Failed" and "时限" in step["error"]
        assert (
            len(step["rounds"]) == 1 and step["rounds"][0]["assignment"] == "回款与账期"
        )
        assert not any(u.get("deferred") for u in step["units"])
        assert c.get(path + "/export/md").status_code == 409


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
            if len(fields) == len(analysts.SCOPES[step]):
                raise TimeoutError
            if "judgement" in fields:
                if formats.count((step, list(fields))) == 1:
                    raise httpx.ReadError("disconnected")
                assert context["completed_fields"]["risk"] == "risk [review:1]"
                assert (
                    context["completed_fields"]["brokers"][0][0] == "brokers [review:1]"
                )
                assert "已核实主营收入" in context["notes"]
                assert context["references"]["review:1"] == "披露"
        values = model_fields(step, fields)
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
        configure(c, max_depth=2, search_budgets={"plan": 6})
        path = create(c)
        job = finish(c, path)
        plan = job["steps"]["plan"]
        assert plan["units"][0]["status"] == "Partial"
        assert "空闲" in plan["units"][0]["error"]
        assert len(plan["rounds"]) == 3 and searches[3][1] == "新产品的收入占比？"
        review = job["steps"]["review"]
        first_group = ["risk", "gap", "brokers", "technicals", "pricing"]
        assert "网络中断" in review["error"] and list(review["draft"]) == first_group
    with TestClient(app) as c:
        assert c.post(path + "/retry?step=review").is_success
        job = finish(c, path)
        assert job["status"] == "Completed"
        assert job["steps"]["plan"] == plan
        assert len(searches) == 9 and formats.count(("review", first_group)) == 1
        number = next(
            n
            for n, key in job["steps"]["report"]["result"]["citations"].items()
            if key == "review:1"
        )
        assert rf"judgement \[{number}\]" in c.get(path + "/export/md").text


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


def test_refresh_cannot_discard_pending_id_and_malformed_completion_clears_it(
    monkeypatch,
):
    fetch = data.fetch
    methods = []

    async def partial(kind, symbol):
        result = await fetch(kind, symbol)
        if kind == "profile":
            result["warning"] = "部分公司资料缺失"
        return result

    async def model(self, request, **kwargs):
        methods.append(request.method)
        body = {"id": "resp_1"}
        if request.method == "GET":
            body.update(status="completed", output=None)
        return httpx.Response(200, request=request, json=body)

    monkeypatch.setattr(data, "fetch", partial)
    monkeypatch.setattr(httpx.AsyncClient, "send", model)
    with TestClient(app) as c:
        configure(c, background=True)
        path = create(c)
        first = finish(c, path)
        assert first["steps"]["plan"]["units"][0]["response_id"] == "resp_1"
        assert c.post(path + "/retry?step=profile").status_code == 409
        assert c.get(path).json() == first
        assert c.post(path + "/retry").is_success
        plan = finish(c, path)["steps"]["plan"]
        assert methods == ["POST", "GET"]
        assert plan["status"] == "Failed" and "格式异常" in plan["error"]
        assert "response_id" not in plan["units"][0]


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


@pytest.mark.parametrize("fail_at", [1, 2])
def test_transient_failure_leaves_budget_for_formatting(monkeypatch, fail_at):
    calls = []
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)

    async def model(client, model, instructions, context, *, search, unit, **kwargs):
        calls.append(unit["kind"])
        if len(calls) == fail_at:
            response = httpx.Response(
                429,
                headers={"Retry-After": "4"},
                request=httpx.Request("POST", "https://example.org"),
            )
            response.raise_for_status()
        if search:
            return (
                "披露\nFOLLOW_UP: 复查",
                [{"status": "completed"}],
                {"https://example.org": "公告"},
            )
        assert context["unresolved"] == ["复查"]
        return json.dumps(model_fields("plan", unit["fields"])), [], {}

    monkeypatch.setattr(analysts, "respond", model)
    monkeypatch.setattr(analysts, "MAX_REQUESTS", 3)
    job = {
        "id": "test",
        "config": {
            "base": "https://example.org",
            "model": "test",
            "timeout": 5,
            "retries": 1,
        },
        "steps": workflow.tasks(),
        "start": workflow.now(),
        "symbol": "NVDA",
        "name": "NVDA",
        "question": "",
    }
    result = asyncio.run(
        analysts.analyze("plan", job, {"profile": {}}, "test", lambda _: None)
    )
    assert result["plan"] == "plan [plan:1]"
    assert calls == ["search", "search", "format"]
    sleep.assert_awaited_once_with(4)


def test_format_splits_shorten_input_without_losing_notes(monkeypatch, configured):
    original = workflow.analyze
    notes = "开头" + "披露" * 4000 + "末尾"
    lengths = []

    async def analyze(step, *args):
        if step == "plan":
            return await analysts.analyze(step, *args)
        return await original(step, *args)

    async def model(client, model, instructions, context, *, search, unit, **kwargs):
        if search:
            return notes, [{"status": "completed"}], {"https://example.org": "披露"}
        text = context["notes"]
        assert text.startswith("开头") and text.endswith("末尾")
        assert context["references"]["plan:1"] == "披露"
        lengths.append(len(text))
        if unit["depth"] == 0 or (unit["depth"] == 1 and "plan" in unit["fields"]):
            raise analysts.ComplexityError("超出容量")
        return json.dumps(model_fields("plan", unit["fields"])), [], {}

    monkeypatch.setattr(workflow, "analyze", analyze)
    monkeypatch.setattr(analysts, "respond", model)
    with TestClient(app) as c:
        job = finish(c, create(c))
        assert job["status"] == "Completed"
        assert job["steps"]["plan"]["units"][0]["notes"] == notes
        assert (
            lengths[0] == len(notes) > lengths[1] > lengths[2]
            and lengths[3] == lengths[1]
        )


def test_branching_followups_keep_evidence_and_stop_at_depth_limit(monkeypatch):
    topics = []
    snapshots = []

    async def model(client, model, instructions, context, *, search, **kwargs):
        if not search:
            snapshots.append(context)
            raise httpx.ReadError("offline")
        topic = context.get("follow_up", "root")
        topics.append(topic)
        children = {"root": ["A", "B"], "A": ["B", "C"], "B": [], "C": ["D", "d", "E"]}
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
        configure(c, max_depth=2, search_budgets={"plan": 6})
        path = create(c)
        plan = finish(c, path)["steps"]["plan"]
        assert plan["unresolved"] == ["D", "E"]
        assert len([e for e in plan["events"] if "待核实" in e]) == 1
        assert c.post(path + "/retry").is_success
        finish(c, path)
    assert topics == ["root", "A", "B", "C"]
    assert len(snapshots) == 2 and snapshots[0] == snapshots[1]
    assert snapshots[1]["notes"].split("\n\n") == [f"{t} 的依据" for t in topics]
    assert snapshots[1]["evidence"][-1]["refs"] == ["plan:1", "plan:5"]
