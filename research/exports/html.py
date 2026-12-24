"""HTML and PDF (WeasyPrint) report renderer."""

from base64 import b64encode
from html import escape

from .blocks import (
    MOCK_BANNER,
    cited_html,
    first_col_width,
    heatmap,
    iter_blocks,
    iter_sections,
    parse_source_line,
)
from .charts import plot_chart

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


def render_html(report: dict) -> str:
    title = escape(report["title"])
    parts = [
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        f"<title>{title}</title><style>{_CSS}</style></head><body><header>",
        f"<strong>{MOCK_BANNER}</strong>" if report["mock"] else "",
        f"<h1>{title}</h1>",
    ]
    if report.get("headline"):
        parts.append(f'<p class="headline">{escape(report["headline"])}</p>')
    parts.append(f'<p class="note">{escape(report["subtitle"])}</p></header>')
    for section, sec_title, sources, topic in iter_sections(report):
        kind = "topic" if topic else ""
        if sources:
            kind += " sources"
        parts.append(f'<section class="{kind}">')
        if section.get("kicker"):
            parts.append(f'<p class="kicker">{escape(section["kicker"])}</p>')
        parts.append(f"<h2>{escape(sec_title)}</h2>")
        for line in section["text"].splitlines():
            if not line.strip():
                continue
            text = escape(line) if sources else cited_html(line)
            if sources and report.get("headline"):
                label, host, url = parse_source_line(line)
                if url:
                    text = f'{escape(label)}<a href="{escape(url)}">{escape(host)}</a>'
            parts.append(f"<p>{text}</p>")
        for sub in section.get("subsections", []):
            parts.append(f"<h3>{cited_html(sub['title'])}</h3>")
            for line in sub["text"].splitlines():
                if line.strip():
                    parts.append(f"<p>{cited_html(line)}</p>")
        for table, columns in iter_blocks(section):
            name, rows = escape(table["title"]), table["rows"]
            style = "narrative" if table.get("narrative") else ""
            if len(rows[0]) >= 7:
                style += " dense"
            fills = heatmap(table)
            if name:
                parts.append(f"<h3>{name}</h3>")
            if columns:
                image = b64encode(plot_chart(table, columns)).decode()
                parts.append(f'<img src="data:image/png;base64,{image}" alt="{name}">')
                if report.get("headline"):
                    parts.append("<details><summary>查看图表数据</summary>")
            parts.append(f'<div class="scroll"><table class="{style}">')
            if not columns:
                parts.append(
                    f'<colgroup><col style="width:{first_col_width(table):g}%"></colgroup>'
                )
            parts.append("<thead><tr>")
            parts.extend(f"<th>{cited_html(cell)}</th>" for cell in rows[0])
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
                    parts.append(f"<td{bg}>{cited_html(cell)}</td>")
                if bars:
                    parts.append(next(bars))
                parts.append("</tr>")
            parts.append("</tbody></table></div>")
            if columns and report.get("headline"):
                parts.append("</details>")
            if table.get("note"):
                parts.append(f'<p class="note">{cited_html(table["note"])}</p>')
            if table.get("after"):
                parts.append(f"<p>{cited_html(table['after'])}</p>")
        parts.append("</section>")
    return "".join(parts) + "</body></html>"


def render_pdf(report: dict) -> bytes:
    from weasyprint import HTML

    return HTML(string=render_html(report)).write_pdf()
