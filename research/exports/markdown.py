"""Markdown report renderer."""

import re
from html import escape

from .blocks import MOCK_BANNER, iter_blocks


def _md(text: str) -> str:
    text = " ".join(text.splitlines())
    return re.sub(r"([\\`*_{}\[\]|#~$])", r"\\\1", escape(text, quote=False))


def render_markdown(report: dict) -> bytes:
    lines = ["# " + _md(report["title"])]
    if report.get("headline"):
        lines.append(f"**{_md(report['headline'])}**")
    lines.append(_md(report["subtitle"]))
    if report["mock"]:
        lines.append(f"**{MOCK_BANNER}**")
    for section in report["sections"]:
        if section.get("kicker"):
            lines.append(f"**{_md(section['kicker'])}**")
        lines.append("## " + _md(section["title"]))
        lines.extend(_md(line) for line in section["text"].splitlines() if line)
        for sub in section.get("subsections", []):
            lines.append("### " + _md(sub["title"]))
            lines.extend(_md(line) for line in sub["text"].splitlines() if line)
        for block, _ in iter_blocks(section):
            rows = block["rows"]
            if block["title"]:
                lines.append("### " + _md(block["title"]))
            table = ["| " + " | ".join(_md(str(c)) for c in row) + " |" for row in rows]
            align = " :--- |" if block.get("narrative") else " ---: |"
            table.insert(1, "| :--- |" + align * (len(rows[0]) - 1))
            lines.append("\n".join(table))
            if block.get("note"):
                lines.append(f"*{_md(block['note'])}*")
            if block.get("after"):
                lines.append(_md(block["after"]))
    return ("\n\n".join(lines) + "\n").encode()
