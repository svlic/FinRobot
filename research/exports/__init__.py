"""Render a structured report without interpreting model output as markup."""

from .blocks import clean_text
from .docx import render_docx
from .html import render_html, render_pdf
from .markdown import render_markdown


def export(report: dict, fmt: str) -> bytes:
    cleaned = clean_text(report)
    if fmt == "html":
        return render_html(cleaned).encode()
    if fmt == "pdf":
        return render_pdf(cleaned)
    if fmt == "md":
        return render_markdown(cleaned)
    if fmt == "docx":
        return render_docx(cleaned)
    raise ValueError("不支持的报告格式")


__all__ = ["export"]
