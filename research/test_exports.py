from base64 import b64decode
from io import BytesIO
from zipfile import ZipFile

import pytest
from docx import Document
from docx.oxml.ns import qn
from PIL import Image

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


@pytest.mark.parametrize("fmt", ["html", "md", "docx", "pdf"])
def test_editorial_report(report, fmt):
    report["headline"] = "盈利承压"
    section = report["sections"][0]
    section["kicker"] = "03 现金流"
    table = section["tables"][0]
    table.update(note="来源：年报", after="估值仍有压力。")
    url = "https://example.org/report?q=1&y=2"
    report["sections"].append(
        {"title": "数据来源", "text": f"年报 · {url}\n风险 · javascript:alert(1)"}
    )
    data = export(report, fmt)
    if fmt == "docx":
        doc = Document(BytesIO(data))
        assert len(doc.tables) == len(doc.inline_shapes) == 1
        assert all(row._tr.xpath("./w:trPr/w:cantSplit") for row in doc.tables[0].rows)
        assert [h.url for p in doc.paragraphs for h in p.hyperlinks] == [url]
        text = "\n".join(p.text for p in doc.paragraphs)
    elif fmt == "pdf":
        reader = pytest.importorskip("pypdf").PdfReader(BytesIO(data))
        assert len(reader.pages) == 2 and len(reader.pages[0].images) == 1
        text = reader.pages[0].extract_text()
    else:
        text = data.decode()
        if fmt == "html":
            assert (
                '<a href="https://example.org/report?q=1&amp;y=2">example.org</a>'
                in text
            )
            assert 'href="javascript:' not in text
            assert "<details><summary>查看图表数据</summary>" in text
    labels = [
        "公司深度研究",
        "盈利承压",
        "数据截止",
        "03 现金流",
        "估值分析",
        "情景分析",
        "来源：年报",
        "估值仍有压力",
    ]
    positions = [text.index(label) for label in labels]
    assert positions == sorted(positions) and "01　估值分析" not in text
    assert ("-13.75" in text) == (fmt in {"html", "md"})


def test_inline_sources_are_superscript_without_changing_the_bibliography(report):
    section = report["sections"][0]
    section["text"] = "增长[13][12]，仍需验证。[6]"
    section["tables"][0]["rows"][1][0] = "基准[6]"
    report["sections"].append({"title": "数据来源", "text": "[6] 程序复算"})
    text = export(report, "html").decode()
    assert "增长<sup>[13]</sup><sup>[12]</sup>" in text
    assert "基准<sup>[6]</sup>" in text and "<sup>[6]</sup> 程序复算" not in text
    assert r"增长\[13\]\[12\]" in export(report, "md").decode()
    doc = Document(BytesIO(export(report, "docx")))
    p = next(p for p in doc.paragraphs if p.text == section["text"])
    assert [r.text for r in p.runs if r.font.superscript] == ["[13]", "[12]", "[6]"]
    assert doc.tables[0].cell(1, 0).paragraphs[0].runs[-1].font.superscript
    assert not doc.paragraphs[-1].runs[0].font.superscript


def test_signed_chart(report):
    html = export(report, "html").decode()
    assert 'class="negative" style="margin-left:0.0000%;width:25.0000%"' in html
    assert "margin-left:25.0000%;width:75.0000%" in html
    report["sections"][0]["chart"]["values"] = [0, 0]
    assert export(report, "html").count(b"width:0.0000%") == 2


def test_embedded_charts_and_source_data(report):
    section = report["sections"][0]
    section["charts"] = [
        {
            "title": "利润率（%）",
            "name": "毛利率",
            "labels": ["2024", "2025", "2026"],
            "values": [12, 20, 18],
            "series": [{"name": "净利率", "values": [-3, 0, 6]}],
        },
        {"title": "月末价格", "labels": ["2026-01-30"], "values": [100]},
    ]
    html = export(report, "html").decode()
    assert html.count('<img src="data:image/png;base64,iVBOR') == 3
    doc = Document(BytesIO(export(report, "docx")))
    assert len(doc.inline_shapes) == 3
    assert doc.tables[2].cell(1, 2).text == "-3"
    md = export(report, "md").decode()
    assert "| 项目 | 毛利率 | 净利率 |" in md
    assert "| 2024 | 12 | -3 |" in md and "| 2026-01-30 | 100 |" in md
    reader = pytest.importorskip("pypdf").PdfReader(BytesIO(export(report, "pdf")))
    assert len({image.name for page in reader.pages for image in page.images}) == 3


@pytest.mark.parametrize("values", [[1], [0, float("inf")], [float("nan"), 2]])
def test_invalid_additional_series(report, values):
    report["sections"][0]["chart"]["series"] = [{"name": "B", "values": values}]
    with pytest.raises(ValueError):
        export(report, "html")


def test_candles_and_waterfall_geometry(report):
    section = report["sections"][0]
    del section["chart"]
    section["charts"] = [
        {
            "title": "日K",
            "kind": "candles",
            "labels": ["05-12", "05-13", "05-14"],
            "values": [16, 12, 14],
            "series": [
                {"values": [12, 16, 14]},
                {"values": [20, 18, 16]},
                {"values": [10, 11, 12]},
            ],
        },
        {
            "title": "现金流",
            "kind": "waterfall",
            "labels": ["期初", "增加", "减少", "期末"],
            "values": [60, 40, -20, 80],
        },
    ]
    md = export(report, "md").decode()
    assert "| 项目 | 收盘 | 开盘 | 最高 | 最低 |" in md
    assert "| 05-12 | 16 | 12 | 20 | 10 |" in md and "| 减少 | -20 |" in md
    html = export(report, "html").decode()
    images = [
        b64decode(s.split('"', 1)[0]) for s in html.split("data:image/png;base64,")[1:]
    ]
    with ZipFile(BytesIO(export(report, "docx"))) as doc:
        assert images == [doc.read(f"word/media/image{i}.png") for i in (1, 2)]
    candles, waterfall = (Image.open(BytesIO(data)) for data in images)

    # Compare ink down the center of a candle (wick) and inside the wider body.
    def ink(image, x):
        return [
            y for y in range(90, image.height - 65) if min(image.getpixel((x, y))) < 100
        ]

    wick, body = ink(candles, 316), ink(candles, 340)
    assert min(wick) < min(body) < max(body) < max(wick)
    assert candles.getpixel((340, 350)) != candles.getpixel((720, 350))
    assert 0 < len(ink(candles, 1140)) < len(body)
    # Both changes float above zero. Their tops meet at the cumulative peak.
    first, gain, loss, last = [ink(waterfall, x) for x in (270, 570, 870, 1170)]
    assert min(gain) == min(loss) < max(loss) == min(last)
    assert min(last) < max(gain) == min(first) < max(first) == max(last)
    reader = pytest.importorskip("pypdf").PdfReader(BytesIO(export(report, "pdf")))
    assert len({image.name for page in reader.pages for image in page.images}) == 2


def test_heatmap_excludes_headers_and_labels(report):
    table = report["sections"][0]["tables"][0]
    table["rows"] = [
        ["折现率", "1", "2"],
        ["100", "-2,000%", "—"],
        ["200", "0%", "1,234.50"],
    ]
    assert '<td style="background:' not in export(report, "html").decode()
    table["heatmap"] = True
    html = export(report, "html").decode()
    assert html.count('<td style="background:') == 3
    assert ">-2,000%</td>" in html and ">0%</td>" in html
    assert "<th>1</th>" in html and "<td>100</td>" in html and "<td>—</td>" in html
    doc = Document(BytesIO(export(report, "docx")))
    cells = doc.tables[0]
    assert not cells.cell(1, 0)._tc.xpath("./w:tcPr/w:shd")
    assert not cells.cell(1, 2)._tc.xpath("./w:tcPr/w:shd")
    fills = {
        cells.cell(i, j)._tc.xpath("./w:tcPr/w:shd")[0].get(qn("w:fill"))
        for i, j in [(1, 1), (2, 1), (2, 2)]
    }
    assert len(fills) == 3 and all(f"background:#{fill}" in html for fill in fills)


def test_untrusted_text(report):
    report["mock"] = False
    report["title"] = "</title><script>alert(1)</script>"
    report["headline"] = "<script>"
    section = report["sections"][0]
    section["kicker"] = "<script>"
    section["tables"][0].update(note="<script>", after="<script>")
    section["text"] = "![x](file:///private)"
    section["tables"][0]["rows"][1][0] = "A|B\nC"
    section["chart"]["labels"][0] = '<img src="file:///private">'
    html = export(report, "html").decode()
    md = export(report, "md").decode()
    for text in (html, md):
        assert "模拟数据" not in text
        assert "<script>" not in text
        assert "<img" not in text.replace('<img src="data:image/png;base64,', "")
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
