"""Structured LLM output, citation, and valuation-assumption validation."""

from __future__ import annotations

import json
import re

from pydantic import BaseModel, Field, ValidationError

from ..data import _symbol
from ..valuation import BOUNDS, Cycle, Filing, anchor, disclosed, project
from .context import data_sources, method_for, method_options


class DiscountRates(BaseModel):
    wacc: float = Field(ge=BOUNDS["wacc"][0], le=BOUNDS["wacc"][1])
    terminal_growth: float = Field(
        ge=BOUNDS["terminal_growth"][0], le=BOUNDS["terminal_growth"][1]
    )
    tax_rate: float = Field(ge=BOUNDS["tax_rate"][0], le=BOUNDS["tax_rate"][1])


class Assumptions(DiscountRates):
    growth: float = Field(ge=BOUNDS["growth"][0], le=BOUNDS["growth"][1])
    target_ebitda_margin: float | None = Field(default=None, ge=0.05, le=0.95)
    target_capex_pct: float | None = Field(default=None, ge=0, le=0.6)
    filings: list[Filing] = Field(default_factory=list, max_length=3)


class CycleAssumptions(DiscountRates):
    cycle: Cycle | None


class OutputError(ValueError):
    """Validation feedback safe to show and send back without echoing model output."""

    def __init__(self, message, valid=None):
        super().__init__(message)
        self.valid = valid or {}


def _topics(rows):
    topics = []
    for i, (title, owner, question, metric, basis) in enumerate(rows, 1):
        if owner not in {"business", "industry", "quality"}:
            raise OutputError(f"第{i}行分支须为 business、industry 或 quality")
        if len(title) > 40 or len(question) > 300 or len(metric) > 60:
            raise OutputError(f"第{i}行标题、问题、指标分别限40、300、60字")
        if re.search(r"[\[\]\r\n]", title + question + metric) or not re.search(
            r"\[plan:\d+\]", basis
        ):
            raise OutputError(f"第{i}行仅在最后一列引用 [plan:编号]，其余列用单行文本")
        if any(
            t["title"] == title or t["metric"] == metric or t["question"] == question
            for t in topics
        ):
            raise OutputError(f"第{i}行与前文的标题、问题或指标重复")
        topics.append(
            {
                "title": title,
                "owner": owner,
                "question": question,
                "metric": metric,
                "basis": basis,
            }
        )
    return topics


def _cell(text, allowed, where):
    if not isinstance(text, str) or not text.strip():
        raise OutputError(f"{where}须为非空字符串")
    if re.search(r"[\ud800-\udfff]", text):
        raise OutputError(f"{where}含无效字符，请重新输出文本")
    if re.search(r"https?://", text, re.IGNORECASE):
        raise OutputError(f"{where}含网址，请改用来源编号")

    def normalize(match):
        if len(match[0]) == 1:
            raise OutputError(f"{where}的引用括号不配对")
        group = match[0][1:-1].strip()
        keys = [
            re.sub(r"\s*[:：]\s*", ":", k.strip())
            for k in re.split(r"[,，、;；]", group)
        ]
        if not allowed.issuperset(keys):
            raise OutputError(f"{where}含未知引用，请使用本次提供的网页编号或数据来源")
        return "".join(f"[{key}]" for key in keys)

    return re.sub(
        r"\[[^\[\]]*\]|［[^［］]*］|【\s*[a-zA-Z0-9][^【】]*】|[\[\]［］]",
        normalize,
        text.strip(),
    )


def _field(field, spec, value, data, refs, topic_sources, *, allowed=None):
    allowed = (
        allowed if allowed is not None else (refs.keys() | set(data_sources(data)))
    )
    if not isinstance(spec, list):
        if isinstance(value, list) and all(
            isinstance(p, str) and p.strip() for p in value
        ):
            value = "\n".join(value)
        text = _cell(value, allowed, "正文")
        limit = 150 if field == "abstract" else 450
        if field != "basis" and len(re.sub(r"\[[^]]+\]|\s", "", text)) > limit:
            raise OutputError(
                f"正文过长，请保留判断、关键数据与反证，压缩至{limit}字内"
            )
        if not re.search(r"\[[^\]]+\]", text):
            raise OutputError("正文缺少引用，请在论据旁标注来源编号")
        return text

    minimum, maximum = {
        "topics": (1, 3),
        "comparables": (0, 3),
        "calendar": (4, 4),
        "strategy": (3, 5),
        "checkpoints": (2, 8),
    }.get(field, (0, 8))
    if not isinstance(value, list) or not minimum <= len(value) <= maximum:
        raise OutputError(f"须为{minimum}至{maximum}行的二维数组")
    rows = []
    for i, row in enumerate(value, 1):
        if isinstance(row, dict):
            keys = (
                ("title", "owner", "question", "metric", "basis")
                if field == "topics" and "title" in row
                else spec
            )
            if row.keys() == set(keys):
                row = [row[k] for k in keys]
        if not isinstance(row, list) or len(row) != len(spec):
            raise OutputError(f"第{i}行须为{len(spec)}列的数组")
        row = [_cell(cell, allowed, f"第{i}行第{j}列") for j, cell in enumerate(row, 1)]
        if field == "strategy" and any(
            len(re.sub(r"\[[^]]+\]", "", cell)) > 60 for cell in row
        ):
            raise OutputError(f"第{i}行策略每格限60字")
        citations = set(re.findall(r"\[([^\]]+)\]", " ".join(row)))
        if not citations:
            raise OutputError(f"第{i}行缺少引用，请在论据旁标注来源编号")
        if field == "brokers" and not citations.intersection(refs):
            raise OutputError(f"第{i}行须引用该机构的网页依据")
        if field == "balance" and (
            not citations.intersection(refs)
            or not all(
                re.fullmatch(r"[+-]?\d{1,4}(?:\.\d+)?%", v) and float(v[:-1]) >= -100
                for v in row[1:3]
            )
        ):
            raise OutputError("供需增速须为百分数字符串并有网页来源，不能匹配返回[]")
        if field == "findings":
            evidence = re.findall(r"\[([^\]]+)\]", row[2])
            if not set(evidence).intersection(topic_sources.get(row[0], [])):
                raise OutputError(
                    f"第{i}行须照录 topic_sources 标题，第三列引用对应编号"
                )
        rows.append(row)
    if field == "topics":
        return _topics(rows)
    if field == "calendar" and [r[0] for r in rows] != ["Q+1", "Q+2", "Q+3", "Q+4"]:
        raise OutputError("首列须依次为Q+1至Q+4")
    if (
        field == "cycles"
        and method_for(data) == "cycle"
        and len({r[0] for r in rows}) < 3
    ):
        raise OutputError("分别列前两轮及本轮，缺口须说明")
    if field == "findings" and (
        len(rows) != len(topic_sources) or {r[0] for r in rows} != topic_sources.keys()
    ):
        raise OutputError("每个 topic_sources 标题须原样填写一行，无专题时返回空数组")
    if field == "checkpoints":
        required = {t["metric"] for t in data.get("plan", {}).get("topics", [])}
        metrics = {r[0] for r in rows}
        if len(metrics) != len(rows) or not required <= metrics:
            raise OutputError("第一列须原样覆盖所有专题指标且不重复")
    return rows


def validate(step, raw, data, refs, fields, topic_sources=None, *, completed=None):
    raw = raw.strip().removeprefix("\ufeff").strip()
    if raw.startswith("```") and raw.endswith("```"):
        raw = re.sub(r"^```(?:json)?", "", raw[:-3], flags=re.IGNORECASE)
    try:
        values = json.loads(raw)
    except (ValueError, RecursionError):
        raise OutputError("JSON 格式错误，请返回一个完整对象，不附解释") from None
    if not isinstance(values, dict):
        raise OutputError("JSON 顶层须为对象，键名照抄职责")

    allowed = refs.keys() | set(data_sources(data))
    result, errors = {}, []
    for field, spec in fields.items():
        try:
            if field not in values:
                raise OutputError("缺少此键")
            value = _field(
                field,
                spec,
                values[field],
                data,
                refs,
                topic_sources or {},
                allowed=allowed,
            )
            if field == "topics":
                if "comparables" in values:
                    peers = {}
                    candidates = data.get("profile", {}).get("peers")
                    for ticker, basis in _field(
                        "comparables",
                        ["代码", "依据"],
                        values["comparables"],
                        data,
                        refs,
                        {},
                        allowed=allowed,
                    ):
                        try:
                            code = _symbol(ticker)
                        except ValueError as exc:
                            raise OutputError("同业股票代码格式错误") from exc
                        if (
                            code in peers
                            or (candidates and code not in candidates)
                            or not re.search(r"\[plan:\d+\]", basis)
                        ):
                            raise OutputError(
                                "同业须来自候选清单，代码唯一且有 [plan:编号] 依据"
                            )
                        peers[code] = basis
                    result["comparables"] = peers
                if values.get("cyclical") is True:
                    result["cyclical"] = True
            if step == "industry" and field == "competition" and "financials" in data:
                selected = values.get("method")
                options = method_options(data)
                if not isinstance(selected, str) or selected not in options:
                    raise OutputError(f"method 须从 {', '.join(options)} 中选一个")
                rationale = None
                if values.get("method_rationale") is not None:
                    rationale = _field(
                        "method_rationale",
                        "选法依据",
                        values["method_rationale"],
                        data,
                        refs,
                        {},
                        allowed=allowed,
                    )
                    if not re.search(r"\[industry:\d+\]", rationale):
                        raise OutputError("选法依据须引用本节点网页 [industry:编号]")
                    result["method_rationale"] = rationale
                elif not re.search(r"\[industry:\d+\]", value):
                    raise OutputError("选法依据须引用本节点网页 [industry:编号]")
                result["method"] = selected
            if step == "quality" and field == "forecast":
                planned = method_for(data)
                selected = values.get("method", planned)
                if selected not in (planned, "none"):
                    raise OutputError(f"method 只允许 {planned} 或 none")
                assumptions = None
                model = {"dcf": Assumptions, "cycle": CycleAssumptions}.get(selected)
                if model:
                    parsed = model.model_validate(values.get("assumptions"))
                    assumptions = parsed.model_dump(exclude_unset=True)
                    if selected == "dcf" and parsed.filings:
                        fin = data["financials"]
                        row = fin["rows"][-1]
                        sources = {f"[{key}]" for key in refs}
                        for filing in parsed.filings:
                            if (
                                filing.source not in sources
                                or filing.year <= row["year"]
                            ):
                                raise OutputError("须引用年报后的单季报表网页编号")
                        try:
                            disclosed(fin.get("quarters", []), parsed.filings)
                        except ValueError as exc:
                            raise OutputError(str(exc)) from exc
                    c = assumptions.get("cycle")
                    if c:
                        c["basis"] = _field(
                            "basis", "依据", c["basis"], data, refs, {}, allowed=allowed
                        )
                        if len(c["basis"]) > 1200:
                            raise OutputError("cycle.basis 超过 1200 字上限")
                        model_cycle = parsed.cycle
                        if not model_cycle.outlook:
                            raise OutputError("缺少 outlook 正常年与情景假设")
                        fin = data["financials"]
                        row = fin["rows"][-1]
                        sources = {f"[{key}]" for key in refs}
                        if (
                            model_cycle.guidance
                            and model_cycle.guidance.source not in sources
                        ):
                            raise OutputError("下季指引缺少有效网页编号")
                        for filing in model_cycle.filings:
                            if (
                                filing.source not in sources
                                or filing.year <= row["year"]
                            ):
                                raise OutputError("须引用年报后的单季报表网页编号")
                        o = model_cycle.outlook
                        try:
                            quarters = disclosed(
                                fin.get("quarters", []), model_cycle.filings
                            )
                            actual = anchor(
                                row, quarters, data.get("prices", {}).get("date")
                            )
                            if model_cycle.reserve > (actual or row)["cash"]:
                                raise ValueError("reserve 须为估值起点现金的一部分")
                            for scenario, shock in [
                                (o.bear, -model_cycle.downside),
                                (o.base, 0),
                                (o.bull, model_cycle.upside),
                            ]:
                                project(
                                    row,
                                    assumptions,
                                    model_cycle,
                                    None,
                                    shock,
                                    actual=actual,
                                    scenario=scenario,
                                )
                        except ValueError as exc:
                            raise OutputError(str(exc)) from exc
                        for p in c["products"]:
                            p["name"] = _cell(p["name"], set(), "产品名称")
                result.update(method=selected, assumptions=assumptions)
            result[field] = value
        except ValidationError as exc:
            errors.append(
                "assumptions 格式错误："
                + "；".join(f"{e['loc']} {e['msg']}" for e in exc.errors()[:4])
            )
        except OutputError as exc:
            errors.append(f"{field} 格式错误：{exc}")

    # Only validated fields can satisfy the node's web evidence requirement.
    if any(result.values()) and not re.search(
        rf"\[{step}:\d+\]", json.dumps([completed, result])
    ):
        # Optional tables may come back empty. Leave a required field for the citation.
        required = [
            k
            for k, spec in fields.items()
            if isinstance(spec, str) or k in ("topics", "strategy", "checkpoints")
        ]
        if required:
            target = next((k for k in required if k not in result), required[0])
            result.pop(target, None)
            if target == "forecast":
                result.pop("assumptions", None)
        else:
            result.clear()
        errors.append(f"缺少本节点的网页引用，请使用 [{step}:编号]")
    if errors:
        raise OutputError("；".join(errors), result)
    return result
