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


def test_rolling_eps_holds_price_constant_and_skips_missing_quarters():
    dates = ["2024-03-31", "2024-06-30", "2024-09-30", "2024-12-31", "2025-03-31"]
    quarters = [
        {"year": day, "eps": eps}
        for day, eps in zip(dates, [-1, 1, 2, 2, 3], strict=True)
    ]
    fin = {"currency": "USD", "rows": [BASE], "quarters": quarters}

    def rolling():
        return [
            t["rows"]
            for t in valuation.calculate({}, fin, QUOTE, None)["tables"]
            if "滚动盈利" in t["title"]
        ]

    assert rolling()[0][1:] == [
        ["2024-12-31", "4.00", "24.00", "6.00"],
        ["2025-03-31", "8.00", "24.00", "3.00"],
    ]
    quarters.pop(2)
    assert not rolling()


@pytest.fixture
def modern(rates):
    def stress(margin, shift):
        return {
            "margin": margin,
            "roic": 0.12,
            "volume_change": [shift] * 5,
            "cost_change": [-shift] * 5,
            "capex_change": [shift / 2] * 5,
        }

    c = rates["cycle"]
    for key in ("terminal_maintenance", "terminal_da", "capital_turnover"):
        del c[key]
    c["outlook"] = {
        "bear": stress(0.15, -0.08),
        "base": {"margin": 0.25, "roic": 0.1},
        "bull": stress(0.35, 0.04),
        "dividend": 0.2,
        "hurdle": 0.18,
        "discount": 0.05,
    }
    return rates


def test_disclosed_quarter_and_holding_values(modern):
    q = {
        "year": "2025-03-31",
        "revenue": 240,
        "ebit": 60,
        "da": 10,
        "capex": 30,
        "delta_nwc": 3,
        "cash": 180,
        "debt": 90,
        "shares": 95,
    }
    fin = {"currency": "USD", "rows": [BASE], "quarters": [q]}
    result = valuation.calculate({}, fin, QUOTE, modern)["cycle"]
    # First year's realized flow = 60×80% + 10 − 30 − 3 = 25.
    explicit = 159.5 / 1.1**0.75 + sum(296 / 1.1 ** (t - 0.25) for t in range(2, 6))
    tv = 1075 * 1.02 * 0.25 * 0.8 * 0.8 / 0.08 / 1.1**4.75
    fair = (explicit + tv + 70) / 95
    half = ((explicit + tv) * 1.1**0.5 + 70) / 95 - 0.1
    year = ((explicit + tv) * 1.1 - 159.5 * (1.1**0.25 - 1) + 70) / 95 - 0.2
    assert result["scenarios"][2][1:4] == [f"{x:.2f}" for x in (fair, half, year)]
    assert result["limit"] == round(min(fair * 0.95, year / 1.18), 2)
    assert result["tables"][1]["rows"][6][1:] == [
        "8.35",
        "36.53%",
        "0.40",
        "1.20",
        "0.04",
        "1.59",
    ]
    assert result["tables"][4]["rows"][2][3] == f"{fair:.2f}"
    q["gross_profit"] = 115
    modern["cycle"]["guidance"] = {
        "revenue": 300,
        "gross_margin": 0.5,
        "source": "[quality:2]",
    }
    guided = valuation.calculate({}, fin, QUOTE, modern)["cycle"]
    assert guided["guidance"]["rows"][-1] == ["指引后余季合计", "535.00", "56.07%"]
    assert guided["scenarios"] == result["scenarios"]
    modern["cycle"]["guidance"]["revenue"] = 820
    assert not valuation.calculate({}, fin, QUOTE, modern)["cycle"]
    modern["cycle"]["guidance"] = None
    fin["quarters"] = [{"year": q["year"], "revenue": 240, "ebit": None}]
    assert not valuation.calculate({}, fin, QUOTE, modern)["cycle"]
    modern["cycle"]["filings"] = [dict(q, source="[quality:1]")]
    assert (
        valuation.calculate({}, fin, QUOTE, modern)["cycle"]["scenarios"]
        == result["scenarios"]
    )
    fin["quarters"][0]["revenue"] = 250
    assert not valuation.calculate({}, fin, QUOTE, modern)["cycle"]


def test_research_handoff_validates_cycle_inputs(modern):
    rates = modern
    assert {"business", "industry"} <= workflow.ancestors(workflow.tasks(), "quality")
    data = {
        "profile": {"memory_producer": True},
        "financials": {"currency": "USD", "rows": [BASE]},
    }
    fields = {"forecast": analysts.SCOPES["quality"]["forecast"]}

    def validate():
        raw = json.dumps(
            {
                "forecast": "测试 [quality:1]",
                "method": "cycle",
                "assumptions": rates,
            }
        )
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


@pytest.mark.parametrize("selected", ["cycle", "pe"])
def test_cycle_workflow_shares_one_set_of_scenarios(monkeypatch, modern, selected):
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

    async def fetch(kind, symbol, *, selection=None):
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
            "peers": {
                "multiples": {
                    code: {"date": QUOTE["date"], "pe": pe}
                    for code, pe in [("AAA", 20), ("BBB", 30)]
                }
            },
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
        if step == "plan":
            result["comparables"] = [
                [code, "同类产品 [plan:1]"] for code in ("AAA", "BBB")
            ]
        if step == "industry":
            assert set(context["method_options"]) == {"cycle", "pe", "none"}
            result["method"] = selected
        if step == "quality":
            assert {"business", "industry"} <= context["materials"].keys()
            assert context["valuation_method"] == selected
            assert ("assumptions" in instructions) == (selected == "cycle")
            result["cycles"] = [
                [label, "库存 [quality:1]", "现金流", "股价"]
                for label in ("第一轮", "第二轮", "本轮")
            ]
            if selected == "cycle":
                result["assumptions"] = modern
        if step == "review" and selected == "cycle":
            assert context["materials"]["valuation"]["cycle"]["gaps"][1][4] == "-0.08"
        return json.dumps(result), [], {}

    monkeypatch.setattr(workflow.data, "fetch", fetch)
    monkeypatch.setattr(analysts, "respond", respond)
    asyncio.run(workflow.run(job, "test", lambda _: None))
    assert job["status"] == "Completed"
    steps = job["steps"]
    if selected == "pe":
        assert len(steps["quality"]["rounds"]) == 1
        valuation_result = steps["valuation"]["result"]
        assert "cycle" not in valuation_result
        assert "每股估值 30.00 USD" in valuation_result["summary"]
        return
    assert len(steps["quality"]["rounds"]) == 3
    report = steps["report"]["result"]
    sections = report["sections"]
    assert (
        sections[0]["tables"][0]["rows"]
        == steps["valuation"]["result"]["cycle"]["scenarios"]
    )
    profit_table = next(
        t for t in sections[3]["tables"] if t["title"].startswith("历史盈利能力")
    )
    assert profit_table["charts"][1]["values"] == [35]
    assert sections[8]["tables"][0]["rows"][1][0] == "FY2025"
    assert "买入上限" in sections[7]["tables"][0]["title"]
    assert "交易情景" in sections[7]["tables"][1]["title"]
    assert (
        "现金流风险" in sections[-2]["text"] and "现金流风险" not in report["subtitle"]
    )
    assert (
        "[quality:" not in str(sections)
        and "[quality:1]" in steps["quality"]["result"]["forecast"]
    )
