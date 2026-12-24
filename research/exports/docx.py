"""Word DOCX report renderer."""

from io import BytesIO

from .blocks import (
    CITATION,
    MOCK_BANNER,
    first_col_width,
    heatmap,
    iter_blocks,
    iter_sections,
    parse_source_line,
)
from .charts import plot_chart


def render_docx(report: dict) -> bytes:
    from docx import Document
    from docx.enum.style import WD_STYLE_TYPE
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Mm, Pt, RGBColor

    def write(para, text, size=10, header=False):
        for i, part in enumerate(CITATION.split(text)):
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
        doc.add_paragraph().add_run(MOCK_BANNER).bold = True
    for section, title, sources, topic in iter_sections(report):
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
                parse_source_line(line)
                if report.get("headline")
                else (line, None, None)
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
        for sub in section.get("subsections", []):
            doc.add_heading(sub["title"], level=2)
            for line in sub["text"].splitlines():
                if line.strip():
                    write(doc.add_paragraph(), line)
        for block, columns in iter_blocks(section):
            rows = block["rows"]
            narrative = block.get("narrative")
            fills = heatmap(block)
            if block["title"]:
                doc.add_heading(block["title"], level=2)
            if columns:
                doc.add_picture(BytesIO(plot_chart(block, columns)), width=Mm(174))
                doc.paragraphs[-1].paragraph_format.line_spacing = 1
                if report.get("headline"):
                    continue
            cols = len(rows[0])
            table = doc.add_table(rows=0, cols=cols, style="Light Shading Accent 1")
            table.autofit = False
            first = 174 * first_col_width(block) / 100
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
                    if not j or (j == len(rows) - 1 and block.get("note")):
                        para.paragraph_format.keep_with_next = True
                    fill = fills.get((j, i)) if j else "193A54"
                    if fill:
                        shading = OxmlElement("w:shd")
                        shading.set(qn("w:fill"), fill)
                        cell._tc.get_or_add_tcPr().append(shading)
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
