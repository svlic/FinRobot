"""Token-efficient context assembly, material pruning, and method routing."""

from __future__ import annotations

import re

from ..prompts import SCOPES
from ..valuation import METHOD_NAMES, framework, relative_inputs
from ..web import references


def cash_flow_model(data: dict) -> str:
    profile = data["profile"]
    method = framework(profile, data["financials"])
    if method != "dcf":
        return "none"
    if data.get("plan", {}).get("cyclical") or profile.get("memory_producer"):
        return "cycle"
    return "dcf"


def method_for(data: dict) -> str:
    # Studies started before method selection only have the original DCF inputs.
    return data.get("industry", {}).get("method") or cash_flow_model(data)


def method_options(data: dict) -> dict[str, str]:
    options = relative_inputs(
        data["profile"],
        data["financials"],
        data.get("prices", {}),
        data.get("peers", {}),
    )
    # A default quote basket without a cited business overlap is not a peer set.
    keys = list(options) if data.get("plan", {}).get("comparables") else []
    model = cash_flow_model(data)
    if model in ("dcf", "cycle"):
        keys.append(model)
    return {key: METHOD_NAMES[key] for key in [*keys, "none"]}


def data_sources(data: dict) -> list[str]:
    return [
        k for k, v in data.items() if k not in SCOPES and v.get("source") != "未获取"
    ]


def _fiscal_calendar(data: dict) -> str | None:
    """Provide an explicit fiscal-to-calendar hint when fiscal year-end is not Dec 31."""
    fin = data.get("financials")
    if not isinstance(fin, dict):
        return None
    fy_end = fin.get("date")
    if not isinstance(fy_end, str) or len(fy_end) < 10:
        return None
    month = fy_end[5:7]
    if month == "12":
        return None
    return (
        f"公司财年末为每年 {int(month)} 月（最近年报 {fy_end}，非自然年），"
        "首次提及财年/财季编号（如 FY27Q3）时须括号注明对应公历月份或期末。"
    )


def _compact_refs(refs: dict, *, limit: int = 60) -> dict[str, str]:
    """Strip raw URLs from LLM context to save ~25% input tokens without losing citation IDs."""
    compact = {}
    for ref, link in refs.items():
        if isinstance(link, dict):
            title = (link.get("title") or "").strip()
            compact[ref] = title[:limit] if title else ref
        else:
            compact[ref] = str(link)[:limit]
    return compact


def context_for(step: str, job: dict, data: dict, current: dict) -> dict:
    state = job["steps"][step]
    is_search = current["kind"] == "search"
    depth = current["depth"]

    materials = {
        k: {
            field: v
            for field, v in item.items()
            if field not in ("history", "tables", "recent", "monthly_volume")
        }
        for k, item in data.items()
    }

    # Prune profile.summary aggressively: only plan depth=0 search needs an 800-char overview.
    if "profile" in materials and "summary" in materials["profile"]:
        if step == "plan" and is_search and not depth:
            materials["profile"]["summary"] = materials["profile"]["summary"][:800]
        else:
            materials["profile"].pop("summary", None)

    if step == "review":
        cycle = data["valuation"].get("cycle")
        if cycle:
            materials["valuation"]["cycle"] = {
                k: v
                for k, v in cycle.items()
                if k not in ("charts", "bridge_chart", "inputs")
            }
        for table in data["valuation"]["tables"]:
            if table["title"].startswith("收入增速情景"):
                materials["valuation"]["scenarios"] = table["rows"]
            elif table["title"].startswith(
                (
                    "基准估值",
                    "每股价值敏感性",
                    "滚动盈利",
                    "同业",
                )
            ):
                materials["valuation"][table["title"]] = table["rows"]

    if is_search or depth:
        if step == "review":
            materials["financials"]["rows"] = materials["financials"]["rows"][-1:]
            if depth:
                materials.pop("peers", None)
        elif is_search and depth and "financials" in materials:
            # Follow-up searches focus on one sub-question; keep latest annual + 5 quarters.
            materials["financials"]["rows"] = materials["financials"]["rows"][-1:]
            if "quarters" in materials["financials"]:
                materials["financials"]["quarters"] = materials["financials"][
                    "quarters"
                ][-5:]
            # Drop bulky upstream narrative tables on deep follow-ups.
            for upstream in ("business", "industry", "quality"):
                if upstream in materials:
                    for tbl_key in (
                        "segments",
                        "comparison",
                        "capacity",
                        "balance",
                        "drivers",
                        "cycles",
                    ):
                        materials[upstream].pop(tbl_key, None)

    shared = references(job["steps"], data)
    used = set(re.findall(r"\[([a-z]+:\d+)\]", str(materials)))
    refs = {ref: link for ref, link in shared.items() if ref in used}
    refs.update(references(job["steps"], [step]))

    context = {
        "date": job["start"][:10],
        "symbol": job["symbol"],
        "company": job["name"],
        "question": job["question"],
        "materials": materials,
        "references": _compact_refs(refs, limit=40 if is_search else 60),
    }
    if cal := _fiscal_calendar(data):
        context["fiscal_calendar"] = cal

    topics = data.get("plan", {}).get("topics", [])
    if step == "industry" and "financials" in data:
        context["method_options"] = method_options(data)
    elif step == "quality":
        context["valuation_method"] = method_for(data)
    elif step == "review":
        context["valuation_method"] = data["quality"].get("method") or method_for(data)
    if current.get("topic"):
        context["assignment"] = next(
            t for t in topics if t["title"] == current["topic"]
        )
    if "findings" in (current["fields"] or {}):
        context["topic_sources"] = {
            t["title"]: list(
                dict.fromkeys(
                    ref
                    for turn in state["rounds"]
                    if turn.get("assignment") == t["title"]
                    for ref in turn["citations"]
                )
            )
            for t in topics
            if t["owner"] == step
        }
    if state.get("rounds"):
        notes = [u["notes"] for u in state.get("units", []) if u.get("notes")]
        if is_search:
            # Follow-ups only need the scope of earlier searches, not full essays.
            notes = [n if len(n) <= 600 else n[:600] + "…（节选）" for n in notes]
        elif depth:
            # Splitting output fields alone doesn't reduce an oversized input.
            edge = 1200 // depth
            notes = [
                n if len(n) <= 2 * edge else n[:edge] + "\n（中间已省略）\n" + n[-edge:]
                for n in notes
            ]
        context["notes"] = "\n\n".join(notes)
        context["evidence"] = [
            {"topic": t["topic"], "refs": list(t["citations"])} for t in state["rounds"]
        ]
    if is_search:
        if depth or current.get("dedicated"):
            context["follow_up"] = current["title"]
        context["pending"] = [
            u["title"]
            for u in state.get("units", [])
            if u is not current and u["status"] == "Pending"
        ]
    else:
        context["data_sources"] = data_sources(materials)
    if state.get("draft"):
        context["completed_fields"] = state["draft"]
    if state.get("unresolved"):
        context["unresolved"] = state["unresolved"]
    return context
