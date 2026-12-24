"""Render a structured report without interpreting model output as markup."""

import math
import re
from base64 import b64encode
from functools import lru_cache
from html import escape
from io import BytesIO
from itertools import accumulate
from urllib.parse import urlsplit

# XML 1.0 excludes these characters, but permits tabs, CR and LF.
_INVALID_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_MOCK = "模拟数据 · 仅供测试，不构成投资建议"
_CITATION = re.compile(r"(\[\d+\])")
_CSS = """
@page {
  size:A4; margin:18mm 18mm 17mm;
  @top-left {content:string(report);color:#54697b;font-size:8pt}
  @top-right {content:'FBS AI Bot  /  投资研究';color:#3361a9;font-size:8pt}
  @bottom-left {content:'仅供研究，不构成投资建议';color:#65788b;font-size:8pt}
  @bottom-right {content:counter(page) ' / ' counter(pages);color:#65788b;font-size:9pt}
}
body {font:16px/1.85 'Microsoft YaHei','PingFang SC','WenQuanYi Zen Hei',sans-serif;
  margin:0 auto;max-width:860px;color:#24374b;overflow-wrap:anywhere}
header {border-top:5px solid #3361a9;padding-top:1em;color:#54697b}
strong {color:#a04122}
h1,h2,h3 {line-height:1.4;break-after:avoid;color:#13314c;margin:1.5em 0 .55em}
h1 {font-size:2.2em;margin:0;string-set:report content()}
h2 {font-size:1.6em;margin:1em 0 .4em}
h3 {font-size:1.15em;margin:1em 0 .35em}
p {white-space:pre-wrap;orphans:2;widows:2;margin:.5em 0}
.headline,.kicker {font-weight:bold;line-height:1.35;color:#3361a9;break-after:avoid}
.headline {font-size:1.45em;margin:.25em 0}
.kicker {font-size:.95em;margin:1.6em 0 .3em}
.kicker + h2 {margin-top:0}
.note,.sources p {font-size:.82em;color:#5a6e80;line-height:1.45;break-before:avoid}
.sources p {break-before:auto;break-inside:avoid;margin:.3em 0}
a,summary {color:#3361a9;cursor:pointer}
sup {font-size:.7em;color:#607687;line-height:0}
th sup {color:inherit}
table {border-collapse:collapse;width:100%;font-size:.9em;font-variant-numeric:tabular-nums}
th,td {text-align:right;padding:.45em .7em;border-bottom:1px solid #dce6ec}
th {background:#193a54;color:white}
tr {break-inside:avoid}
tr:nth-child(even) {background:#f2f7fa}
th:first-child,td:first-child {text-align:left}
.narrative :is(th,td) {text-align:left;vertical-align:top}
.narrative :is(th,td):first-child {width:18%}
img {display:block;width:100%;margin:0 auto .5em}
.track {width:52%}
.track div {background:#e3edf1}
.track i {display:block;height:.85em;background:#3361a9}
.track .negative {background:#bd5637}
@media screen {body {padding:4vw}.scroll {overflow-x:auto}th,td {min-width:4em}}
@media print {body {font-size:10pt;line-height:1.6}table {print-color-adjust:exact;line-height:1.35}
  th,td {padding:.3em .42em} .dense {font-size:8pt}
  header {padding-top:.65em;border-width:2pt}
  .topic {break-before:page}
  .topic > :first-child {margin-top:0}
  details {display:none}
  img + .scroll :is(th,td) {padding:.18em .7em;line-height:1.65}
}
"""


def _blocks(section):
    for table in section.get("tables", []):
        if table["rows"]:
            yield table, None
    for chart in [section.get("chart"), *section.get("charts", [])]:
        if not chart or not chart["values"]:
            continue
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
        yield {"title": chart["title"], "rows": rows, "kind": kind}, columns


def _heatmap(table):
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


@lru_cache(maxsize=1)
def _chart_font():
    # Pillow ships with WeasyPrint. Prefer the report container's Chinese font.
    from PIL import ImageFont

    for font in (
        "wqy-zenhei.ttc",
        "msyh.ttc",
        "PingFang.ttc",
        "NotoSansCJK-Regular.ttc",
        "DejaVuSans.ttf",
    ):
        try:
            return ImageFont.truetype(font, 32)
        except OSError:
            continue
    return ImageFont.load_default(size=32)


def _plot(block, columns):
    from PIL import Image, ImageDraw

    colors = ["#3361A9", "#C25221", "#2F8F73", "#895094", "#937000", "#397786"]
    rows, kind = block["rows"], block["kind"]
    font = _chart_font()
    labels = [row[0] for row in rows[1:]]
    count = len(labels)
    legend = rows[0][1:] if len(columns) > 1 else []
    bounds = columns
    if kind == "waterfall":
        legend = ["增加", "减少", "总额"]
        totals = list(accumulate(columns[0][:-1], initial=0))
        bounds = [totals, [columns[0][-1]]]
    elif kind == "candles":
        legend = ["收高于开", "收低于开", "平盘"]
    scale = max(abs(v) for column in bounds for v in column) or 1
    low = min(map(min, bounds)) / scale
    high = max(map(max, bounds)) / scale
    if low == high:
        low, high = min(0, low), max(1, high)
    ticks = [low + (high - low) * i / 4 for i in range(5)]
    captions = [
        f"{value:,.0f}" if 100_000 <= abs(value) < 1_000_000_000 else f"{value:,.5g}"
        for value in (tick * scale for tick in ticks)
    ]
    left = max(116, 48 + max(font.getlength(t) for t in captions))
    right = 1320
    top = 56 + 54 * math.ceil(len(legend) / 3) if legend else 40
    bottom = top + 410
    image = Image.new("RGB", (1440, bottom + 88), "white")
    draw = ImageDraw.Draw(image)

    def x(i):
        if kind in ("waterfall", "candles"):
            return left + (right - left) * (i + 0.5) / count
        return left + (right - left) * (i / (count - 1) if count > 1 else 0.5)

    def y(value):
        return bottom - (value - low) / (high - low) * (bottom - top)

    def fit(text, width):
        text = " ".join(text.splitlines())[:100]
        if font.getlength(text) <= width:
            return text
        while text and font.getlength(text + "…") > width:
            text = text[:-1]
        return text + "…"

    for tick, caption in zip(ticks, captions):
        draw.line((left, y(tick), right, y(tick)), "#DCE6EC", 2)
        draw.text((left - 18, y(tick)), caption, "#425D72", font, anchor="rm")
    if low <= 0 <= high:
        draw.line((left, y(0), right, y(0)), "#8397A8", 4)
    spacing = min(214, max(font.getlength(label[:100]) for label in labels)) + 20
    stride = math.ceil(spacing / (x(1) - x(0))) if count > 1 else 1
    for i in reversed(range(count - 1, -1, -stride)):
        draw.text(
            (x(i), bottom + 48), fit(labels[i], 214), "#425D72", font, anchor="mm"
        )
    for j, name in enumerate(legend):
        color = colors[j % len(colors)]
        a, b = 42 + j % 3 * 470, 36 + j // 3 * 54
        draw.line((a, b, a + 50, b), color, 8)
        draw.text((a + 64, b), fit(name, 384), color, font, anchor="lm")
    if kind in ("waterfall", "candles"):
        half = min(84, (right - left) * 0.31 / count)
        for i, value in enumerate(columns[0]):
            center = x(i)
            if kind == "candles":
                start, end = columns[1][i], value
                color = colors[2] if start == end else colors[int(end < start)]
                draw.line(
                    (
                        center,
                        y(columns[2][i] / scale),
                        center,
                        y(columns[3][i] / scale),
                    ),
                    color,
                    4,
                )
            else:
                final = i == count - 1
                start, end = (0, value) if final else (totals[i], totals[i + 1])
                color = colors[2] if i == 0 or final else colors[int(value < 0)]
                if not final:
                    level = y(end / scale)
                    draw.line(
                        (center + half, level, x(i + 1) - half, level), "#8397A8", 3
                    )
            a, b = sorted((y(start / scale), y(end / scale)))
            draw.rectangle((center - half, a, center + half, max(b, a + 3)), color)
    else:
        for j, column in enumerate(columns):
            color = colors[j % len(colors)]
            points = [(x(i), y(v / scale)) for i, v in enumerate(column)]
            draw.line(points, color, 7, joint="curve")
            if count <= 30:
                for a, b in points:
                    draw.ellipse((a - 10, b - 10, a + 10, b + 10), color, "white", 2)
    output = BytesIO()
    image.save(output, "PNG")
    return output.getvalue()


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


def _sections(report):
    for index, section in enumerate(report["sections"], 1):
        kicker = section.get("kicker")
        title = section["title"]
        sources = title == "数据来源" or "数据来源" in (kicker or "")
        topic = index > 1 and (
            index == 2 or sources or kicker or title.startswith("附录")
        )
        yield section, title if kicker else f"{index:02}　{title}", sources, topic


def _source(line):
    label, _, url = line.rpartition(" · ")
    if label and re.fullmatch(r"https?://[^\s<>\"\\]+", url, re.IGNORECASE):
        try:
            host = urlsplit(url).hostname
        except ValueError:
            host = None
        if host:
            return label + " · ", host, url
    return line, None, None


def _first_width(block):
    rows = block["rows"]
    cols = len(rows[0])
    if cols == 1:
        return 100
    if block.get("narrative"):
        return 18
    # Reserve space for financial labels without crowding short date columns.
    units = max(sum(1 if c.isascii() else 2 for c in str(row[0])) for row in rows)
    return min(48 if cols <= 3 else 30, max(100 / cols, units + 3))


def _cited(text):
    return _CITATION.sub(r"<sup>\1</sup>", escape(str(text)))


def _html(report):
    title = escape(report["title"])
    parts = [
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        f"<title>{title}</title><style>{_CSS}</style></head><body><header>",
        f"<strong>{_MOCK}</strong>" if report["mock"] else "",
        f"<h1>{title}</h1>",
    ]
    if report.get("headline"):
        parts.append(f'<p class="headline">{escape(report["headline"])}</p>')
    parts.append(f'<p class="note">{escape(report["subtitle"])}</p></header>')
    for section, title, sources, topic in _sections(report):
        kind = "topic" if topic else ""
        if sources:
            kind += " sources"
        parts.append(f'<section class="{kind}">')
        if section.get("kicker"):
            parts.append(f'<p class="kicker">{escape(section["kicker"])}</p>')
        parts.append(f"<h2>{escape(title)}</h2>")
        for line in section["text"].splitlines():
            if not line.strip():
                continue
            text = escape(line) if sources else _cited(line)
            if sources and report.get("headline"):
                label, host, url = _source(line)
                if url:
                    text = f'{escape(label)}<a href="{escape(url)}">{escape(host)}</a>'
            parts.append(f"<p>{text}</p>")
        for table, columns in _blocks(section):
            name, rows = escape(table["title"]), table["rows"]
            style = "narrative" if table.get("narrative") else ""
            if len(rows[0]) >= 7:
                style += " dense"
            fills = _heatmap(table)
            if name:
                parts.append(f"<h3>{name}</h3>")
            if columns:
                image = b64encode(_plot(table, columns)).decode()
                parts.append(f'<img src="data:image/png;base64,{image}" alt="{name}">')
                if report.get("headline"):
                    parts.append("<details><summary>查看图表数据</summary>")
            parts.append(f'<div class="scroll"><table class="{style}">')
            if not columns:
                parts.append(
                    f'<colgroup><col style="width:{_first_width(table):g}%"></colgroup>'
                )
            parts.append("<thead><tr>")
            parts.extend(f"<th>{_cited(cell)}</th>" for cell in rows[0])
            bars = None
            if columns and len(columns) == 1 and table["kind"] != "waterfall":
                parts.append('<th class="track">相对大小</th>')
                bars = _bars(columns[0])
            parts.append("</tr></thead><tbody>")
            for j, row in enumerate(rows[1:], 1):
                parts.append("<tr>")
                for i, cell in enumerate(row):
                    fill = fills.get((j, i))
                    bg = f' style="background:#{fill}"' if fill else ""
                    parts.append(f"<td{bg}>{_cited(cell)}</td>")
                if bars:
                    parts.append(next(bars))
                parts.append("</tr>")
            parts.append("</tbody></table></div>")
            if columns and report.get("headline"):
                parts.append("</details>")
            if table.get("note"):
                parts.append(f'<p class="note">{_cited(table["note"])}</p>')
            if table.get("after"):
                parts.append(f"<p>{_cited(table['after'])}</p>")
        parts.append("</section>")
    return "".join(parts) + "</body></html>"


def _md(text):
    text = " ".join(text.splitlines())
    return re.sub(r"([\\`*_{}\[\]|#~$])", r"\\\1", escape(text, quote=False))


def _markdown(report):
    lines = ["# " + _md(report["title"])]
    if report.get("headline"):
        lines.append(f"**{_md(report['headline'])}**")
    lines.append(_md(report["subtitle"]))
    if report["mock"]:
        lines.append(f"**{_MOCK}**")
    for section in report["sections"]:
        if section.get("kicker"):
            lines.append(f"**{_md(section['kicker'])}**")
        lines.append("## " + _md(section["title"]))
        lines.extend(_md(line) for line in section["text"].splitlines() if line)
        for block, _ in _blocks(section):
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


def _docx(report):
    from docx import Document
    from docx.enum.style import WD_STYLE_TYPE
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Mm, Pt, RGBColor

    def write(para, text, size=10, header=False):
        for i, part in enumerate(_CITATION.split(text)):
            if not part:
                continue
            run = para.add_run(part)
            run.font.size = Pt(size)
            if header:
                run.font.color.rgb = RGBColor.from_string("FFFFFF")
            if i % 2:
                run.font.superscript = True
                run.font.size = Pt(min(size, 9))
                if not header:
                    run.font.color.rgb = RGBColor.from_string("607687")

    doc = Document()
    page = doc.sections[0]
    page.page_width, page.page_height = Mm(210), Mm(297)
    page.left_margin = page.right_margin = Mm(18)
    page.top_margin = page.bottom_margin = Mm(18)
    page.header_distance = page.footer_distance = Mm(10)
    header = page.header.paragraphs[0].add_run(report["title"])
    header.font.size = Pt(8.5)
    header.font.color.rgb = RGBColor.from_string("5A6E80")
    footer = page.footer.paragraphs[0]
    footer.alignment = 2
    footer.add_run("仅供研究，不构成投资建议　 /　 ").font.size = Pt(9)
    number = OxmlElement("w:fldSimple")
    number.set(qn("w:instr"), "PAGE")
    footer._p.append(number)
    for name in ("Kicker", "Note"):
        doc.styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH).base_style = doc.styles[
            "Normal"
        ]
    for name, size, color, spacing in [
        ("Normal", 10, "1F3A52", 1.35),
        ("Title", 23, "143855", 1.05),
        ("Subtitle", 14, "00857A", 1.1),
        ("Heading 1", 17, "143855", 1.15),
        ("Heading 2", 11.5, "143855", 1.15),
        ("Kicker", 9.5, "00857A", 1.05),
        ("Note", 8, "5A6E80", 1.15),
    ]:
        style = doc.styles[name]
        style.paragraph_format.line_spacing = spacing
        style.paragraph_format.space_before = Pt(8 if name.startswith("Heading") else 0)
        style.paragraph_format.space_after = Pt(3 if name in ("Kicker", "Note") else 5)
        if name not in ("Normal", "Note"):
            style.paragraph_format.keep_with_next = True
            style.font.bold = True
            style.font.italic = False
        style.font.name = "Calibri"
        style.font.size = Pt(size)
        style.font.color.rgb = RGBColor.from_string(color)
        fonts = style.element.rPr.rFonts
        fonts.attrib.pop(qn("w:eastAsiaTheme"), None)
        fonts.set(qn("w:eastAsia"), "微软雅黑")
    doc.add_heading(report["title"], level=0)
    if report.get("headline"):
        doc.add_paragraph(report["headline"], "Subtitle")
    doc.add_paragraph(report["subtitle"], "Note")
    if report["mock"]:
        doc.add_paragraph().add_run(_MOCK).bold = True
    for section, title, sources, topic in _sections(report):
        if section.get("kicker"):
            start = doc.add_paragraph(section["kicker"], "Kicker")
            doc.add_heading(title, level=1).paragraph_format.space_before = Pt(0)
        else:
            start = doc.add_heading(title, level=1)
        if topic:
            start.paragraph_format.page_break_before = True
        for line in section["text"].splitlines():
            if not line.strip():
                continue
            if not sources:
                write(doc.add_paragraph(), line)
                continue
            label, host, url = (
                _source(line) if report.get("headline") else (line, None, None)
            )
            paragraph = doc.add_paragraph(label, "Note")
            paragraph.paragraph_format.keep_together = True
            if url:
                link = OxmlElement("w:hyperlink")
                link.set(
                    qn("r:id"), doc.part.relate_to(url, RT.HYPERLINK, is_external=True)
                )
                run = paragraph.add_run(host)
                run.font.color.rgb = RGBColor.from_string("3361A9")
                run.underline = True
                link.append(run._r)
                paragraph._p.append(link)
        for block, columns in _blocks(section):
            rows = block["rows"]
            narrative = block.get("narrative")
            fills = _heatmap(block)
            if block["title"]:
                doc.add_heading(block["title"], level=2)
            if columns:
                doc.add_picture(BytesIO(_plot(block, columns)), width=Mm(174))
                doc.paragraphs[-1].paragraph_format.line_spacing = 1
                if report.get("headline"):
                    continue
            cols = len(rows[0])
            table = doc.add_table(rows=0, cols=cols, style="Light Shading Accent 1")
            table.autofit = False
            first = 174 * _first_width(block) / 100
            for i, column in enumerate(table.columns):
                column.width = Mm(first if not i else (174 - first) / (cols - 1))
            for j, row in enumerate(rows):
                tr = table.add_row()
                props = tr._tr.get_or_add_trPr()
                props.append(OxmlElement("w:cantSplit"))
                if not j:
                    props.append(OxmlElement("w:tblHeader"))
                for i, (cell, value) in enumerate(zip(tr.cells, row, strict=True)):
                    para = cell.paragraphs[0]
                    para.paragraph_format.line_spacing = 1.15
                    para.paragraph_format.space_before = Pt(2)
                    para.paragraph_format.space_after = Pt(2)
                    write(para, str(value), 8 if cols >= 7 else 9, header=not j)
                    if j == len(rows) - 1 and block.get("note"):
                        para.paragraph_format.keep_with_next = True
                    fill = fills.get((j, i)) if j else "193A54"
                    if fill:
                        shading = OxmlElement("w:shd")
                        shading.set(qn("w:fill"), fill)
                        cell._tc.get_or_add_tcPr().append(shading)
                    if not j:
                        para.paragraph_format.keep_with_next = True
                    if i and not narrative:
                        para.alignment = 2  # right
            if block.get("note"):
                note = doc.add_paragraph(style="Note")
                note.paragraph_format.space_before = Pt(3)
                write(note, block["note"], 8)
            if block.get("after"):
                after = doc.add_paragraph()
                after.paragraph_format.space_before = Pt(4)
                write(after, block["after"])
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
