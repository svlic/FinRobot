"""Tests for system refactoring: Prompt API, token optimization, TTM DCF, and report improvements."""

import json

import pytest
from fastapi.testclient import TestClient

from research import analysts, prompts, valuation, workflow
from research.app import app
from research.test_app import configure, create, finish, model_fields
from research.test_valuation import BASE, QUOTE, RATES


def test_prompt_config_crud_reset_and_live_injection(monkeypatch, tmp_path):
    monkeypatch.setenv("RESEARCH_HOME", str(tmp_path))
    seen_instructions = []

    async def fake_fetch(kind, symbol, *, selection=None):
        row = dict(BASE, year="2025-12-31")
        values = {
            "profile": {"industry": "半导体", "market": "NASDAQ"},
            "financials": {"rows": [dict(row, year="2024-12-31", revenue=800), row]},
            "prices": {"price": 24, "history": [["2025-12-31", 24]]},
            "peers": {"AMD": "21"},
            "consensus": {"平均目标价": 30},
        }
        return dict(source=symbol, date=row["year"], currency="USD", **values[kind])

    async def model(client, model, instructions, context, *, search, unit, **kwargs):
        seen_instructions.append(instructions)
        if search:
            return (
                "公开年报披露",
                [{"status": "completed"}],
                {"https://example.org/ir": "年报"},
            )
        step = next(
            k
            for k, scope in analysts.SCOPES.items()
            if set(unit["fields"]) <= set(scope)
        )
        values = model_fields(step, unit["fields"])
        if step == "quality":
            values["assumptions"] = RATES
        return json.dumps(values), [], {}

    monkeypatch.setattr(workflow.data, "fetch", fake_fetch)
    monkeypatch.setattr(analysts, "respond", model)
    with TestClient(app) as c:
        items = c.get("/api/prompts").json()["items"]
        assert len(items) >= 15 and all(not x["customized"] for x in items)

        # Reject unknown key & oversized value
        assert (
            c.put("/api/prompts", json={"overrides": {"bad.key": "x"}}).status_code
            == 422
        )
        assert (
            c.put(
                "/api/prompts", json={"overrides": {"rules.shared": "x" * 4001}}
            ).status_code
            == 422
        )

        marker = "CUSTOM_PROMPT_MARKER_XYZ"
        saved = c.put(
            "/api/prompts",
            json={
                "overrides": {
                    "rules.shared": prompts.DEFAULT_PROMPTS["rules.shared"]
                    + " "
                    + marker
                }
            },
        )
        assert saved.is_success
        shared_item = next(
            x for x in saved.json()["items"] if x["key"] == "rules.shared"
        )
        assert shared_item["customized"] and marker in shared_item["value"]

        configure(c)
        job = finish(c, create(c))
        assert job["status"] == "Completed"
        assert any(marker in inst for inst in seen_instructions)

        # Single-key reset and full reset
        assert c.delete("/api/prompts/bad.key").status_code == 404
        after_one = c.delete("/api/prompts/rules.shared")
        assert after_one.is_success
        assert not next(
            x for x in after_one.json()["items"] if x["key"] == "rules.shared"
        )["customized"]

        c.put("/api/prompts", json={"overrides": {"step.plan.focus": "自定义规划焦点"}})
        after_all = c.delete("/api/prompts")
        assert after_all.is_success and all(
            not x["customized"] for x in after_all.json()["items"]
        )


def test_ttm_dcf_base_upgrade_and_fallback_disclosure():
    # Complete 4 quarters newer than 2024-12-31 annual -> DCF uses TTM base ending 2025-03-31 (C1)
    q_dates = ["2024-06-30", "2024-09-30", "2024-12-31", "2025-03-31"]
    quarters = [
        {
            "year": d,
            "revenue": 300,
            "net_income": 36,
            "ebit": 60,
            "da": 15,
            "capex": 20,
            "ocf": 55,
            "delta_nwc": 3,
            "cash": 120,
            "debt": 80,
            "shares": 100,
            "eps": 0.36,
        }
        for d in q_dates
    ]
    fin = {"currency": "USD", "rows": [BASE], "quarters": quarters}
    res = valuation.calculate({"industry": "Software"}, fin, QUOTE, RATES)
    assert res["as_of"] == "2025-03-31"
    # Latest quarter listed first, newline separated (Edit 1 + C3)
    lines = res["summary"].splitlines()
    assert lines[0].startswith("最新单季（截至 2025-03-31）")
    assert "最近年报（2024-12-31" in lines[1]
    assert "2025-03-31 TTM" in res["summary"]
    assert "【模型公式】以截至 2025-03-31 的滚动四季（TTM）" in res["notes"]

    # When latest quarter lacks cashflow fields -> falls back to annual with explicit disclosure
    incomplete_q = [{"year": "2025-03-31", "revenue": 320, "eps": 0.4}]
    res_fb = valuation.calculate(
        {"industry": "Software"},
        {"currency": "USD", "rows": [BASE], "quarters": incomplete_q},
        QUOTE,
        RATES,
    )
    assert res_fb["as_of"] == "2024-12-31"
    assert "【估值基期】" in res_fb["notes"] and "2025-03-31" in res_fb["notes"]
    assert res_fb["summary"].splitlines()[0].startswith("最新单季（截至 2025-03-31）")


def test_long_window_rolling_pe_supports_up_to_12_quarters():
    dates = [
        "2023-03-31",
        "2023-06-30",
        "2023-09-30",
        "2023-12-31",
        "2024-03-31",
        "2024-06-30",
        "2024-09-30",
        "2024-12-31",
        "2025-03-31",
    ]
    quarters = [{"year": d, "eps": 1.0 + i * 0.1} for i, d in enumerate(dates)]
    fin = {"currency": "USD", "rows": [BASE], "quarters": quarters}
    res = valuation.calculate({}, fin, QUOTE, None)
    rolling = next(t for t in res["tables"] if t["title"] == "滚动盈利对市盈率的影响")
    # 9 consecutive quarters -> 6 rolling TTM rows (+1 header = 7 rows)
    assert len(rolling["rows"]) == 7
    assert rolling["rows"][1][0] == "2023-12-31"
    assert rolling["rows"][-1][0] == "2025-03-31"


def test_report_structure_fixes_c5_c6_c7_c8_c9_c12_c14_c15_c16():
    fin = {
        "currency": "USD",
        "date": "2026-05-31",
        "source": "Yahoo",
        "rows": [dict(BASE, year="2025-05-31"), dict(BASE, year="2026-05-31")],
        "quarters": [
            {"year": "2026-08-31", "revenue": 250, "net_income": 30, "eps": 0.3},
            {"year": "2026-11-30", "revenue": 280, "net_income": 35, "eps": 0.35},
        ],
    }
    prices = {
        "date": "2026-12-23",
        "price": 24,
        "currency": "USD",
        "source": "Yahoo",
        "history": [["2026-11-30", 22], ["2026-12-23", 24]],
        "monthly_volume": {"2026-11": 100000, "2026-12": 120000},
        "recent": [
            {"date": "2026-12-22", "Open": 23, "High": 25, "Low": 22, "Close": 24}
        ],
    }
    d = {
        "profile": {"industry": "Software", "date": "2026-12-23", "source": "Yahoo"},
        "financials": fin,
        "prices": prices,
        "peers": {"date": "2026-12-23", "source": "Yahoo", "multiples": {}},
        "consensus": {"date": "2026-12-23", "source": "Yahoo"},
        "plan": {
            "plan": "规划 [plan:1]",
            "topics": [
                {
                    "title": "订单转化",
                    "owner": "business",
                    "question": "订单能否兑现？",
                    "metric": "RPO",
                    "basis": "依据 [plan:1]",
                }
            ],
        },
        "business": {
            "company": "公司以云与企业软件为核心盈利引擎。[business:1]",
            "segments": [["云服务", "按量订阅", "同比增50% [business:1]", "收入增速"]],
            "findings": [
                [
                    "订单转化",
                    "转化待验证",
                    "RPO上升 [business:1]",
                    "合同未公开",
                    "暂不调高假设",
                ]
            ],
            "events": "最新季报云收入加速 [business:1]",
        },
        "industry": {
            "industry": "算力需求高增 [industry:1]",
            "competition": "与超大规模云厂商直接竞争 [industry:1]",
            "balance": [["2026H1", "+18%", "+22%", "机构统计 [industry:1]"]],
            "method": "dcf",
            "method_rationale": "采用五年DCF以反映多年现金流爬坡。[industry:1]",
            "findings": [],
        },
        "quality": {
            "quality": "现金流承压 [quality:1]",
            "drivers": [],
            "cycles": [],
            "findings": [],
            "forecast": "预计五年年增10% [quality:1]",
            "method": "dcf",
            "assumptions": RATES,
        },
        "review": {
            "abstract": "基本面待现金验证且技术面未突破，暂观望。待量价确认再看。[review:1]",
            "risk": "下行风险：现金流恶化。[review:1]\n上行催化：交付超预期。[review:1]",
            "gap": "券商偏乐观 [review:1]",
            "brokers": [],
            "technicals": "尚未放量突破 [prices]",
            "pricing": "现价隐含较高增长 [valuation]",
            "judgement": "维持观望 [review:1]",
            "checkpoints": [
                ["RPO", "本期 [review:1]", "验证", "影响"],
                ["FCF", "本期 [review:1]", "验证", "影响"],
            ],
            "strategy": [["短线右侧", "突破均线 [prices]", "轻仓", "跌破止损"]],
            "calendar": [
                [f"Q+{n}", "催化 [review:1]", "信号", "动作"] for n in range(1, 5)
            ],
        },
    }
    d["valuation"] = workflow.calculate_valuation(d)
    steps = workflow.tasks()
    for step_name in ("plan", "business", "industry", "quality", "review"):
        steps[step_name]["rounds"] = [
            {
                "citations": {
                    f"{step_name}:1": {
                        "url": f"https://example.org/{step_name}",
                        "title": "来源",
                    }
                }
            }
        ]
    # Populate noisy unresolved lists including plan overflow and future vs current items
    steps["plan"]["unresolved"] = ["已被下游接管的规划问题"]
    steps["review"]["unresolved"] = [
        "FY27Q3财报发布后核对实际退款额",
        "未公开租约担保条款细节",
    ]
    steps["quality"]["unresolved"] = [
        "FY27Q3财报发布后核对实际退款额",  # duplicate!
        *(f"额外当前缺口{n}" for n in range(7)),
    ]

    job = {
        "id": "demo",
        "symbol": "ORCL",
        "name": "Oracle",
        "mock": False,
        "question": "",
        "config": {"include_candles": False},
        "steps": steps,
    }
    report = workflow.compose(job, d)
    secs = report["sections"]

    # C2/C3/Edit1: business narrative first, topic rendered as clean subsection without pipes or merged labels
    biz = next(s for s in secs if s.get("kicker", "").endswith("业务模式"))
    assert "企业软件为核心" in biz["text"]
    assert "专题｜" not in biz["text"]
    assert len(biz.get("subsections", [])) == 1
    assert biz["subsections"][0]["title"] == "订单转化"
    sub_lines = biz["subsections"][0]["text"].splitlines()
    assert "合同未公开" in sub_lines and "暂不调高假设" in sub_lines
    assert any(s["title"] == "单季业绩与中长期展望" for s in secs)

    # C8: method_rationale in valuation section, NOT in competition section
    ind = next(s for s in secs if s.get("kicker", "").endswith("供需与竞争"))
    val_sec = next(s for s in secs if s["title"] == "盈利预测与估值情景")
    assert "采用五年DCF" not in ind["text"] and "采用五年DCF" in val_sec["text"]

    # C9: 1-row balance table does NOT emit a 1-point chart
    assert "chart" not in ind

    # C12: candles omitted by default, included when include_candles=True
    tech = next(s for s in secs if s.get("kicker", "").endswith("量价验证"))
    assert not any(c.get("kind") == "candles" for c in tech.get("charts", []))
    job["config"]["include_candles"] = True
    tech_on = next(
        s
        for s in workflow.compose(job, d)["sections"]
        if s.get("kicker", "").endswith("量价验证")
    )
    assert any(c.get("kind") == "candles" for c in tech_on.get("charts", []))

    # C5/C6/C14/C15/C16: historical tables paired directly with trend charts; forecast/bridge inline; classified audit
    qual = next(s for s in secs if s.get("kicker", "").endswith("盈利质量"))
    profit_t = next(t for t in qual["tables"] if t["title"].startswith("历史盈利能力"))
    cf_t = next(t for t in qual["tables"] if t["title"].startswith("现金流质量"))
    bs_t = next(t for t in qual["tables"] if t["title"].startswith("负债与股本"))
    assert len(profit_t.get("charts", [])) == 2
    assert len(cf_t.get("charts", [])) == 1
    assert len(bs_t.get("charts", [])) == 1
    assert not qual.get("charts")
    assert any(t["title"].startswith("自主预测") for t in val_sec["tables"])
    assert any(t["title"] == "基准估值" for t in val_sec["tables"])
    appendix = secs[-2]
    assert not appendix["tables"]  # core tables moved inline!
    assert "已被下游接管的规划问题" not in appendix["text"]
    assert "【当前公开披露缺口" in appendix["text"]
    assert "【未来财报与事件待跟踪" in appendix["text"]
    assert "已归档于研究过程记录" in appendix["text"]  # capped at top 5


def test_context_pruning_strips_urls_and_adds_fiscal_calendar():
    steps = workflow.tasks()
    steps["plan"]["rounds"] = [
        {
            "topic": "t0",
            "calls": [],
            "citations": {
                "plan:1": {
                    "url": "https://very-long-domain.example.com/filings/2026/10q/full-document?token=abcdef",
                    "title": "Oracle FY27Q2 10-Q Filing",
                }
            },
        }
    ]
    job = {
        "id": "x",
        "symbol": "ORCL",
        "name": "Oracle",
        "question": "",
        "start": "2026-12-25T00:00:00+08:00",
        "steps": steps,
    }
    data = {
        "profile": {
            "name": "Oracle",
            "summary": "S" * 1800,
            "source": "Yahoo",
            "date": "2026-12-23",
        },
        "financials": {
            "date": "2026-05-31",
            "rows": [BASE, BASE],
            "quarters": [BASE] * 8,
            "source": "Yahoo",
        },
        "plan": {"plan": "概述 [plan:1]", "topics": []},
    }
    u_search = analysts.unit("follow up", depth=1)
    ctx = analysts.context_for("business", job, data, u_search)
    # No raw URLs leaked to LLM context
    assert "https://" not in json.dumps(ctx["references"])
    assert ctx["references"]["plan:1"] == "Oracle FY27Q2 10-Q Filing"
    # profile.summary pruned on downstream steps
    assert "summary" not in ctx["materials"]["profile"]
    # Fiscal calendar anchor injected for non-Dec fiscal year (C2)
    assert "5 月" in ctx["fiscal_calendar"]
    # Deep follow-up prunes financials to latest annual + 5 quarters
    assert len(ctx["materials"]["financials"]["rows"]) == 1
    assert len(ctx["materials"]["financials"]["quarters"]) == 5


def test_default_search_budgets_prevent_plan_runaway():
    cfg = analysts.Settings().model_dump(mode="json")
    assert cfg["max_depth"] == 1
    assert cfg["search_budgets"]["plan"] == 2
    assert cfg["search_budgets"]["review"] == 3
    assert cfg["include_candles"] is False
    with pytest.raises(ValueError):
        analysts.Settings(search_budgets={"unknown_step": 3})


def test_dcf_capex_normalization_and_10q_filings_supplement():
    """Verify C0 + C1 fix: high-CapEx TTM (>100% CapEx/rev) + 10-Q filings supplement + glide path."""
    annual = {
        "year": "2026-05-31",
        "revenue": 66865.0,
        "gross_profit": 44162.0,
        "ebit": 20334.0,
        "net_income": 15990.0,
        "da": 7475.0,
        "capex": 55258.0,  # 82.6% of revenue (AI datacenter surge)
        "ocf": 27000.0,
        "delta_nwc": -500.0,
        "cash": 21162.0,
        "debt": 135383.0,
        "shares": 2875.0,
    }
    # 3 complete quarters + 1 newest 10-Q where Yahoo only has revenue/eps (mirrors ORCL 2026-11-30)
    quarters = [
        {
            "year": "2026-02-28",
            "revenue": 17190.0,
            "gross_profit": 11500.0,
            "ebit": 5466.0,
            "net_income": 4000.0,
            "da": 2000.0,
            "capex": 18600.0,
            "ocf": 7000.0,
            "delta_nwc": 0.0,
            "cash": 20000.0,
            "debt": 120000.0,
            "shares": 2875.0,
        },
        {
            "year": "2026-05-31",
            "revenue": 18600.0,
            "gross_profit": 12200.0,
            "ebit": 5800.0,
            "net_income": 4200.0,
            "da": 2100.0,
            "capex": 19500.0,
            "ocf": 7500.0,
            "delta_nwc": 0.0,
            "cash": 21162.0,
            "debt": 135383.0,
            "shares": 2875.0,
        },
        {
            "year": "2026-08-31",
            "revenue": 19800.0,
            "gross_profit": 12700.0,
            "ebit": 6000.0,
            "net_income": 4300.0,
            "da": 2400.0,
            "capex": 24000.0,
            "ocf": 8000.0,
            "delta_nwc": 0.0,
            "cash": 19000.0,
            "debt": 145000.0,
            "shares": 2878.0,
        },
        {
            "year": "2026-11-30",
            "revenue": 22089.0,
            "gross_profit": None,
            "ebit": None,
            "net_income": None,
            "eps": 1.58,
            "da": None,
            "capex": None,
            "ocf": None,
            "delta_nwc": None,
            "cash": None,
            "debt": None,
            "shares": None,
        },
    ]
    fin = {
        "currency": "USD",
        "date": "2026-05-31",
        "rows": [annual],
        "quarters": quarters,
    }
    profile = {"industry": "Software - Infrastructure"}
    prices = {"date": "2026-12-23", "price": 195.0, "currency": "USD"}

    # Without normalization: extreme fixed 82.6% CapEx warns and falls back to annual
    fixed = valuation.calculate(
        profile,
        fin,
        prices,
        {
            "growth": 0.22,
            "wacc": 0.095,
            "terminal_growth": 0.03,
            "tax_rate": 0.18,
        },
        selected="dcf",
    )
    assert fixed["as_of"] == "2026-05-31"
    assert "正常化路径" in fixed.get("warning", "")

    # With 10-Q filings supplement + target_capex_pct/target_ebitda_margin normalization:
    # Anchors on 2026-11-30 TTM (CapEx/rev = 114% > 100%, NWC/rev = -25% smoothed!) and glides down cleanly!
    filing_q2 = {
        "year": "2026-11-30",
        "source": "[quality:2]",
        "revenue": 22089.0,
        "gross_profit": 14100.0,
        "ebit": 6900.0,
        "da": 2800.0,
        "capex": 26500.0,
        "delta_nwc": -19000.0,  # extreme one-off prepayment swing (-24% of TTM rev)
        "cash": 18500.0,
        "debt": 152000.0,
        "shares": 2880.0,
    }
    norm = valuation.calculate(
        profile,
        fin,
        prices,
        {
            "growth": 0.22,
            "wacc": 0.095,
            "terminal_growth": 0.03,
            "tax_rate": 0.18,
            "target_capex_pct": 0.22,
            "target_ebitda_margin": 0.45,
            "filings": [filing_q2],
        },
        selected="dcf",
    )
    assert norm["as_of"] == "2026-11-30"
    assert norm["latest_quarter"]["year"] == "2026-11-30"
    assert norm["latest_quarter"]["source"] == "[quality:2]"
    assert "2026-11-30 TTM" in norm["summary"]
    assert "正常化" in norm["notes"]
    assert "平滑处理" in norm["notes"]
    assert "正常化路径" not in norm.get("warning", "")

    # Normalized intrinsic value is dramatically higher & realistic vs un-normalized negative-FCF artifact
    def _val(res):
        bridge = next(t for t in res["tables"] if t["title"] == "基准估值")
        return float(
            next(r[1] for r in bridge["rows"] if r[0].startswith("每股价值")).replace(
                ",", ""
            )
        )

    assert _val(norm) > _val(fixed) * 2


def test_dcf_filings_validator_checks_citations_and_revenue_match():
    fin = {
        "currency": "USD",
        "date": "2026-05-31",
        "rows": [dict(BASE, year="2026-05-31")],
        "quarters": [{"year": "2026-11-30", "revenue": 22089.0}],
    }
    data = {"financials": fin, "industry": {"method": "dcf"}}
    refs = {"quality:1": {"url": "https://sec.gov/10q", "title": "10-Q"}}
    fields = {"forecast": analysts.SCOPES["quality"]["forecast"]}
    valid_filing = {
        "year": "2026-11-30",
        "source": "[quality:1]",
        "revenue": 22089.0,
        "gross_profit": 14100.0,
        "ebit": 6900.0,
        "da": 2800.0,
        "capex": 26500.0,
        "delta_nwc": 200.0,
        "cash": 18500.0,
        "debt": 152000.0,
        "shares": 2880.0,
    }
    payload = {
        "forecast": "结合最新 10-Q TTM 与第5年资本开支正常化假设。[quality:1]",
        "method": "dcf",
        "assumptions": {
            "growth": 0.2,
            "wacc": 0.095,
            "terminal_growth": 0.03,
            "tax_rate": 0.18,
            "target_capex_pct": 0.22,
            "target_ebitda_margin": 0.45,
            "filings": [valid_filing],
        },
    }
    out = analysts.validate("quality", json.dumps(payload), data, refs, fields)
    assert out["assumptions"]["target_capex_pct"] == 0.22
    assert len(out["assumptions"]["filings"]) == 1

    # Invalid citation in filing -> rejected
    bad_cite = json.loads(json.dumps(payload))
    bad_cite["assumptions"]["filings"][0]["source"] = "[quality:99]"
    with pytest.raises(analysts.OutputError, match="单季报表网页编号"):
        analysts.validate("quality", json.dumps(bad_cite), data, refs, fields)

    # Mismatched revenue -> rejected
    bad_rev = json.loads(json.dumps(payload))
    bad_rev["assumptions"]["filings"][0]["revenue"] = 99999.0
    with pytest.raises(analysts.OutputError, match="匹配数据源"):
        analysts.validate("quality", json.dumps(bad_rev), data, refs, fields)


def test_subsections_and_paired_historical_charts_in_exports():
    """Verify C2/C3/C5/C6 across HTML, Markdown, and Word DOCX exports."""
    from io import BytesIO

    from docx import Document

    from .exports import render_docx, render_html, render_markdown

    report = {
        "title": "测试公司研究报告",
        "headline": "测试结论标题",
        "subtitle": "行情截至 2026-12-23 · 估值基期截至 2026-11-30",
        "mock": False,
        "sections": [
            {
                "kicker": "01　盈利质量",
                "title": "盈利质量与资本结构",
                "text": "主章正文结论。[1]",
                "subsections": [
                    {
                        "title": "资本开支能否自我融资",
                        "text": "短期尚不能自我融资。[1]\n单季自由现金流为负。[1]\n融资条款细节未披露。\n需等待资本开支回落。",
                    }
                ],
                "tables": [
                    {
                        "title": "历史盈利能力（百万 USD）",
                        "rows": [["财年末", "收入"], ["2025", "100"], ["2026", "120"]],
                        "charts": [
                            {
                                "title": "历年收入与净利润走势（百万 USD）",
                                "labels": ["2025", "2026"],
                                "name": "收入",
                                "values": [100, 120],
                                "series": [{"name": "净利润", "values": [20, 25]}],
                            }
                        ],
                    },
                    {
                        "title": "现金流质量（百万 USD）",
                        "rows": [
                            ["财年末", "经营现金流"],
                            ["2025", "30"],
                            ["2026", "40"],
                        ],
                        "charts": [
                            {
                                "title": "历年现金流与资本开支走势（百万 USD）",
                                "labels": ["2025", "2026"],
                                "name": "经营现金流",
                                "values": [30, 40],
                            }
                        ],
                    },
                ],
            }
        ],
    }

    html = render_html(report)
    assert "<h3>资本开支能否自我融资</h3>" in html
    assert "专题｜" not in html
    # Paired ordering: table 1 -> chart 1 -> table 2 -> chart 2
    assert (
        html.index("历史盈利能力")
        < html.index("历年收入与净利润走势")
        < html.index("现金流质量")
        < html.index("历年现金流与资本开支走势")
    )

    md = render_markdown(report).decode()
    assert "### 资本开支能否自我融资" in md
    assert (
        md.index("历史盈利能力")
        < md.index("历年收入与净利润走势")
        < md.index("现金流质量")
        < md.index("历年现金流与资本开支走势")
    )

    doc = Document(BytesIO(render_docx(report)))
    headings = [p.text for p in doc.paragraphs if p.style.name == "Heading 2"]
    assert headings == [
        "资本开支能否自我融资",
        "历史盈利能力（百万 USD）",
        "历年收入与净利润走势（百万 USD）",
        "现金流质量（百万 USD）",
        "历年现金流与资本开支走势（百万 USD）",
    ]


def test_attach_historical_charts_characterization():
    """Lock exact chart payloads, rounding, gating, and non-mutation for _attach_historical_charts."""
    from research.workflow.report import _attach_historical_charts

    base_tables = [
        {"title": "历史盈利能力（百万 USD）", "rows": [["财年末", "收入"]]},
        {"title": "现金流质量（百万 USD）", "rows": [["财年末", "经营现金流"]]},
        {"title": "负债与股本（百万 USD）", "rows": [["财年末", "现金"]]},
    ]
    fin = {
        "currency": "USD",
        "rows": [
            {
                "year": "2023-12-31",
                "revenue": 800.0,
                "gross_profit": 480.0,
                "ebit": 160.0,
                "net_income": 100.0,
                "ocf": 150.126,
                "capex": 50.004,
                "cash": 60.555,
                "debt": 120.111,
            },
            {
                "year": "2024-12-31",
                "revenue": 1000.0,
                "gross_profit": 600.0,
                "ebit": 200.0,
                "net_income": 120.0,
                "ocf": 190.0,
                "capex": None,  # incomplete CF year should be skipped
                "cash": 80.0,
                "debt": 100.0,
            },
            {
                "year": "2025-12-31",
                "revenue": 1200.0,
                "gross_profit": 750.0,
                "ebit": 264.0,
                "net_income": 168.0,
                "ocf": 240.334,
                "capex": 90.111,
                "cash": None,  # incomplete BS year should be skipped
                "debt": 95.0,
            },
        ],
    }
    attached = _attach_historical_charts(base_tables, fin)
    # Input table dicts must not be mutated
    assert all("charts" not in t for t in base_tables)
    # Table 1 (CF): skips 2024 where capex is None; exact titles, labels, values, and FCF diff
    assert attached[1]["charts"] == [
        {
            "title": "历年现金流与资本开支走势（百万 USD）",
            "labels": ["2023-12-31", "2025-12-31"],
            "name": "经营现金流",
            "values": [150.13, 240.33],
            "series": [
                {"name": "资本开支", "values": [50.0, 90.11]},
                {"name": "自由现金流", "values": [100.12, 150.22]},
            ],
        }
    ]
    # Table 2 (BS): skips 2025 where cash is None; exact titles, labels, values, and net-debt diff
    assert attached[2]["charts"] == [
        {
            "title": "历年现金、总债务与净负债走势（百万 USD）",
            "labels": ["2023-12-31", "2024-12-31"],
            "name": "现金",
            "values": [60.55, 80.0],
            "series": [
                {"name": "总债务", "values": [120.11, 100.0]},
                {"name": "净负债", "values": [59.56, 20.0]},
            ],
        }
    ]

    # Single valid year (<2 points): neither Table 1 nor Table 2 attaches a chart
    one_year = _attach_historical_charts(
        base_tables, {"currency": "", "rows": [fin["rows"][0]]}
    )
    assert "charts" not in one_year[1] and "charts" not in one_year[2]
    assert "币种未知" in one_year[0]["charts"][0]["title"]

    # Fewer than 3 tables: handles len(tables) == 2 safely without IndexError
    two_tables = _attach_historical_charts(base_tables[:2], fin)
    assert len(two_tables) == 2 and "charts" in two_tables[1]
