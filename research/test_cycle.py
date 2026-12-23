"""Contract tests for the product path and the research-to-report handoff."""

import asyncio
import json

import pytest

from research import analysts, valuation, workflow
from research.test_app import model_fields
from research.test_valuation import BASE, QUOTE


@pytest.fixture
def rates():
    floating = {
        "name": "普通产品",
        "share": 0.6,
        "asp": [-0.2, 0, 0, 0, 0],
        "volume": [0.25, 0, 0, 0, 0],
        "locked": [0.5] * 5,
        "cost": [0] * 5,
    }
    fixed = {
        "name": "定制产品",
        "share": 0.4,
        "asp": [0.1] * 5,
        "volume": [0] * 5,
        "locked": [1] * 5,
        "cost": [0] * 5,
    }
    return {
        "wacc": 0.1,
        "tax_rate": 0.2,
        "terminal_growth": 0.02,
        "cycle": {
            "products": [floating, fixed],
            "basis": "测试路径 [quality:1]",
            "cash_cost": 0.4,
            "opex": [200] * 5,
            "maintenance": [50] * 5,
            "expansion": [100, 0, 0, 0, 0],
            "lag": 1,
            "life": 5,
            "nwc": 0.1,
            "reserve": 20,
            "buyback": [24, 0, 0, 0, 0],
            "terminal_maintenance": 90,
            "terminal_da": 70,
            "capital_turnover": 2,
            "downside": 0.2,
            "upside": 0.15,
        },
    }


def test_product_cash_flow_and_reverse_bridge(rates):
    # Sales 600×1.25×(.5+.5×.8)+400=1075; cash costs 460. Year one
    # EBIT 365, later 345 when the new plant enters service.
    pv = 184.5 / 1.1 + sum(296 / 1.1**t for t in range(2, 6))
    steady = 276 + 70 - 90 - 1075 * 0.02 * 0.6
    price = (pv + steady * 1.02 / 0.08 / 1.1**5 - 40) / 100
    consensus = {
        "estimates": [
            {"year": year, "currency": currency, "basis": "GAAP", "eps": 3.21}
            for year, currency in [(2024, "USD"), (2025, "USD"), (2026, "HKD")]
        ]
    }
    result = valuation.calculate(
        {},
        {"currency": "USD", "rows": [BASE]},
        dict(QUOTE, price=price),
        rates,
        consensus,
    )
    cycle = result["cycle"]
    forecast, heat, bridge, protection, products = [t["rows"] for t in cycle["tables"]]
    annual = {k: v for k, *v in forecast}
    assert products[1][1] == "675.00" and products[6][1] == "400.00"
    assert annual["收入"] == ["1,075.00"] * 5
    assert annual["折旧"] == ["50.00"] + ["70.00"] * 4
    assert annual["FCFF"] == ["184.50"] + ["296.00"] * 4
    assert annual["EPS近似"][1] == f"{276 / (100 - 24 / price):.2f}"
    assert cycle["gaps"][1:] == [["FY2025", "EPS近似", "3.21", "2.92", "-0.29", "GAAP"]]
    assert cycle["scenarios"][2][4] == heat[2][2] == f"{price:.2f}"
    assert [r[4] for r in cycle["scenarios"][1:]] == [r[2] for r in heat[1:]]
    assert protection[1][2] == f"{1 - 510 / 1015:.2%}"
    assert dict(bridge)["现价要求的稳态FCFF"] == f"{steady:.2f}"
    assert float(dict(bridge)["现价隐含浮动ASP冲击（情景内）"].strip("%")) == 0
    assert "收入年增" not in str(result)
    assert cycle["charts"][1]["values"] == [292, 50, -50, -100, -7.5, 184.5]


def test_cycle_gaps_never_promote_mechanical_dcf(rates):
    fin = {"currency": "USD", "rows": [BASE]}
    result = valuation.calculate({}, fin, dict(QUOTE, currency="EUR"), rates)
    assert "现价隐含" not in str(result) and "仓位上限" not in result["summary"]
    rates["cycle"]["terminal_maintenance"] = 500
    result = valuation.calculate({}, fin, QUOTE, rates)
    assert result["cycle"]["scenarios"][2][4] == "—" and "稳态" in result["warning"]
    rates["cycle"] = None
    result = valuation.calculate({}, fin, QUOTE, rates)
    assert result["cycle"] == {} and "五年 DCF" not in str(result)


def test_research_handoff_validates_cycle_inputs(rates):
    assert {"business", "industry"} <= workflow.ancestors(workflow.tasks(), "quality")
    data = {
        "profile": {"memory_producer": True},
        "financials": {"currency": "USD", "rows": [BASE]},
    }
    fields = {"forecast": analysts.SCOPES["quality"]["forecast"]}

    def validate():
        raw = json.dumps({"forecast": "测试 [quality:1]", "assumptions": rates})
        return analysts.validate("quality", raw, data, {"quality:1": {}}, fields)

    assert validate()["assumptions"] == rates
    rates["cycle"]["basis"] = "伪造 [industry:2]"
    with pytest.raises(analysts.OutputError, match="未知引用"):
        validate()
    rates["cycle"]["products"][0]["share"] = 0.5
    with pytest.raises(analysts.OutputError, match="合计"):
        validate()
    rates["cycle"]["products"][1]["volume"].pop()
    with pytest.raises(analysts.OutputError, match="volume"):
        validate()


def test_cycle_workflow_shares_one_set_of_scenarios(monkeypatch, rates):
    job = {
        "id": "sample",
        "steps": workflow.tasks(),
        "config": {
            "concurrency": 3,
            "base": "https://example.org/",
            "timeout": 20,
            "retries": 0,
            "model": "test",
        },
        "symbol": "TEST",
        "name": "示例",
        "mock": True,
        "start": QUOTE["date"],
        "question": "现金流风险",
    }

    async def fetch(kind, symbol):
        fixtures = {
            "profile": {"memory_producer": True},
            "financials": {
                "rows": [dict(BASE, gross_profit=350)],
                "date": BASE["year"],
            },
            "prices": dict(QUOTE, history=[[QUOTE["date"], QUOTE["price"]]]),
            "consensus": {
                "estimates": [
                    {"year": 2025, "currency": "USD", "eps": 3, "basis": "non-GAAP"}
                ]
            },
            "peers": {},
        }
        return {
            "date": QUOTE["date"],
            "currency": "USD",
            "source": "测试",
            **fixtures[kind],
        }

    async def respond(client, model, instructions, context, *, search, unit, **kwargs):
        step = next(
            k
            for k, scope in analysts.SCOPES.items()
            if json.dumps(scope, ensure_ascii=False) in instructions
        )
        if search:
            return (
                "资料",
                [{"status": "completed"}],
                {f"https://example.org/{step}": "测试"},
            )
        result = model_fields(step, unit["fields"])
        if step == "quality":
            assert {"business", "industry"} <= context["materials"].keys()
            assert context["valuation_method"] == "cycle"
            result["cycles"] = [
                [label, "库存 [quality:1]", "现金流", "股价"]
                for label in ("第一轮", "第二轮", "本轮")
            ]
            result["assumptions"] = rates
        if step == "review":
            assert context["materials"]["valuation"]["cycle"]["gaps"][1][4] == "-0.08"
        return json.dumps(result), [], {}

    monkeypatch.setattr(workflow.data, "fetch", fetch)
    monkeypatch.setattr(analysts, "respond", respond)
    asyncio.run(workflow.run(job, "test", lambda _: None))
    assert job["status"] == "Completed"
    steps = job["steps"]
    assert len(steps["quality"]["rounds"]) == 3
    report = steps["report"]["result"]
    sections = report["sections"]
    assert (
        sections[0]["tables"][0]["rows"]
        == steps["valuation"]["result"]["cycle"]["scenarios"]
    )
    assert sections[3]["charts"][1]["values"] == [35]
    assert sections[5]["tables"][0]["rows"][1][0] == "FY2025"
    assert (
        "现金流风险" in sections[-2]["text"] and "现金流风险" not in report["subtitle"]
    )
    assert (
        "[quality:" not in str(sections)
        and "[quality:1]" in steps["quality"]["result"]["forecast"]
    )
