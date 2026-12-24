"""80mm POS receipt renderer (576px 1-bit Pillow bitmap + ESC/POS plain text fallback)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import math
import re
from typing import TYPE_CHECKING, Any, Optional

from PIL import Image, ImageDraw

from src.models import (
    CalendarEvent,
    DitherMethod,
    HourlyTempPoint,
    ReceiptDesignConfig,
    TaskItem,
    WeatherData,
)
from src.rendering.fonts import get_font, text_size, wrap_text
from src.rendering.image_processing import convert_to_thermal_bw
from src.rendering.maze_renderer import MazeOptions, parse_maze_options, render_maze_image
from src.rendering.table_renderer import (
    ParsedTable,
    format_table_plain_text,
    is_table_pipe_line,
    parse_markdown_table,
    parse_table_options,
    render_table_image,
)

if TYPE_CHECKING:
    from src.services.command_templates import TemplateRenderContext

BLACK = 0
WHITE = 255
PLAIN_TEXT_COLS = 42  # Epson TM-T88IV Font A printable width (42 chars/line)
_TABLE_DIRECTIVE_RE = re.compile(r"^\{\{\s*table(?:\s+(.*?))?\s*\}\}$", re.IGNORECASE)
_MAZE_DIRECTIVE_RE = re.compile(r"^\{\{\s*maze(?:\s+(.*?))?\s*\}\}$", re.IGNORECASE)


def _resolve_hourly_points(weather: WeatherData) -> list[HourlyTempPoint]:
    """Return sorted 24-hour temperature points for today, with a diurnal fallback."""
    pts = sorted(weather.hourly_today, key=lambda p: p.hour)
    if len(pts) >= 2:
        return pts
    if weather.forecast:
        lo = weather.forecast[0].temp_min
        hi = weather.forecast[0].temp_max
    else:
        lo = weather.temperature - 3.0
        hi = weather.temperature + 3.0
    return [
        HourlyTempPoint(
            hour=hr,
            temp=round((lo + hi) / 2.0 + ((hi - lo) / 2.0) * math.sin((hr - 9.0) * math.pi / 12.0), 1),
        )
        for hr in range(24)
    ]


def _format_plain_hourly_summary(weather: WeatherData) -> list[str]:
    """Compact plain-text temperature progression for ESC/POS text-mode fallback."""
    pts = _resolve_hourly_points(weather)
    by_hr = {p.hour: p.temp for p in pts}
    samples = []
    for hr in (0, 6, 12, 18, 23):
        if hr in by_hr:
            samples.append(f"{hr:02d}h:{round(by_hr[hr])}°")
    if not samples:
        return []
    return ["Today: " + "  ".join(samples)]


def _draw_receipt_temp_graph(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    weather: WeatherData,
    now: datetime,
    font_scale: float = 1.0,
    title: str = "TODAY'S TEMPERATURE",
) -> None:
    """Draw a crisp 1-bit monochrome 24-hour temperature graph tailored for 80mm thermal paper."""
    pts = _resolve_hourly_points(weather)
    temps = [p.temp for p in pts]
    raw_min, raw_max = min(temps), max(temps)
    span = max(4.0, raw_max - raw_min)
    y_min = math.floor(raw_min - span * 0.15)
    y_max = math.ceil(raw_max + span * 0.22)
    if y_max - y_min < 4:
        y_max = y_min + 4
    if (y_max - y_min) % 2 != 0:
        y_max += 1
    y_mid = (y_min + y_max) // 2

    hdr_font = get_font(max(13, int(14 * font_scale)), bold=True)
    axis_font = get_font(max(13, int(14 * font_scale)), bold=False)
    callout_font = get_font(max(13, int(13 * font_scale)), bold=True)

    # Outer rounded frame
    draw.rounded_rectangle((x0, y0, x1, y1), radius=12, fill=WHITE, outline=BLACK, width=2)

    # Top header row inside graph card
    hdr_y = y0 + 9
    title_txt = title or "TODAY'S TEMPERATURE"
    tbbox = draw.textbbox((0, 0), title_txt, font=hdr_font)
    draw.text((x0 + 12, hdr_y - tbbox[1]), title_txt, fill=BLACK, font=hdr_font)

    range_txt = f"L {round(raw_min)}° / H {round(raw_max)}°{weather.unit}"
    rbbox = draw.textbbox((0, 0), range_txt, font=hdr_font)
    rw = rbbox[2] - rbbox[0]
    draw.text((x1 - 12 - rw - rbbox[0], hdr_y - rbbox[1]), range_txt, fill=BLACK, font=hdr_font)

    hdr_h = max(tbbox[3] - tbbox[1], rbbox[3] - rbbox[1])
    sep_y = hdr_y + hdr_h + 7
    for dx in range(x0 + 10, x1 - 10, 8):
        draw.line((dx, sep_y, min(dx + 3, x1 - 10), sep_y), fill=BLACK, width=1)

    # Compute dynamic left margin from Y-axis label widths
    y_ticks = (y_max, y_mid, y_min)
    max_ylbl_w = max(text_size(draw, f"{v}°", axis_font)[0] for v in y_ticks)
    axis_h = text_size(draw, "00:00", axis_font)[1]

    plot_x0 = x0 + max(46, max_ylbl_w + 18)
    plot_x1 = x1 - 16
    plot_y0 = sep_y + 18
    plot_y1 = y1 - axis_h - 17
    plot_w = max(1, plot_x1 - plot_x0)
    plot_h = max(1, plot_y1 - plot_y0)

    def map_x(hour_f: float) -> float:
        return plot_x0 + (max(0.0, min(23.0, hour_f)) / 23.0) * plot_w

    def map_y(temp_f: float) -> float:
        frac = (temp_f - y_min) / float(y_max - y_min)
        return plot_y1 - max(0.0, min(1.0, frac)) * plot_h

    coords = [(map_x(float(p.hour)), map_y(p.temp)) for p in pts]

    # Airy staggered 1-bit stipple fill under the curve (clean light-gray tone on thermal paper)
    if len(coords) >= 2:
        mask_w = plot_w + 1
        mask_h = plot_h + 1
        area_mask = Image.new("1", (mask_w, mask_h), 0)
        mask_draw = ImageDraw.Draw(area_mask)
        rel_poly = (
            [(round(coords[0][0] - plot_x0), plot_h)]
            + [(round(px - plot_x0), round(py - plot_y0)) for px, py in coords]
            + [(round(coords[-1][0] - plot_x0), plot_h)]
        )
        mask_draw.polygon(rel_poly, fill=1)

        stipple = Image.new("L", (mask_w, mask_h), WHITE)
        tile = Image.new("L", (6, 6), WHITE)
        tile.putpixel((0, 0), BLACK)
        tile.putpixel((3, 3), BLACK)
        for ty in range(0, mask_h, 6):
            for tx in range(0, mask_w, 6):
                stipple.paste(tile, (tx, ty))
        canvas.paste(stipple, (plot_x0, plot_y0), area_mask)

    # Horizontal dotted reference lines & Y-axis labels
    for val in y_ticks:
        gy = round(map_y(float(val)))
        if val != y_min:
            for dx in range(plot_x0, plot_x1, 8):
                draw.line((dx, gy, min(dx + 2, plot_x1), gy), fill=BLACK, width=1)
        lbl = f"{val}°"
        lbbox = draw.textbbox((0, 0), lbl, font=axis_font)
        lw = lbbox[2] - lbbox[0]
        lh = lbbox[3] - lbbox[1]
        draw.text((plot_x0 - 8 - lw - lbbox[0], round(gy - lh / 2 - lbbox[1])), lbl, fill=BLACK, font=axis_font)

    # Solid X-axis baseline
    draw.line((plot_x0, plot_y1, plot_x1, plot_y1), fill=BLACK, width=2)

    # Minor 3-hour ticks & major hour labels
    major_hours = (0, 6, 12, 18, 23)
    for hr in (0, 3, 6, 9, 12, 15, 18, 21, 23):
        tx = round(map_x(float(hr)))
        tick_len = 5 if hr in major_hours else 3
        draw.line((tx, plot_y1, tx, plot_y1 + tick_len), fill=BLACK, width=1)
        if hr in major_hours:
            lbl = f"{hr:02d}:00"
            lbbox = draw.textbbox((0, 0), lbl, font=axis_font)
            lw = lbbox[2] - lbbox[0]
            lx = round(tx - lw / 2)
            lx = max(plot_x0, min(plot_x1 - lw, lx))
            draw.text((lx - lbbox[0], plot_y1 + 8 - lbbox[1]), lbl, fill=BLACK, font=axis_font)

    # Bold temperature curve
    if len(coords) >= 2:
        int_coords = [(round(px), round(py)) for px, py in coords]
        draw.line(int_coords, fill=BLACK, width=4, joint="curve")

    # Current-time marker & callout pill
    cur_hr = max(0.0, min(23.0, now.hour + now.minute / 60.0))
    hr_map = {p.hour: p.temp for p in pts}
    h_lo = max(0, min(23, int(math.floor(cur_hr))))
    h_hi = max(0, min(23, int(math.ceil(cur_hr))))
    t_lo = hr_map.get(h_lo, weather.temperature)
    t_hi = hr_map.get(h_hi, t_lo)
    cur_t = t_lo + (t_hi - t_lo) * (cur_hr - h_lo)
    nx = round(map_x(cur_hr))
    ny = round(map_y(cur_t))

    # Dashed vertical guide from curve down to baseline
    for yy in range(ny + 8, plot_y1, 7):
        draw.line((nx, yy, nx, min(plot_y1, yy + 3)), fill=BLACK, width=2)

    # Crisp bullseye dot on curve with white clearance ring
    draw.ellipse((nx - 7, ny - 7, nx + 7, ny + 7), fill=WHITE)
    draw.ellipse((nx - 5, ny - 5, nx + 5, ny + 5), fill=BLACK)
    draw.ellipse((nx - 2, ny - 2, nx + 2, ny + 2), fill=WHITE)

    # Floating current-temperature pill (auto-placed above or below dot)
    now_lbl = f"{round(weather.temperature)}°"
    nbbox = draw.textbbox((0, 0), now_lbl, font=callout_font)
    nw = nbbox[2] - nbbox[0]
    nh = nbbox[3] - nbbox[1]
    pill_w = max(36, nw + 14)
    pill_h = max(20, nh + 8)
    px0 = max(plot_x0 + 2, min(plot_x1 - pill_w - 2, nx - pill_w // 2))
    py0 = ny - pill_h - 10
    if py0 < sep_y + 4:
        py0 = min(plot_y1 - pill_h - 2, ny + 10)
    # White halo around pill so it never merges with curve or stipple
    draw.rounded_rectangle((px0 - 2, py0 - 2, px0 + pill_w + 2, py0 + pill_h + 2), radius=10, fill=WHITE)
    draw.rounded_rectangle((px0, py0, px0 + pill_w, py0 + pill_h), radius=9, fill=BLACK)
    draw.text(
        (round(px0 + (pill_w - nw) / 2 - nbbox[0]), round(py0 + (pill_h - nh) / 2 - nbbox[1])),
        now_lbl,
        fill=WHITE,
        font=callout_font,
    )


@dataclass
class RenderedReceipt:
    image: Image.Image  # 1-bit monochrome image ready for TM-T88IV raster print & preview
    plain_text: str     # Plain-text ESC/POS fallback
    escpos_ops: list[tuple[Any, ...]] = field(default_factory=list)  # Structured native ESC/POS ops


def _draw_checkbox_glyph(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    size: int,
    checked: bool,
    style: str,
) -> None:
    if style == "circle":
        draw.ellipse((x, y, x + size, y + size), outline=BLACK, width=2)
        if checked:
            draw.ellipse((x + 5, y + 5, x + size - 5, y + size - 5), fill=BLACK)
    elif style == "brackets":
        bf = get_font(20, bold=True, mono=True)
        draw.text((x - 2, y - 2), "[X]" if checked else "[ ]", fill=BLACK, font=bf)
    else:  # box
        draw.rectangle((x, y, x + size, y + size), outline=BLACK, width=2)
        if checked:
            draw.line(
                [(x + 4, y + size // 2), (x + size // 2 - 1, y + size - 4), (x + size - 4, y + 4)],
                fill=BLACK,
                width=3,
            )


class _ReceiptCanvasBuilder:
    """Two-pass or dynamic-height vertical builder for crisp thermal receipts + fast native ESC/POS."""

    def __init__(self, width: int = 576, margin_x: int = 16) -> None:
        self.width = width
        self.margin_x = margin_x
        self.content_w = width - margin_x * 2
        self._ops: list[tuple] = []
        self.escpos_ops: list[tuple[Any, ...]] = []
        self._y = 12
        self._measure_img = Image.new("L", (16, 16), WHITE)
        self._measure_draw = ImageDraw.Draw(self._measure_img)

    def spacer(self, px: int) -> None:
        self._y += px
        self.escpos_ops.append(("spacer", px))

    def divider(self, style: str = "dashed") -> None:
        self._ops.append(("divider", self._y, style))
        self.escpos_ops.append(("divider", style))
        self._y += 18

    def centered_text(self, text: str, font_size: int, bold: bool = False) -> None:
        self.escpos_ops.append(("centered_text", text, font_size, bold))
        font = get_font(font_size, bold=bold)
        lines = wrap_text(self._measure_draw, text, font, self.content_w)
        for line in lines:
            bbox = self._measure_draw.textbbox((0, 0), line, font=font)
            w = bbox[2] - bbox[0]
            h = bbox[3] - bbox[1]
            x = max(self.margin_x, (self.width - w) // 2)
            self._ops.append(("text", x, self._y - bbox[1], line, font))
            self._y += h + max(8, int(font_size * 0.3))

    def left_text(self, text: str, font_size: int, bold: bool = False, indent: int = 0, mono: bool = False) -> None:
        indent_chars = max(0, round(indent / 10))
        use_font_b = font_size <= 16 and not bold
        self.escpos_ops.append(("left_text", text, font_size, bold, indent_chars, use_font_b))
        font = get_font(font_size, bold=bold, mono=mono)
        lines = wrap_text(self._measure_draw, text, font, max(60, self.content_w - indent))
        for line in lines:
            bbox = self._measure_draw.textbbox((0, 0), line, font=font)
            h = bbox[3] - bbox[1]
            self._ops.append(("text", self.margin_x + indent, self._y - bbox[1], line, font))
            self._y += h + 7

    def section_heading(self, title: str, font_size: int) -> None:
        self.escpos_ops.append(("section_heading", title))
        font = get_font(font_size, bold=True)
        bbox = self._measure_draw.textbbox((0, 0), title, font=font)
        text_h = bbox[3] - bbox[1]
        bar_h = text_h + 14
        ty = self._y + (bar_h - text_h) // 2 - bbox[1]
        self._ops.append(("heading_bar", self._y, bar_h, ty, title, font))
        self._y += bar_h + 12

    def checkbox_item(
        self,
        title: str,
        subtitle: str,
        checked: bool,
        style: str,
        font_size: int,
    ) -> None:
        font = get_font(font_size, bold=False)
        sub_font = get_font(max(14, int(font_size * 0.78)), bold=False)
        box_w = 22
        indent = box_w + 14
        lines = wrap_text(self._measure_draw, title, font, self.content_w - indent)
        sub_lines = wrap_text(self._measure_draw, subtitle, sub_font, self.content_w - indent) if subtitle else []

        start_y = self._y
        self._ops.append(("checkbox", self.margin_x, start_y, box_w, checked, style))

        # Track relative layout so we can also build a tight left-aligned 1-bit strip
        # for real drawn square boxes / circles in native ESC/POS mode
        strip_texts: list[tuple[int, str, object]] = []
        rel_y = 0
        max_x = box_w + 2

        for idx, line in enumerate(lines):
            bbox = self._measure_draw.textbbox((0, 0), line, font=font)
            w = bbox[2] - bbox[0]
            h = bbox[3] - bbox[1]
            self._ops.append(("text", self.margin_x + indent, self._y - bbox[1] + 1, line, font))
            strip_texts.append((rel_y - bbox[1] + 1, line, font))
            max_x = max(max_x, indent + w + 2)
            step = max(h + 6, box_w + 2 if idx == 0 else h + 6)
            self._y += step
            rel_y += step
        for sline in sub_lines:
            sbbox = self._measure_draw.textbbox((0, 0), sline, font=sub_font)
            sw = sbbox[2] - sbbox[0]
            sh = sbbox[3] - sbbox[1]
            self._ops.append(("text", self.margin_x + indent, self._y - sbbox[1], sline, sub_font))
            strip_texts.append((rel_y - sbbox[1], sline, sub_font))
            max_x = max(max_x, indent + sw + 2)
            self._y += sh + 5
            rel_y += sh + 5
        self._y += 8

        if style in ("box", "circle"):
            strip_w = min(self.content_w, 512, max(32, ((max_x + 7) // 8) * 8))
            strip_h = max(box_w + 4, rel_y + 2)
            strip_img = Image.new("L", (strip_w, strip_h), WHITE)
            sdraw = ImageDraw.Draw(strip_img)
            _draw_checkbox_glyph(sdraw, 0, 0, box_w, checked, style)
            for ty, txt, fnt in strip_texts:
                sdraw.text((indent, ty), txt, fill=BLACK, font=fnt)
            self.escpos_ops.append(
                ("checkbox", title, subtitle, checked, style, strip_img.convert("1", dither=Image.Dither.NONE))
            )
        else:
            self.escpos_ops.append(("checkbox", title, subtitle, checked, style, None))

    def key_value_row(self, left: str, right: str, font_size: int, bold_left: bool = True) -> None:
        self.escpos_ops.append(("key_value", left, right, bold_left))
        l_font = get_font(font_size, bold=bold_left, mono=True)
        r_font = get_font(font_size, bold=False)
        lbbox = self._measure_draw.textbbox((0, 0), left, font=l_font)
        lw, lh = lbbox[2] - lbbox[0], lbbox[3] - lbbox[1]
        col_gap = 12
        right_x = self.margin_x + min(lw + col_gap, 165)
        avail_w = max(80, self.width - self.margin_x - right_x)
        r_lines = wrap_text(self._measure_draw, right, r_font, avail_w)
        self._ops.append(("text", self.margin_x, self._y - lbbox[1], left, l_font))
        row_y = self._y
        for idx, line in enumerate(r_lines):
            rbbox = self._measure_draw.textbbox((0, 0), line, font=r_font)
            rh = rbbox[3] - rbbox[1]
            self._ops.append(("text", right_x, row_y - rbbox[1], line, r_font))
            row_y += max(lh if idx == 0 else 0, rh) + 7
        self._y = max(self._y + lh + 7, row_y) + 3

    def image_block(
        self,
        bw_image: Image.Image,
        photo_spec: Optional[tuple[bytes, DitherMethod, float, float]] = None,
    ) -> None:
        img_1 = bw_image.convert("1")
        if img_1.width > self.content_w:
            ratio = self.content_w / float(img_1.width)
            new_h = max(1, int(img_1.height * ratio))
            resample = getattr(Image, "Resampling", Image).LANCZOS
            img_1 = img_1.resize((self.content_w, new_h), resample).convert("1")
        x = (self.width - img_1.width) // 2
        self._ops.append(("image", x, self._y, img_1))
        if photo_spec is not None:
            raw_bytes, dither, contrast, brightness = photo_spec
            self.escpos_ops.append(("photo", raw_bytes, dither, contrast, brightness))
        else:
            self.escpos_ops.append(("image", img_1, True))
        self._y += img_1.height + 12

    def temperature_graph(
        self,
        weather: WeatherData,
        now: datetime,
        font_scale: float = 1.0,
        title: str = "TODAY'S TEMPERATURE",
    ) -> None:
        chart_h = max(185, int(204 * max(0.85, min(1.25, font_scale))))
        self._ops.append(("temp_graph", self._y, chart_h, weather, now, font_scale, title))
        # Also build a standalone compact graph bitmap for fast buffered GS ( L printing
        graph_w = min(self.content_w, 512)
        graph_img = Image.new("L", (graph_w, chart_h + 2), WHITE)
        graph_draw = ImageDraw.Draw(graph_img)
        _draw_receipt_temp_graph(
            graph_img,
            graph_draw,
            0,
            0,
            graph_w - 1,
            chart_h,
            weather,
            now,
            font_scale=font_scale,
            title=title,
        )
        self.escpos_ops.append(("image", graph_img.convert("1", dither=Image.Dither.NONE), True))
        self._y += chart_h + 12

    def table_block(self, table: ParsedTable, font_scale: float = 1.0) -> None:
        """Render a styled 1-bit table (borders + patterned fills) for preview & native ESC/POS."""
        tbl_img = render_table_image(table, width_px=self.content_w, font_scale=font_scale)
        x = (self.width - tbl_img.width) // 2
        self._ops.append(("image", x, self._y, tbl_img))
        self.escpos_ops.append(("image", tbl_img, True))
        self._y += tbl_img.height + 10

    def maze_block(self, options: MazeOptions, font_scale: float = 1.0) -> str:
        """Generate and embed a random 1-bit monochrome maze puzzle."""
        maze_w = min(self.content_w, 512)
        maze_img, summary = render_maze_image(options, width_px=maze_w, font_scale=font_scale)
        x = (self.width - maze_img.width) // 2
        self._ops.append(("image", x, self._y, maze_img))
        self.escpos_ops.append(("image", maze_img, True))
        self._y += maze_img.height + 10
        return summary

    def ascii_block(self, lines: list[str], base_font_size: int = 18) -> None:
        """Render exact-spacing monospace ASCII art scaled cleanly to fit receipt width."""
        cleaned = [ln.rstrip("\r") for ln in lines]
        while cleaned and not cleaned[0].strip():
            cleaned.pop(0)
        while cleaned and not cleaned[-1].strip():
            cleaned.pop()
        if not cleaned:
            return
        self.escpos_ops.append(("ascii", cleaned))

        # Pick largest crisp monospace font where the widest line fits inside content_w
        chosen_size = max(10, base_font_size)
        font = get_font(chosen_size, bold=True, mono=True)
        while chosen_size > 9:
            font = get_font(chosen_size, bold=True, mono=True)
            max_px = max((text_size(self._measure_draw, ln, font)[0] for ln in cleaned), default=0)
            if max_px <= self.content_w:
                break
            chosen_size -= 1

        max_px = max((text_size(self._measure_draw, ln, font)[0] for ln in cleaned), default=0)
        block_x = max(self.margin_x, (self.width - max_px) // 2)
        sample_bbox = self._measure_draw.textbbox((0, 0), "Mg|", font=font)
        line_h = max(10, (sample_bbox[3] - sample_bbox[1]) + 3)

        for ln in cleaned:
            if ln:
                self._ops.append(("text", block_x, self._y - sample_bbox[1], ln, font))
            self._y += line_h
        self._y += 8

    def build(self) -> Image.Image:
        total_h = max(120, self._y + 18)
        canvas = Image.new("L", (self.width, total_h), WHITE)
        draw = ImageDraw.Draw(canvas)

        for op in self._ops:
            kind = op[0]
            if kind == "text":
                _, x, y, text, font = op
                draw.text((x, y), text, fill=BLACK, font=font)
            elif kind == "divider":
                _, y, style = op
                mid = y + 8
                if style == "double":
                    draw.line((self.margin_x, mid - 2, self.width - self.margin_x, mid - 2), fill=BLACK, width=2)
                    draw.line((self.margin_x, mid + 3, self.width - self.margin_x, mid + 3), fill=BLACK, width=2)
                elif style == "solid":
                    draw.line((self.margin_x, mid, self.width - self.margin_x, mid), fill=BLACK, width=3)
                elif style == "dotted":
                    for dx in range(self.margin_x, self.width - self.margin_x, 8):
                        draw.ellipse((dx, mid - 1, dx + 3, mid + 2), fill=BLACK)
                elif style == "stars":
                    star_font = get_font(18, bold=True, mono=True)
                    stars = "* " * 20
                    sw, _ = text_size(draw, stars, star_font)
                    draw.text(((self.width - sw) // 2, y), stars, fill=BLACK, font=star_font)
                else:  # dashed
                    for dx in range(self.margin_x, self.width - self.margin_x, 16):
                        draw.line((dx, mid, min(dx + 10, self.width - self.margin_x), mid), fill=BLACK, width=2)
            elif kind == "heading_bar":
                _, y, bar_h, ty, title, font = op
                draw.rectangle((self.margin_x, y, self.width - self.margin_x, y + bar_h), fill=BLACK)
                draw.text((self.margin_x + 10, ty), title, fill=WHITE, font=font)
            elif kind == "checkbox":
                _, x, y, size, checked, style = op
                _draw_checkbox_glyph(draw, x, y, size, checked, style)
            elif kind == "image":
                _, x, y, img_1 = op
                canvas.paste(img_1.convert("L"), (x, y))
            elif kind == "temp_graph":
                _, y, chart_h, weather, now, font_scale, title = op
                _draw_receipt_temp_graph(
                    canvas,
                    draw,
                    self.margin_x,
                    y,
                    self.width - self.margin_x,
                    y + chart_h,
                    weather,
                    now,
                    font_scale=font_scale,
                    title=title,
                )

        return canvas.convert("1", dither=Image.Dither.NONE)


class ReceiptRenderer:
    def render_morning_receipt(
        self,
        design: ReceiptDesignConfig,
        weather: Optional[WeatherData],
        events: list[CalendarEvent],
        tasks: list[TaskItem],
        printer_width_px: int = 576,
        now: Optional[datetime] = None,
    ) -> RenderedReceipt:
        from src.services.command_templates import build_morning_render_context_sync

        now = now or datetime.now()
        ctx = build_morning_render_context_sync(
            design=design,
            weather=weather,
            events=events,
            tasks=tasks,
            now=now,
        )
        return self.render_command_template_receipt(
            ctx=ctx,
            printer_width_px=printer_width_px,
            now=now,
        )

    def render_text_receipt(
        self,
        text: str,
        title: str = "MESSAGE",
        sender: str = "",
        printer_width_px: int = 576,
        font_scale: float = 1.0,
        now: Optional[datetime] = None,
    ) -> RenderedReceipt:
        now = now or datetime.now()
        b = _ReceiptCanvasBuilder(width=printer_width_px)
        plain: list[str] = []

        if title:
            b.centered_text(title, int(28 * font_scale), bold=True)
            plain.append(title.center(PLAIN_TEXT_COLS))
        meta_parts = []
        if sender:
            meta_parts.append(f"From: {sender}")
        meta_parts.append(now.strftime("%Y-%m-%d %H:%M"))
        meta_line = "  |  ".join(meta_parts)
        b.centered_text(meta_line, int(16 * font_scale), bold=False)
        plain.append(meta_line)

        b.divider("dashed")
        plain.append("-" * PLAIN_TEXT_COLS)
        b.spacer(6)

        b.left_text(text.strip() or "(Empty message)", int(22 * font_scale), bold=False)
        plain.append(text.strip())

        b.spacer(10)
        b.divider("dotted")
        return RenderedReceipt(image=b.build(), plain_text="\n".join(plain), escpos_ops=b.escpos_ops)

    def render_image_receipt(
        self,
        image_bytes: bytes,
        caption: str = "",
        sender: str = "",
        printer_width_px: int = 576,
        dither: DitherMethod = DitherMethod.ATKINSON,
        contrast: float = 1.15,
        brightness: float = 1.0,
        now: Optional[datetime] = None,
    ) -> RenderedReceipt:
        now = now or datetime.now()
        b = _ReceiptCanvasBuilder(width=printer_width_px)
        plain: list[str] = []

        if sender:
            b.centered_text(f"From {sender} • {now.strftime('%H:%M')}", 17, bold=True)
            b.divider("dotted")
            plain.append(f"Image from {sender}")

        bw_img = convert_to_thermal_bw(
            source=image_bytes,
            max_width=b.content_w,
            method=dither,
            contrast=contrast,
            brightness=brightness,
        )
        b.image_block(bw_img, photo_spec=(image_bytes, dither, contrast, brightness))

        if caption.strip():
            b.spacer(4)
            b.left_text(caption.strip(), 21, bold=False)
            plain.append(caption.strip())

        b.spacer(6)
        b.divider("dotted")
        return RenderedReceipt(image=b.build(), plain_text="\n".join(plain), escpos_ops=b.escpos_ops)

    def render_command_template_receipt(
        self,
        ctx: TemplateRenderContext,
        printer_width_px: int = 576,
        now: Optional[datetime] = None,
    ) -> RenderedReceipt:
        """Render a user-defined CLI command or morning template with live dynamic blocks & ASCII art."""
        from src.services.command_templates import interpolate_text, parse_bool_attr, safe_strftime

        now = now or datetime.now()
        tpl = ctx.template
        vals = ctx.values
        s = tpl.font_scale
        b = _ReceiptCanvasBuilder(width=printer_width_px)
        plain: list[str] = []

        hdr_title = interpolate_text(tpl.header_title, vals).strip()
        hdr_sub = interpolate_text(tpl.header_subtitle, vals).strip()
        has_header = bool(hdr_title or hdr_sub or tpl.show_date)

        if hdr_title:
            b.centered_text(hdr_title, int(30 * s), bold=True)
            plain.append(hdr_title.center(PLAIN_TEXT_COLS))
        if hdr_sub:
            b.centered_text(hdr_sub, int(19 * s), bold=False)
            plain.append(hdr_sub.center(PLAIN_TEXT_COLS))
        if tpl.show_date:
            date_str = safe_strftime(now, ctx.date_format, fallback="%A, %d %b %Y · %H:%M")
            b.centered_text(date_str, int(16 * s), bold=False)
            plain.append(date_str.center(PLAIN_TEXT_COLS))
        if has_header and tpl.divider_style != "none":
            b.divider(tpl.divider_style)
            plain.append("-" * PLAIN_TEXT_COLS)

        raw_lines = tpl.body.splitlines()
        idx = 0
        while idx < len(raw_lines):
            raw = raw_lines[idx]
            stripped = raw.strip()

            # Fenced monospace ASCII art block (``` ... ```)
            if stripped.startswith("```"):
                ascii_lines: list[str] = []
                idx += 1
                while idx < len(raw_lines) and not raw_lines[idx].strip().startswith("```"):
                    ascii_lines.append(interpolate_text(raw_lines[idx], vals))
                    idx += 1
                idx += 1  # skip closing ```
                b.ascii_block(ascii_lines, base_font_size=int(18 * s))
                plain.extend(ascii_lines)
                continue

            # Random maze puzzle block ({{maze shape=... difficulty=...}})
            maze_dir_match = _MAZE_DIRECTIVE_RE.match(stripped)
            if maze_dir_match:
                maze_opts = parse_maze_options(interpolate_text(maze_dir_match.group(1) or "", vals))
                summary = b.maze_block(maze_opts, font_scale=s)
                plain.append(summary)
                idx += 1
                continue

            # Styled table block ({{table ...}} followed by | pipe | rows |) or standalone pipe table
            tbl_dir_match = _TABLE_DIRECTIVE_RE.match(stripped)
            standalone_unframed_tbl = (
                not tbl_dir_match
                and not is_table_pipe_line(stripped)
                and is_table_pipe_line(stripped, allow_unframed=True)
                and (idx + 1 < len(raw_lines))
                and is_table_pipe_line(raw_lines[idx + 1], allow_unframed=True)
            )
            if tbl_dir_match or is_table_pipe_line(stripped) or standalone_unframed_tbl:
                tbl_opts = (
                    parse_table_options(interpolate_text(tbl_dir_match.group(1) or "", vals))
                    if tbl_dir_match
                    else parse_table_options("")
                )
                allow_unframed = bool(tbl_dir_match or standalone_unframed_tbl)
                if tbl_dir_match:
                    idx += 1
                    # Allow an optional blank line between {{table ...}} and the first pipe row
                    look = idx
                    while look < len(raw_lines) and not raw_lines[look].strip():
                        look += 1
                    if look < len(raw_lines) and is_table_pipe_line(raw_lines[look], allow_unframed=True):
                        idx = look
                pipe_lines: list[str] = []
                while idx < len(raw_lines) and is_table_pipe_line(raw_lines[idx], allow_unframed=allow_unframed):
                    pipe_lines.append(raw_lines[idx])
                    idx += 1
                parsed_tbl = parse_markdown_table(
                    pipe_lines,
                    options=tbl_opts,
                    interpolate=lambda t: interpolate_text(t, vals),
                    allow_unframed=allow_unframed,
                )
                if parsed_tbl is not None:
                    b.table_block(parsed_tbl, font_scale=s)
                    plain.extend(format_table_plain_text(parsed_tbl, max_cols=PLAIN_TEXT_COLS))
                continue

            opts = ctx.block_options.get(stripped, {})

            # Standalone 24-hour temperature graph block
            if stripped in ctx.weather_graph_blocks:
                w = ctx.weather_graph_blocks[stripped]
                if w is None:
                    b.left_text("Weather data unavailable", int(18 * s))
                    plain.append("Weather data unavailable")
                else:
                    graph_title = opts.get("title") or opts.get("graph_title") or "TODAY'S TEMPERATURE"
                    b.temperature_graph(w, now=now, font_scale=s, title=graph_title)
                    plain.extend(_format_plain_hourly_summary(w))
                b.spacer(6)
                idx += 1
                continue

            # Dynamic live data blocks
            if stripped in ctx.weather_blocks:
                w = ctx.weather_blocks[stripped]
                if w is None:
                    b.left_text("Weather data unavailable", int(18 * s))
                    plain.append("Weather data unavailable")
                else:
                    cur_line = f"{w.location_name}: {round(w.temperature)}°{w.unit} ({w.condition})"
                    b.left_text(cur_line, int(22 * s), bold=True)
                    plain.append(cur_line)
                    meta_parts = [f"Feels {round(w.feels_like)}°{w.unit}"]
                    if w.humidity is not None:
                        meta_parts.append(f"Hum {w.humidity}%")
                    if w.wind_speed is not None:
                        meta_parts.append(f"Wind {round(w.wind_speed)} km/h")
                    meta_str = "  |  ".join(meta_parts)
                    b.left_text(meta_str, int(17 * s))
                    plain.append(meta_str)
                    show_graph = parse_bool_attr(opts.get("graph"), default=True)
                    if show_graph:
                        b.spacer(6)
                        graph_title = opts.get("graph_title") or opts.get("title") or "TODAY'S TEMPERATURE"
                        b.temperature_graph(w, now=now, font_scale=s, title=graph_title)
                        plain.extend(_format_plain_hourly_summary(w))
                    show_forecast = parse_bool_attr(opts.get("forecast"), default=True)
                    if show_forecast and w.forecast:
                        b.spacer(4)
                        if len(w.forecast) > 1:
                            b.section_heading(f"{len(w.forecast)}-DAY FORECAST", int(18 * s))
                            plain.append(f"[{len(w.forecast)}-DAY FORECAST]")
                        for day in w.forecast:
                            temps = f"{round(day.temp_min)}°/{round(day.temp_max)}°"
                            pop = f" ({day.precip_prob}%)" if day.precip_prob is not None else ""
                            right_val = f"{temps}  {day.condition}{pop}"
                            b.key_value_row(day.day_label, right_val, int(18 * s))
                            plain.append(f"{day.day_label:<10} {right_val}")
                b.spacer(6)
                idx += 1
                continue

            if stripped in ctx.reminders_blocks:
                scope, tasks = ctx.reminders_blocks[stripped]
                cb_style = opts.get("style", "").strip().lower() or (ctx.checkbox_style or "")
                if not tasks:
                    msg = opts.get("empty") or f"No reminders for {scope}."
                    b.left_text(msg, int(19 * s))
                    plain.append(msg)
                elif cb_style in ("box", "circle", "brackets"):
                    for t in tasks:
                        sub_parts = []
                        if t.due_time:
                            sub_parts.append(f"Due {t.due_time}")
                        if t.notes:
                            sub_parts.append(t.notes)
                        subtitle = " · ".join(sub_parts)
                        b.checkbox_item(
                            title=t.title,
                            subtitle=subtitle,
                            checked=t.completed,
                            style=cb_style,
                            font_size=int(20 * s),
                        )
                        mark = "[X]" if t.completed else "[ ]"
                        plain.append(f"{mark} {t.title}" + (f" ({subtitle})" if subtitle else ""))
                else:
                    for t in tasks:
                        sub_parts = []
                        if t.due_time:
                            sub_parts.append(t.due_time)
                        if t.notes:
                            sub_parts.append(t.notes)
                        subtitle = " · ".join(sub_parts)
                        prefix = "[X] " if t.completed else "• "
                        b.left_text(prefix + t.title, int(20 * s), bold=not t.completed)
                        if subtitle:
                            b.left_text(subtitle, int(15 * s), indent=20)
                        plain.append(f"{prefix}{t.title}" + (f" ({subtitle})" if subtitle else ""))
                b.spacer(6)
                idx += 1
                continue

            if stripped in ctx.calendar_blocks:
                cal_label, cal_events = ctx.calendar_blocks[stripped]
                show_heading = parse_bool_attr(opts.get("heading"), default=True)
                if show_heading:
                    b.section_heading(cal_label, int(18 * s))
                    plain.append(f"[{cal_label}]")
                if not cal_events:
                    empty_msg = opts.get("empty") or "No scheduled events."
                    b.left_text(empty_msg, int(19 * s))
                    plain.append(empty_msg)
                else:
                    last_day = None
                    for ev in cal_events:
                        day_str = ev.start.strftime("%a %d %b")
                        if cal_label != "TODAY" and cal_label != "TOMORROW" and day_str != last_day:
                            b.left_text(day_str, int(18 * s), bold=True)
                            plain.append(day_str)
                            last_day = day_str
                        t_str = "ALL DAY" if ev.all_day else ev.start.strftime("%H:%M")
                        if not ev.all_day and ev.end and ev.end > ev.start:
                            t_str += f"-{ev.end.strftime('%H:%M')}"
                        desc = ev.title + (f" (@ {ev.location})" if ev.location else "")
                        b.key_value_row(t_str, desc, int(18 * s))
                        plain.append(f"{t_str:<12} {desc}")
                b.spacer(6)
                idx += 1
                continue

            # Standard template markdown lines
            line = interpolate_text(raw, vals)
            s_line = line.strip()
            if not s_line:
                b.spacer(8)
                plain.append("")
            elif s_line in ("---", "===", "***"):
                style = "double" if s_line == "===" else "stars" if s_line == "***" else (tpl.divider_style if tpl.divider_style != "none" else "dashed")
                b.divider(style)
                plain.append("-" * PLAIN_TEXT_COLS)
            elif s_line.startswith("## "):
                b.centered_text(s_line[3:].strip(), int(26 * s), bold=True)
                plain.append(s_line[3:].strip().center(PLAIN_TEXT_COLS))
            elif s_line.startswith("# "):
                b.section_heading(s_line[2:].strip(), int(19 * s))
                plain.append(f"[{s_line[2:].strip()}]")
            elif s_line.startswith("^ "):
                b.centered_text(s_line[2:].strip(), int(19 * s), bold=False)
                plain.append(s_line[2:].strip().center(PLAIN_TEXT_COLS))
            elif s_line.startswith("**") and s_line.endswith("**") and len(s_line) > 4:
                b.left_text(s_line[2:-2].strip(), int(21 * s), bold=True)
                plain.append(s_line[2:-2].strip())
            else:
                b.left_text(line, int(20 * s), bold=False)
                plain.append(line)
            idx += 1

        footer = interpolate_text(tpl.footer_text, vals).strip()
        if footer:
            if tpl.divider_style != "none":
                b.divider(tpl.divider_style)
            b.centered_text(footer, int(15 * s), bold=False)
            if ctx.show_footer_timestamp:
                b.centered_text(f"Printed {now.strftime('%Y-%m-%d %H:%M')}", int(14 * s), bold=False)
            plain.append(footer.center(PLAIN_TEXT_COLS))

        return RenderedReceipt(image=b.build(), plain_text="\n".join(plain), escpos_ops=b.escpos_ops)
