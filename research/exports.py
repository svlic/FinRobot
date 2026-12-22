"""Render a structured report without interpreting model output as markup."""

import math
import re
from html import escape
from io import BytesIO

# XML 1.0 excludes these characters, but permits tabs, CR and LF.
_INVALID_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_MOCK = "模拟数据 · 仅供测试，不构成投资建议"
_CSS = """
@page {
  size:A4; margin:20mm 18mm;
  @bottom-left {content:'FinRobot  /  投资研究';color:#65788b;font-size:9pt}
  @bottom-right {content:counter(page) ' / ' counter(pages);color:#65788b;font-size:9pt}
}
body {font:16px/1.85 'Microsoft YaHei','PingFang SC','WenQuanYi Zen Hei',sans-serif;
  margin:0 auto;max-width:860px;color:#24374b;overflow-wrap:anywhere}
header {border-top:5px solid #147969;padding-top:1em;color:#54697b}
strong {color:#a04122}
h1,h2,h3 {line-height:1.4;break-after:avoid;color:#13314c;margin:1.5em 0 .55em}
h1 {font-size:2em;margin-top:.3em}
h2 {font-size:1.35em;border-bottom:1px solid #bfd4db;padding-bottom:.35em}
h3 {font-size:1em;color:#147969}
p {white-space:pre-wrap;orphans:3;widows:3}
table {border-collapse:collapse;width:100%;font-size:.9em;font-variant-numeric:tabular-nums}
th,td {text-align:right;padding:.45em .7em;border-bottom:1px solid #dce6ec}
th {background:#193a54;color:white}
tr {break-inside:avoid}
tr:nth-child(even) {background:#f2f7fa}
th:first-child,td:first-child {text-align:left}
.narrative :is(th,td) {text-align:left;vertical-align:top}
.narrative :is(th,td):first-child {width:18%}
.sources {font-size:.82em;color:#54697b}
.track {width:52%}
.track div {background:#e3edf1}
.track i {display:block;height:.85em;background:#148571}
.track .negative {background:#bd5637}
@media screen {body {padding:4vw}.scroll {overflow-x:auto}th,td {min-width:4em}}
@media print {body {font-size:10.5pt}table {print-color-adjust:exact}
  .cover + section,.sources {break-before:page}}
"""


def _blocks(section):
    for table in section.get("tables", []):
        if table["rows"]:
            yield table["title"], table["rows"], None, table.get("narrative", False)
    chart = section.get("chart")
    if chart and chart["values"]:
        values = chart["values"]
        if not all(math.isfinite(v) for v in values):
            raise ValueError("图表数值必须为有限数字")
        rows = [["项目", "数值"]]
        for label, value in zip(chart["labels"], values, strict=True):
            rows.append([label, str(value)])
        yield chart["title"], rows, values, False


def _bars(values):
    # Normalize first so the span stays finite even for opposite extreme values.
    scale = max(map(abs, values)) or 1
    left = max(0, -min(values) / scale)
    span = (left + max(0, max(values) / scale)) or 1
    for value in values:
        start = (left + min(0, value / scale)) / span
        width = abs(value / scale) / span
        color = ' class="negative"' if value < 0 else ""
        yield (
            f'<td class="track"><div><i{color} style="margin-left:{start:.4%};'
            f'width:{width:.4%}"></i></div></td>'
        )


def _html(report):
    title = escape(report["title"])
    parts = [
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        f"<title>{title}</title><style>{_CSS}</style></head><body><header>",
        f"<strong>{_MOCK}</strong>" if report["mock"] else "",
        f"<h1>{title}</h1><p>{escape(report['subtitle'])}</p></header>",
    ]
    for index, section in enumerate(report["sections"], 1):
        kind = (
            "sources"
            if section["title"] == "数据来源"
            else "cover"
            if index == 1
            else ""
        )
        parts.append(
            f'<section class="{kind}"><h2>{index:02}　{escape(section["title"])}</h2>'
        )
        parts.extend(
            f"<p>{escape(line)}</p>" for line in section["text"].splitlines() if line
        )
        for name, rows, values, narrative in _blocks(section):
            style = ' class="narrative"' if narrative else ""
            parts.append(
                f'<h3>{escape(name)}</h3><div class="scroll"><table{style}><thead><tr>'
            )
            parts.extend(f"<th>{escape(cell)}</th>" for cell in rows[0])
            if values:
                parts.append('<th class="track">相对大小</th>')
                bars = _bars(values)
            parts.append("</tr></thead><tbody>")
            for row in rows[1:]:
                parts.append("<tr>")
                parts.extend(f"<td>{escape(cell)}</td>" for cell in row)
                if values:
                    parts.append(next(bars))
                parts.append("</tr>")
            parts.append("</tbody></table></div>")
        parts.append("</section>")
    return "".join(parts) + "</body></html>"


def _md(text):
    text = " ".join(text.splitlines())
    return re.sub(r"([\\`*_{}\[\]|#~$])", r"\\\1", escape(text, quote=False))


def _markdown(report):
    lines = ["# " + _md(report["title"]), _md(report["subtitle"])]
    if report["mock"]:
        lines.append(f"**{_MOCK}**")
    for section in report["sections"]:
        lines.append("## " + _md(section["title"]))
        lines.extend(_md(line) for line in section["text"].splitlines() if line)
        for name, rows, _, narrative in _blocks(section):
            lines.append("### " + _md(name))
            table = ["| " + " | ".join(map(_md, row)) + " |" for row in rows]
            align = " :--- |" if narrative else " ---: |"
            table.insert(1, "| :--- |" + align * (len(rows[0]) - 1))
            lines.append("\n".join(table))
    return ("\n\n".join(lines) + "\n").encode()


def _docx(report):
    from docx import Document
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Mm, Pt, RGBColor

    doc = Document()
    page = doc.sections[0]
    page.page_width, page.page_height = Mm(210), Mm(297)
    page.left_margin = page.right_margin = Mm(20)
    page.top_margin = page.bottom_margin = Mm(21)
    page.header_distance = page.footer_distance = Mm(10)
    page.header.paragraphs[0].add_run(report["title"]).font.size = Pt(9)
    footer = page.footer.paragraphs[0]
    footer.alignment = 2
    footer.add_run("仅供研究，不构成投资建议　 /　 ").font.size = Pt(9)
    number = OxmlElement("w:fldSimple")
    number.set(qn("w:instr"), "PAGE")
    footer._p.append(number)
    for name, size, color in [
        ("Normal", 11, "24374B"),
        ("Title", 21, "13314C"),
        ("Heading 1", 16, "13314C"),
        ("Heading 2", 12, "147969"),
    ]:
        style = doc.styles[name]
        style.font.name = "Calibri"
        style.font.size = Pt(size)
        style.font.color.rgb = RGBColor.from_string(color)
        fonts = style.element.rPr.rFonts
        fonts.attrib.pop(qn("w:eastAsiaTheme"), None)
        fonts.set(qn("w:eastAsia"), "微软雅黑")
    doc.styles["Normal"].paragraph_format.line_spacing = 1.4
    doc.add_heading(report["title"], level=0)
    doc.add_paragraph(report["subtitle"])
    if report["mock"]:
        doc.add_paragraph().add_run(_MOCK).bold = True
    for index, section in enumerate(report["sections"], 1):
        sources = section["title"] == "数据来源"
        heading = doc.add_heading(f"{index:02}　{section['title']}", level=1)
        if index == 2 or sources:
            heading.paragraph_format.page_break_before = True
        for line in section["text"].splitlines():
            if not line.strip():
                continue
            paragraph = doc.add_paragraph(line)
            if sources:
                paragraph.runs[0].font.size = Pt(8.5)
                paragraph.paragraph_format.line_spacing = 1.1
        for name, rows, _, narrative in _blocks(section):
            doc.add_heading(name, level=2)
            cols = len(rows[0])
            table = doc.add_table(rows=0, cols=cols, style="Light Shading Accent 1")
            if narrative:
                table.autofit = False
                for i, column in enumerate(table.columns):
                    column.width = Mm(32 if not i else 138 / (cols - 1))
            for j, row in enumerate(rows):
                tr = table.add_row()
                props = tr._tr.get_or_add_trPr()
                props.append(OxmlElement("w:cantSplit"))
                if not j:
                    props.append(OxmlElement("w:tblHeader"))
                for i, (cell, value) in enumerate(zip(tr.cells, row, strict=True)):
                    cell.text = value
                    para = cell.paragraphs[0]
                    para.paragraph_format.line_spacing = 1.15
                    para.paragraph_format.space_before = Pt(3)
                    para.paragraph_format.space_after = Pt(3)
                    para.runs[0].font.size = Pt(8 if cols >= 7 else 9.5)
                    if not j:
                        shading = OxmlElement("w:shd")
                        shading.set(qn("w:fill"), "193A54")
                        cell._tc.get_or_add_tcPr().append(shading)
                        para.paragraph_format.keep_with_next = True
                        para.runs[0].font.color.rgb = RGBColor.from_string("FFFFFF")
                    if i and not narrative:
                        para.alignment = 2  # right
    output = BytesIO()
    doc.save(output)
    return output.getvalue()


def _clean_text(value):
    if isinstance(value, str):
        return _INVALID_TEXT.sub("\ufffd", value)
    if isinstance(value, dict):
        return {key: _clean_text(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean_text(item) for item in value]
    return value


def export(report: dict, fmt: str) -> bytes:
    report = _clean_text(report)
    if fmt == "html":
        return _html(report).encode()
    if fmt == "pdf":
        from weasyprint import HTML

        return HTML(string=_html(report)).write_pdf()
    if fmt == "md":
        return _markdown(report)
    if fmt == "docx":
        return _docx(report)
    raise ValueError("不支持的报告格式")
