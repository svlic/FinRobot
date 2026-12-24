"""Pillow raster chart renderer for HTML, PDF, and DOCX exports."""

import math
from functools import lru_cache
from io import BytesIO
from itertools import accumulate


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


def plot_chart(block, columns) -> bytes:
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
