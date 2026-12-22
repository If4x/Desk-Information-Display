"""80mm POS receipt renderer (576px 1-bit Pillow bitmap + ESC/POS plain text fallback)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Optional

from PIL import Image, ImageDraw

from src.models import (
    CalendarEvent,
    DitherMethod,
    ReceiptDesignConfig,
    TaskItem,
    WeatherData,
)
from src.rendering.fonts import get_font, text_size, wrap_text
from src.rendering.image_processing import convert_to_thermal_bw

if TYPE_CHECKING:
    from src.services.command_templates import TemplateRenderContext

BLACK = 0
WHITE = 255


@dataclass
class RenderedReceipt:
    image: Image.Image  # 1-bit monochrome image ready for TM-T88IV raster print & preview
    plain_text: str     # Plain-text ESC/POS fallback


class _ReceiptCanvasBuilder:
    """Two-pass or dynamic-height vertical builder for crisp 576px thermal receipts."""

    def __init__(self, width: int = 576, margin_x: int = 16) -> None:
        self.width = width
        self.margin_x = margin_x
        self.content_w = width - margin_x * 2
        self._ops: list[tuple] = []
        self._y = 12
        self._measure_img = Image.new("L", (16, 16), WHITE)
        self._measure_draw = ImageDraw.Draw(self._measure_img)

    def spacer(self, px: int) -> None:
        self._y += px

    def divider(self, style: str = "dashed") -> None:
        self._ops.append(("divider", self._y, style))
        self._y += 18

    def centered_text(self, text: str, font_size: int, bold: bool = False) -> None:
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
        font = get_font(font_size, bold=bold, mono=mono)
        lines = wrap_text(self._measure_draw, text, font, max(60, self.content_w - indent))
        for line in lines:
            bbox = self._measure_draw.textbbox((0, 0), line, font=font)
            h = bbox[3] - bbox[1]
            self._ops.append(("text", self.margin_x + indent, self._y - bbox[1], line, font))
            self._y += h + 7

    def section_heading(self, title: str, font_size: int) -> None:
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
        start_y = self._y
        self._ops.append(("checkbox", self.margin_x, start_y, box_w, checked, style))
        for line in lines:
            bbox = self._measure_draw.textbbox((0, 0), line, font=font)
            h = bbox[3] - bbox[1]
            self._ops.append(("text", self.margin_x + indent, self._y - bbox[1] + 1, line, font))
            self._y += max(h + 6, box_w + 2 if line == lines[0] else h + 6)
        if subtitle:
            for sline in wrap_text(self._measure_draw, subtitle, sub_font, self.content_w - indent):
                sbbox = self._measure_draw.textbbox((0, 0), sline, font=sub_font)
                sh = sbbox[3] - sbbox[1]
                self._ops.append(("text", self.margin_x + indent, self._y - sbbox[1], sline, sub_font))
                self._y += sh + 5
        self._y += 8

    def key_value_row(self, left: str, right: str, font_size: int, bold_left: bool = True) -> None:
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

    def image_block(self, bw_image: Image.Image) -> None:
        img_1 = bw_image.convert("1")
        if img_1.width > self.content_w:
            ratio = self.content_w / float(img_1.width)
            new_h = max(1, int(img_1.height * ratio))
            resample = getattr(Image, "Resampling", Image).LANCZOS
            img_1 = img_1.resize((self.content_w, new_h), resample).convert("1")
        x = (self.width - img_1.width) // 2
        self._ops.append(("image", x, self._y, img_1))
        self._y += img_1.height + 12

    def ascii_block(self, lines: list[str], base_font_size: int = 18) -> None:
        """Render exact-spacing monospace ASCII art scaled cleanly to fit receipt width."""
        cleaned = [ln.rstrip("\r") for ln in lines]
        while cleaned and not cleaned[0].strip():
            cleaned.pop(0)
        while cleaned and not cleaned[-1].strip():
            cleaned.pop()
        if not cleaned:
            return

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
                        draw.line([(x + 4, y + size // 2), (x + size // 2 - 1, y + size - 4), (x + size - 4, y + 4)], fill=BLACK, width=3)
            elif kind == "image":
                _, x, y, img_1 = op
                canvas.paste(img_1.convert("L"), (x, y))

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
        now = now or datetime.now()
        s = design.font_scale
        b = _ReceiptCanvasBuilder(width=printer_width_px)
        plain: list[str] = []

        # Header
        if design.header_title:
            b.centered_text(design.header_title, int(34 * s), bold=True)
            plain.append(design.header_title.center(48))
        if design.header_subtitle:
            b.centered_text(design.header_subtitle, int(20 * s), bold=False)
            plain.append(design.header_subtitle.center(48))
        if design.show_date:
            date_str = now.strftime(design.date_format)
            b.centered_text(date_str, int(20 * s), bold=True)
            plain.append(date_str.center(48))

        b.divider(design.divider_style)
        plain.append("-" * 48)

        # Render sections in user-configured order
        for section in design.section_order:
            if section == "weather" and design.show_weather:
                b.section_heading("WEATHER", int(20 * s))
                plain.append("[WEATHER]")
                if weather:
                    line1 = f"{weather.location_name}: {round(weather.temperature)}°{weather.unit} ({weather.condition})"
                    b.left_text(line1, int(22 * s), bold=True)
                    plain.append(line1)
                    meta = f"Feels like {round(weather.feels_like)}°{weather.unit}"
                    if weather.humidity is not None:
                        meta += f"  |  Humidity {weather.humidity}%"
                    b.left_text(meta, int(18 * s))
                    plain.append(meta)
                    if weather.forecast:
                        today_fc = weather.forecast[0]
                        fc_line = f"Range: {round(today_fc.temp_min)}° - {round(today_fc.temp_max)}°{weather.unit}"
                        if today_fc.precip_prob is not None:
                            fc_line += f"  |  Rain chance {today_fc.precip_prob}%"
                        b.left_text(fc_line, int(18 * s))
                        plain.append(fc_line)
                else:
                    b.left_text("Weather data unavailable", int(18 * s))
                    plain.append("Weather data unavailable")
                b.spacer(8)
                plain.append("")

            elif section == "calendar" and design.show_calendar:
                b.section_heading("TODAY'S SCHEDULE", int(20 * s))
                plain.append("[TODAY'S SCHEDULE]")
                today_date = now.date()
                todays_events = [e for e in events if e.start.date() == today_date]
                if not todays_events:
                    b.left_text("No events scheduled for today.", int(19 * s))
                    plain.append("No events scheduled for today.")
                else:
                    for ev in todays_events:
                        t_str = "ALL DAY" if ev.all_day else ev.start.strftime("%H:%M")
                        if not ev.all_day and ev.end and ev.end > ev.start:
                            t_str += f"-{ev.end.strftime('%H:%M')}"
                        desc = ev.title + (f" (@ {ev.location})" if ev.location else "")
                        b.key_value_row(t_str, desc, int(20 * s))
                        plain.append(f"{t_str:<12} {desc}")
                b.spacer(8)
                plain.append("")

            elif section == "chores" and design.show_chores:
                b.section_heading("TODAY'S CHORES & TASKS", int(20 * s))
                plain.append("[TODAY'S CHORES & TASKS]")
                pending_or_all = tasks
                if not pending_or_all:
                    b.left_text("No chores or tasks for today.", int(19 * s))
                    plain.append("No chores or tasks for today.")
                else:
                    for task in pending_or_all:
                        sub_parts = []
                        if task.due_time:
                            sub_parts.append(f"Due {task.due_time}")
                        if task.notes:
                            sub_parts.append(task.notes)
                        subtitle = " - ".join(sub_parts)
                        b.checkbox_item(
                            title=task.title,
                            subtitle=subtitle,
                            checked=task.completed,
                            style=design.checkbox_style,
                            font_size=int(21 * s),
                        )
                        mark = "[X]" if task.completed else "[ ]"
                        plain.append(f"{mark} {task.title}" + (f" ({subtitle})" if subtitle else ""))
                b.spacer(8)
                plain.append("")

            elif section == "notes" and design.show_notes and design.custom_note.strip():
                b.divider(design.divider_style)
                b.centered_text(design.custom_note.strip(), int(20 * s), bold=False)
                plain.append(design.custom_note.strip())
                b.spacer(6)

        if design.footer_text.strip():
            b.divider(design.divider_style)
            b.centered_text(design.footer_text.strip(), int(16 * s), bold=False)
            b.centered_text(f"Printed {now.strftime('%Y-%m-%d %H:%M')}", int(14 * s), bold=False)
            plain.append("-" * 48)
            plain.append(design.footer_text.strip().center(48))

        return RenderedReceipt(image=b.build(), plain_text="\n".join(plain))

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
            plain.append(title.center(48))
        meta_parts = []
        if sender:
            meta_parts.append(f"From: {sender}")
        meta_parts.append(now.strftime("%Y-%m-%d %H:%M"))
        meta_line = "  |  ".join(meta_parts)
        b.centered_text(meta_line, int(16 * font_scale), bold=False)
        plain.append(meta_line)

        b.divider("dashed")
        plain.append("-" * 48)
        b.spacer(6)

        b.left_text(text.strip() or "(Empty message)", int(22 * font_scale), bold=False)
        plain.append(text.strip())

        b.spacer(10)
        b.divider("dotted")
        return RenderedReceipt(image=b.build(), plain_text="\n".join(plain))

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
        b.image_block(bw_img)

        if caption.strip():
            b.spacer(4)
            b.left_text(caption.strip(), 21, bold=False)
            plain.append(caption.strip())

        b.spacer(6)
        b.divider("dotted")
        return RenderedReceipt(image=b.build(), plain_text="\n".join(plain))

    def render_command_template_receipt(
        self,
        ctx: TemplateRenderContext,
        printer_width_px: int = 576,
        now: Optional[datetime] = None,
    ) -> RenderedReceipt:
        """Render a user-defined CLI command template with live dynamic blocks & ASCII art."""
        from src.services.command_templates import interpolate_text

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
            plain.append(hdr_title.center(48))
        if hdr_sub:
            b.centered_text(hdr_sub, int(19 * s), bold=False)
            plain.append(hdr_sub.center(48))
        if tpl.show_date:
            date_str = now.strftime("%A, %d %b %Y · %H:%M")
            b.centered_text(date_str, int(16 * s), bold=False)
            plain.append(date_str.center(48))
        if has_header and tpl.divider_style != "none":
            b.divider(tpl.divider_style)
            plain.append("-" * 48)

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

            # Dynamic live data blocks
            if stripped in ctx.weather_blocks:
                w = ctx.weather_blocks[stripped]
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
                if w.forecast:
                    b.spacer(6)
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
                if not tasks:
                    msg = f"No reminders for {scope}."
                    b.left_text(msg, int(19 * s))
                    plain.append(msg)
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
                b.section_heading(cal_label, int(18 * s))
                plain.append(f"[{cal_label}]")
                if not cal_events:
                    b.left_text("No scheduled events.", int(19 * s))
                    plain.append("No scheduled events.")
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
                plain.append("-" * 48)
            elif s_line.startswith("## "):
                b.centered_text(s_line[3:].strip(), int(26 * s), bold=True)
                plain.append(s_line[3:].strip().center(48))
            elif s_line.startswith("# "):
                b.section_heading(s_line[2:].strip(), int(19 * s))
                plain.append(f"[{s_line[2:].strip()}]")
            elif s_line.startswith("^ "):
                b.centered_text(s_line[2:].strip(), int(19 * s), bold=False)
                plain.append(s_line[2:].strip().center(48))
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
            plain.append(footer.center(48))

        return RenderedReceipt(image=b.build(), plain_text="\n".join(plain))
