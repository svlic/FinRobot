from io import BytesIO

import pytest
from docx import Document

from research.exports import export


@pytest.fixture
def report():
    return {
        "title": "公司深度研究",
        "subtitle": "数据截止 2026-01-15",
        "mock": True,
        "sections": [
            {
                "title": "估值分析",
                "text": "谨慎观察，折现率为 8.25% 。",
                "tables": [
                    {
                        "title": "情景分析",
                        "rows": [["情景", "估值"], ["基准", "1,234.50"]],
                    }
                ],
                "chart": {
                    "title": "现金流",
                    "labels": ["去年", "今年"],
                    "values": [-13.75, 41.25],
                },
            }
        ],
    }


@pytest.mark.parametrize("fmt", ["html", "md", "docx", "pdf"])
def test_report_content(report, fmt):
    data = export(report, fmt)
    if fmt == "docx":
        doc = Document(BytesIO(data))
        assert len(doc.tables) == 2
        text = "\n".join(p.text for p in doc.paragraphs)
        text += "\n".join(c.text for t in doc.tables for r in t.rows for c in r.cells)
    elif fmt == "pdf":
        assert data.startswith(b"%PDF-") and data.rstrip().endswith(b"%%EOF")
        reader = pytest.importorskip("pypdf").PdfReader(BytesIO(data))
        text = "\n".join(page.extract_text() for page in reader.pages)
    else:
        text = data.decode()
    for fragment in (
        "模拟数据",
        "2026-01-15",
        "谨慎观察",
        "8.25%",
        "1,234.50",
        "现金流",
        "-13.75",
        "41.25",
    ):
        assert fragment in text


def test_signed_chart(report):
    html = export(report, "html").decode()
    assert 'class="negative" style="margin-left:0.0000%;width:25.0000%"' in html
    assert "margin-left:25.0000%;width:75.0000%" in html
    report["sections"][0]["chart"]["values"] = [0, 0]
    assert export(report, "html").count(b"width:0.0000%") == 2


def test_untrusted_text(report):
    report["mock"] = False
    report["title"] = "</title><script>alert(1)</script>"
    section = report["sections"][0]
    section["text"] = "![x](file:///private)"
    section["tables"][0]["rows"][1][0] = "A|B\nC"
    section["chart"]["labels"][0] = '<img src="file:///private">'
    html = export(report, "html").decode()
    md = export(report, "md").decode()
    for text in (html, md):
        assert "模拟数据" not in text
        assert "<script>" not in text and "<img" not in text
        assert "&lt;img" in text
    assert r"!\[x\]" in md and r"A\|B C" in md
    doc = Document(BytesIO(export(report, "docx")))
    assert doc.paragraphs[0].text == report["title"]


@pytest.mark.parametrize("fmt", ["html", "md", "docx", "pdf"])
def test_invalid_text_characters_do_not_break_exports(report, fmt):
    report["title"] = "研\x00究📊"
    report["subtitle"] += "\x01"
    section = report["sections"][0]
    section["title"] += "\x1f"
    section["text"] = "风险\t提示\n第\ud800二段"
    table = section["tables"][0]
    table["title"] += "\uffff"
    table["rows"][1][0] = "基\x0b准"
    section["chart"]["title"] += "\ufffe"
    section["chart"]["labels"][0] = "去\x08年"

    data = export(report, fmt)
    assert report["title"] == "研\x00究📊"
    if fmt == "docx":
        doc = Document(BytesIO(data))
        assert doc.sections[0].header.paragraphs[0].text == "研�究📊"
        assert doc.paragraphs[0].text == "研�究📊"
        assert "风险\t提示\n第�二段" in "\n".join(p.text for p in doc.paragraphs)
        assert doc.tables[0].cell(1, 0).text == "基�准"
        assert doc.tables[1].cell(1, 0).text == "去�年"
    elif fmt == "pdf":
        assert data.startswith(b"%PDF-") and data.rstrip().endswith(b"%%EOF")
    else:
        text = data.decode()
        assert all(part in text for part in ("研�究📊", "第�二段", "基�准", "去�年"))


def test_reject_unknown_format(report):
    with pytest.raises(ValueError):
        export(report, "exe")
