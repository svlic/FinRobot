"""Shared report block extraction, sanitization, heatmap, and section helpers."""

import math
import re
from html import escape
from urllib.parse import urlsplit

# XML 1.0 excludes these characters, but permits tabs, CR and LF.
INVALID_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
MOCK_BANNER = "模拟数据 · 仅供测试，不构成投资建议"
CITATION = re.compile(r"(\[\d+\])")


def clean_text(value):
    if isinstance(value, str):
        return INVALID_TEXT.sub("\ufffd", value)
    if isinstance(value, dict):
        return {key: clean_text(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean_text(item) for item in value]
    return value


def _chart_block(chart):
    if not chart or not chart["values"]:
        return None
    series = [chart, *chart.get("series", [])]
    columns = [s["values"] for s in series]
    if not all(math.isfinite(v) for column in columns for v in column):
        raise ValueError("图表数值必须为有限数字")
    kind = chart.get("kind")
    if kind == "candles" and len(columns) != 4:
        raise ValueError("K线需要收盘、开盘、最高和最低价")
    if kind == "waterfall" and (len(columns) != 1 or len(columns[0]) < 2):
        raise ValueError("瀑布图需要期初和期末总额")
    defaults = (
        ["收盘", "开盘", "最高", "最低"]
        if kind == "candles"
        else ["数值"] * len(series)
    )
    rows = [["项目", *(s.get("name", defaults[i]) for i, s in enumerate(series))]]
    for label, *values in zip(chart["labels"], *columns, strict=True):
        rows.append([label, *map(str, values)])
    return {"title": chart["title"], "rows": rows, "kind": kind}, columns


def iter_blocks(section):
    for table in section.get("tables", []):
        if table["rows"]:
            yield table, None
        for chart in [table.get("chart"), *table.get("charts", [])]:
            block = _chart_block(chart)
            if block:
                yield block
    for chart in [section.get("chart"), *section.get("charts", [])]:
        block = _chart_block(chart)
        if block:
            yield block


def heatmap(table):
    if not table.get("heatmap"):
        return {}
    numbers = {}
    for j, row in enumerate(table["rows"][1:], 1):
        for i, cell in enumerate(row[1:], 1):
            try:
                value = float(str(cell).replace(",", "").strip().removesuffix("%"))
            except ValueError:
                continue
            if math.isfinite(value):
                numbers[j, i] = value
    if not numbers:
        return {}
    colors = ["F9C9B9", "FCE4D8", "EDF2F6", "D0EEE6", "99DACA"]
    low, high = min(numbers.values()), max(numbers.values())
    return {
        cell: colors[round(4 * ((value - low) / (high - low))) if high > low else 2]
        for cell, value in numbers.items()
    }


def iter_sections(report):
    for index, section in enumerate(report["sections"], 1):
        kicker = section.get("kicker")
        title = section["title"]
        sources = title == "数据来源" or "数据来源" in (kicker or "")
        topic = index > 1 and (
            index == 2 or sources or kicker or title.startswith("附录")
        )
        yield section, title if kicker else f"{index:02}　{title}", sources, topic


def parse_source_line(line):
    label, _, url = line.rpartition(" · ")
    if label and re.fullmatch(r"https?://[^\s<>\"\\]+", url, re.IGNORECASE):
        try:
            host = urlsplit(url).hostname
        except ValueError:
            host = None
        if host:
            return label + " · ", host, url
    return line, None, None


def first_col_width(block):
    rows = block["rows"]
    cols = len(rows[0])
    if cols == 1:
        return 100
    if block.get("narrative"):
        return 18
    # Reserve space for financial labels without crowding short date columns.
    units = max(sum(1 if c.isascii() else 2 for c in str(row[0])) for row in rows)
    return min(48 if cols <= 3 else 30, max(100 / cols, units + 3))


def cited_html(text):
    return CITATION.sub(r"<sup>\1</sup>", escape(str(text)))
