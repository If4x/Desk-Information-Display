"""Modern 4-level grayscale (and 1-bit fallback) 800x480 ePaper renderer for all 4 views."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, Optional

from PIL import Image, ImageDraw, ImageFont

from src.hardware.display import (
    EPD_HEIGHT,
    EPD_WIDTH,
    GRAY_BLACK,
    GRAY_DARK,
    GRAY_LIGHT,
    GRAY_WHITE,
    quantize_1bit,
    quantize_4gray,
)
from src.models import (
    CalendarEvent,
    HourlyTempPoint,
    ScreenDesignConfig,
    ScreenView,
    SystemDiagnostics,
    TaskItem,
    WeatherData,
)
from src.rendering.fonts import get_font, text_size, truncate_text, wrap_text

BLACK = GRAY_BLACK
DARK_GRAY = GRAY_DARK
LIGHT_GRAY = GRAY_LIGHT
WHITE = GRAY_WHITE


@dataclass(frozen=True)
class _Palette:
    is_4gray: bool

    @property
    def bg(self) -> int:
        return WHITE

    @property
    def ink(self) -> int:
        return BLACK

    @property
    def muted(self) -> int:
        return DARK_GRAY if self.is_4gray else BLACK

    @property
    def soft_fill(self) -> int:
        return LIGHT_GRAY if self.is_4gray else WHITE

    @property
    def soft_outline(self) -> Optional[int]:
        return None if self.is_4gray else BLACK

    @property
    def card_outline(self) -> int:
        return DARK_GRAY if self.is_4gray else BLACK

    @property
    def divider(self) -> int:
        return LIGHT_GRAY if self.is_4gray else BLACK

    @property
    def track(self) -> int:
        return WHITE

    @property
    def track_outline(self) -> Optional[int]:
        return None if self.is_4gray else BLACK


def _draw_text_centered(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    text: str,
    font: ImageFont.ImageFont,
    fill: int,
) -> None:
    if not text:
        return
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    x = round(cx - tw / 2 - bbox[0])
    y = round(cy - th / 2 - bbox[1])
    draw.text((x, y), text, fill=fill, font=font)


def _draw_text_vcenter_left(
    draw: ImageDraw.ImageDraw,
    x: float,
    cy: float,
    text: str,
    font: ImageFont.ImageFont,
    fill: int,
) -> None:
    if not text:
        return
    bbox = draw.textbbox((0, 0), text, font=font)
    th = bbox[3] - bbox[1]
    y = round(cy - th / 2 - bbox[1])
    draw.text((round(x - bbox[0]), y), text, fill=fill, font=font)


def _draw_text_vcenter_right(
    draw: ImageDraw.ImageDraw,
    right_x: float,
    cy: float,
    text: str,
    font: ImageFont.ImageFont,
    fill: int,
) -> None:
    if not text:
        return
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    x = round(right_x - tw - bbox[0])
    y = round(cy - th / 2 - bbox[1])
    draw.text((x, y), text, fill=fill, font=font)


def _draw_pill(
    draw: ImageDraw.ImageDraw,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    text: str,
    font: ImageFont.ImageFont,
    fill: int,
    text_fill: int,
    outline: Optional[int] = None,
    width: int = 1,
    radius: Optional[int] = None,
) -> None:
    r = radius if radius is not None else max(4, (y1 - y0) // 2)
    draw.rounded_rectangle((x0, y0, x1, y1), radius=r, fill=fill, outline=outline, width=width)
    _draw_text_centered(draw, (x0 + x1) / 2, (y0 + y1) / 2, text, font, text_fill)


def _draw_progress_bar(
    draw: ImageDraw.ImageDraw,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    fraction: float,
    pal: _Palette,
) -> None:
    h = max(4, y1 - y0)
    r = h // 2
    draw.rounded_rectangle(
        (x0, y0, x1, y1),
        radius=r,
        fill=pal.track,
        outline=pal.track_outline,
        width=1 if pal.track_outline is not None else 0,
    )
    clamped = max(0.0, min(1.0, fraction))
    fill_w = int(round((x1 - x0) * clamped))
    if fill_w >= h:
        draw.rounded_rectangle((x0, y0, x0 + fill_w, y1), radius=r, fill=pal.ink)
    elif fill_w > 0:
        draw.rounded_rectangle((x0, y0, x0 + max(h, fill_w), y1), radius=r, fill=pal.muted)


def _draw_weather_icon(
    draw: ImageDraw.ImageDraw,
    cx: int,
    cy: int,
    size: int,
    code: int,
    pal: _Palette,
) -> None:
    """Draw a crisp modern vector weather icon using 4-level grayscale shading."""
    stroke = max(2, round(size / 26))
    r = max(8, size // 4)

    def draw_sun(sx: int, sy: int, sr: int) -> None:
        draw.ellipse((sx - sr, sy - sr, sx + sr, sy + sr), fill=WHITE, outline=pal.ink, width=stroke)
        ray_inner = sr + max(4, size // 18)
        ray_outer = sr + max(9, size // 8)
        for angle_deg in range(0, 360, 45):
            rad = math.radians(angle_deg)
            x1 = sx + round(ray_inner * math.cos(rad))
            y1 = sy + round(ray_inner * math.sin(rad))
            x2 = sx + round(ray_outer * math.cos(rad))
            y2 = sy + round(ray_outer * math.sin(rad))
            draw.line((x1, y1, x2, y2), fill=pal.ink, width=stroke)

    def draw_cloud(ox: int, oy: int, scale: float = 1.0, shaded: bool = False) -> None:
        s = int(size * scale)
        x0 = ox - s // 2
        y0 = oy - s // 6
        base_y = y0 + int(s * 0.28)
        fill_col = LIGHT_GRAY if (shaded and pal.is_4gray) else WHITE
        draw.ellipse(
            (x0 + int(s * 0.16), y0 - int(s * 0.24), x0 + int(s * 0.62), y0 + int(s * 0.22)),
            fill=fill_col,
            outline=pal.ink,
            width=stroke,
        )
        draw.ellipse(
            (x0 + int(s * 0.46), y0 - int(s * 0.08), x0 + int(s * 0.84), base_y),
            fill=fill_col,
            outline=pal.ink,
            width=stroke,
        )
        draw.ellipse(
            (x0 + int(s * 0.04), y0 - int(s * 0.04), x0 + int(s * 0.38), base_y),
            fill=fill_col,
            outline=pal.ink,
            width=stroke,
        )
        draw.rectangle(
            (x0 + int(s * 0.20), y0 + int(s * 0.02), x0 + int(s * 0.65), base_y - stroke),
            fill=fill_col,
        )
        draw.line(
            (x0 + int(s * 0.20), base_y - stroke // 2, x0 + int(s * 0.65), base_y - stroke // 2),
            fill=pal.ink,
            width=stroke,
        )

    if code in (0, 1):
        draw_sun(cx, cy, r)
    elif code == 2:
        draw_sun(cx - size // 5, cy - size // 6, max(7, int(r * 0.72)))
        draw_cloud(cx + size // 16, cy + size // 12, 0.86)
    elif code == 3:
        draw_cloud(cx - size // 12, cy - size // 14, 0.72, shaded=True)
        draw_cloud(cx + size // 18, cy + size // 16, 0.90)
    elif code in (45, 48):
        draw_cloud(cx, cy - size // 10, 0.84)
        for i in range(3):
            yy = cy + int(size * 0.18) + i * max(5, size // 11)
            half_w = int(size * (0.30 if i != 1 else 0.22))
            draw.line((cx - half_w, yy, cx + half_w, yy), fill=pal.muted, width=stroke)
    elif code in (51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82):
        draw_cloud(cx, cy - size // 10, 0.86)
        drop_span = max(8, int(size * 0.19))
        drop_len = max(7, int(size * 0.16))
        drop_y = cy + int(size * 0.18)
        for dx in (-drop_span, 0, drop_span):
            draw.line((cx + dx, drop_y, cx + dx - max(3, size // 18), drop_y + drop_len), fill=pal.ink, width=stroke)
    elif code in (71, 73, 75, 77, 85, 86):
        draw_cloud(cx, cy - size // 10, 0.86)
        flake_span = max(8, int(size * 0.19))
        arm = max(3, size // 16)
        fy = cy + int(size * 0.25)
        for dx in (-flake_span, 0, flake_span):
            sx = cx + dx
            draw.line((sx - arm, fy, sx + arm, fy), fill=pal.ink, width=max(2, stroke - 1))
            draw.line((sx, fy - arm, sx, fy + arm), fill=pal.ink, width=max(2, stroke - 1))
    elif code in (95, 96, 99):
        draw_cloud(cx, cy - size // 8, 0.86, shaded=True)
        by = cy + int(size * 0.14)
        step = max(6, int(size * 0.13))
        bolt = [
            (cx + step // 3, by),
            (cx - step // 2, by + step),
            (cx + step // 6, by + step),
            (cx - step // 3, by + step * 2),
        ]
        draw.line(bolt, fill=pal.ink, width=stroke)
    else:
        draw_cloud(cx, cy, 0.88)


def _format_uptime(seconds: int) -> str:
    days, rem = divmod(max(0, seconds), 86400)
    hours, rem = divmod(rem, 3600)
    mins, _ = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h"
    if hours > 0:
        return f"{hours}h {mins}m"
    return f"{mins}m"


def _shorten_backend(name: str) -> str:
    return name.replace("waveshare_", "").replace("escpos_", "")


def _assign_overlap_lanes(intervals: list[tuple[float, float, CalendarEvent]]) -> list[tuple[float, float, CalendarEvent, int, int]]:
    """Assign overlapping events within a day column into non-overlapping horizontal lanes."""
    if not intervals:
        return []
    ordered = sorted(intervals, key=lambda x: (x[0], -(x[1] - x[0])))

    # Group into overlapping clusters so non-overlapping events still get full column width
    clusters: list[list[tuple[float, float, CalendarEvent]]] = []
    cur_cluster: list[tuple[float, float, CalendarEvent]] = []
    cur_max_end = -1.0

    for item in ordered:
        s, e, _ = item
        if not cur_cluster:
            cur_cluster = [item]
            cur_max_end = e
        elif s < cur_max_end - 1e-6:
            cur_cluster.append(item)
            cur_max_end = max(cur_max_end, e)
        else:
            clusters.append(cur_cluster)
            cur_cluster = [item]
            cur_max_end = e
    if cur_cluster:
        clusters.append(cur_cluster)

    result: list[tuple[float, float, CalendarEvent, int, int]] = []
    for cluster in clusters:
        lane_ends: list[float] = []
        placed: list[tuple[float, float, CalendarEvent, int]] = []
        for s, e, ev in cluster:
            chosen = None
            for idx, end_t in enumerate(lane_ends):
                if s >= end_t - 1e-6:
                    chosen = idx
                    lane_ends[idx] = e
                    break
            if chosen is None:
                chosen = len(lane_ends)
                lane_ends.append(e)
            placed.append((s, e, ev, chosen))
        total_lanes = max(1, len(lane_ends))
        for s, e, ev, lane in placed:
            result.append((s, e, ev, lane, total_lanes))
    return result


class ScreenRenderer:
    """Renders modern rounded 800x480 4-gray (or 1-bit) ePaper views with no header/footer clutter."""

    def render(
        self,
        view: ScreenView,
        design: ScreenDesignConfig,
        weather: Optional[WeatherData],
        events: list[CalendarEvent],
        tasks: list[TaskItem],
        diagnostics: Optional[SystemDiagnostics],
        now: Optional[datetime] = None,
        grayscale_mode: Literal["4gray", "1bit"] = "4gray",
    ) -> Image.Image:
        now = now or datetime.now()
        pal = _Palette(is_4gray=(grayscale_mode == "4gray"))
        img = Image.new("L", (EPD_WIDTH, EPD_HEIGHT), pal.bg)
        draw = ImageDraw.Draw(img)

        if view == ScreenView.WEATHER:
            self._draw_weather_view(draw, design, weather, now, pal)
        elif view == ScreenView.CALENDAR:
            self._draw_calendar_view(draw, design, events, now, pal)
        elif view == ScreenView.CHORES:
            self._draw_chores_view(draw, design, tasks, pal)
        else:
            self._draw_system_status_view(draw, design, diagnostics, pal)

        return quantize_4gray(img) if pal.is_4gray else quantize_1bit(img)

    # ------------------------------------------------------------------
    # View 1: Weather (Date + Compact Hero + Today's Temp Graph + Compact Forecast)
    # ------------------------------------------------------------------
    def _draw_weather_view(
        self,
        draw: ImageDraw.ImageDraw,
        design: ScreenDesignConfig,
        weather: Optional[WeatherData],
        now: datetime,
        pal: _Palette,
    ) -> None:
        scale = design.font_scale
        pad_x = 24
        pad_y = 18
        x0, x1 = pad_x, EPD_WIDTH - pad_x

        loc_font = get_font(int(26 * scale), bold=True)
        date_font = get_font(int(16 * scale), bold=True)
        demo_font = get_font(int(11 * scale), bold=True)

        # Top row: Location on left, Date pill on right
        top_cy = pad_y + 18
        date_str = now.strftime(design.date_format)
        dw, _ = text_size(draw, date_str, date_font)
        date_pill_w = min(350, dw + 30)
        date_pill_x0 = x1 - date_pill_w
        _draw_pill(
            draw,
            date_pill_x0,
            pad_y + 1,
            x1,
            pad_y + 35,
            truncate_text(draw, date_str, date_font, date_pill_w - 20),
            date_font,
            fill=pal.soft_fill,
            text_fill=pal.ink,
            outline=pal.soft_outline,
            width=1,
            radius=15,
        )

        if not weather:
            _draw_text_vcenter_left(draw, x0, top_cy, "—", loc_font, pal.ink)
            draw.rounded_rectangle(
                (x0, 74, x1, EPD_HEIGHT - pad_y),
                radius=22,
                fill=pal.soft_fill,
                outline=pal.soft_outline,
                width=2 if pal.soft_outline is not None else 0,
            )
            _draw_text_centered(
                draw,
                EPD_WIDTH / 2,
                (74 + EPD_HEIGHT - pad_y) / 2,
                "Weather data unavailable",
                get_font(int(22 * scale), bold=True),
                pal.muted,
            )
            return

        loc_max_w = max(140, date_pill_x0 - x0 - (70 if weather.is_mock else 16))
        loc_txt = truncate_text(draw, weather.location_name, loc_font, loc_max_w)
        _draw_text_vcenter_left(draw, x0, top_cy, loc_txt, loc_font, pal.ink)
        if weather.is_mock:
            lw, _ = text_size(draw, loc_txt, loc_font)
            _draw_pill(
                draw,
                x0 + lw + 10,
                pad_y + 8,
                x0 + lw + 58,
                pad_y + 28,
                "DEMO",
                demo_font,
                fill=WHITE,
                text_fill=pal.muted,
                outline=pal.card_outline,
                width=1,
                radius=9,
            )

        # Compact Hero Current Weather Card (y=64..176, height 112px)
        hero_top = pad_y + 46
        hero_bottom = hero_top + 112
        hero_cy = (hero_top + hero_bottom) // 2
        draw.rounded_rectangle(
            (x0, hero_top, x1, hero_bottom),
            radius=20,
            fill=pal.soft_fill,
            outline=pal.soft_outline,
            width=2 if pal.soft_outline is not None else 0,
        )

        _draw_weather_icon(draw, x0 + 58, hero_cy, 72, weather.weather_code, pal)

        temp_font = get_font(int(58 * scale), bold=True)
        cond_font = get_font(int(19 * scale), bold=True)
        hilo_font = get_font(int(13 * scale), bold=False)

        temp_str = f"{round(weather.temperature)}°{weather.unit}"
        temp_x = x0 + 110
        _draw_text_vcenter_left(draw, temp_x, hero_cy - 4, temp_str, temp_font, pal.ink)
        tw, _ = text_size(draw, temp_str, temp_font)

        # Right-side 3 sleek vertical metric pills
        metrics: list[tuple[str, str]] = [
            ("Feels", f"{round(weather.feels_like)}°"),
        ]
        if weather.humidity is not None:
            metrics.append(("Hum", f"{weather.humidity}%"))
        if weather.wind_speed is not None:
            metrics.append(("Wind", f"{round(weather.wind_speed)} km/h"))

        metric_lbl_font = get_font(int(12 * scale), bold=False)
        metric_val_font = get_font(int(15 * scale), bold=True)
        m_w = 88
        m_gap = 8
        m_total_w = len(metrics) * m_w + max(0, len(metrics) - 1) * m_gap
        m_x0 = x1 - 14 - m_total_w
        m_y0 = hero_top + 16
        m_y1 = hero_bottom - 16

        for idx, (m_lbl, m_val) in enumerate(metrics):
            px0 = m_x0 + idx * (m_w + m_gap)
            px1 = px0 + m_w
            draw.rounded_rectangle(
                (px0, m_y0, px1, m_y1),
                radius=13,
                fill=WHITE,
                outline=pal.soft_outline,
                width=1 if pal.soft_outline is not None else 0,
            )
            _draw_text_centered(draw, (px0 + px1) / 2, m_y0 + 24, m_lbl, metric_lbl_font, pal.muted)
            _draw_text_centered(draw, (px0 + px1) / 2, m_y1 - 24, m_val, metric_val_font, pal.ink)

        # Condition + H/L between temperature and metric pills
        info_x = temp_x + tw + 18
        info_max_w = max(80, m_x0 - info_x - 12)
        _draw_text_vcenter_left(
            draw,
            info_x,
            hero_cy - 14,
            truncate_text(draw, weather.condition, cond_font, info_max_w),
            cond_font,
            pal.ink,
        )
        if weather.forecast:
            today_fc = weather.forecast[0]
            hilo = f"H {round(today_fc.temp_max)}° · L {round(today_fc.temp_min)}°"
            if today_fc.precip_prob is not None:
                hilo += f" · {today_fc.precip_prob}%"
            _draw_text_vcenter_left(
                draw,
                info_x,
                hero_cy + 16,
                truncate_text(draw, hilo, hilo_font, info_max_w),
                hilo_font,
                pal.ink,
            )

        forecast_items = (
            weather.forecast[: design.forecast_days]
            if (design.show_weather_forecast and weather.forecast and design.forecast_days > 0)
            else []
        )

        # Today's Temperature Graph Card
        graph_top = hero_bottom + 12
        fc_height = 68 if forecast_items else 0
        graph_bottom = (EPD_HEIGHT - pad_y - fc_height - 12) if forecast_items else (EPD_HEIGHT - pad_y)
        self._draw_today_temp_graph(draw, weather, now, x0, graph_top, x1, graph_bottom, scale, pal)

        # Compact Iconless Forecast Preview Strip at bottom
        if forecast_items:
            fc_top = graph_bottom + 12
            fc_bottom = EPD_HEIGHT - pad_y
            gap = 10
            count = len(forecast_items)
            card_w = (x1 - x0 - gap * (count - 1)) // count

            day_font = get_font(int(13 * scale), bold=True)
            temp_fc_font = get_font(int(16 * scale), bold=True)
            cond_fc_font = get_font(int(12 * scale), bold=False)

            for idx, day in enumerate(forecast_items):
                cx0 = x0 + idx * (card_w + gap)
                cx1 = x1 if idx == count - 1 else (cx0 + card_w)
                is_today = idx == 0 and day.day_label.lower() == "today"

                draw.rounded_rectangle(
                    (cx0, fc_top, cx1, fc_bottom),
                    radius=14,
                    fill=WHITE if is_today else pal.soft_fill,
                    outline=pal.ink if is_today else pal.soft_outline,
                    width=2 if is_today else (1 if pal.soft_outline is not None else 0),
                )

                # Top row: Day label on left, temp range on right
                top_y = fc_top + 21
                _draw_text_vcenter_left(draw, cx0 + 12, top_y, day.day_label, day_font, pal.ink)
                temp_range = f"{round(day.temp_min)}°/{round(day.temp_max)}°"
                _draw_text_vcenter_right(draw, cx1 - 12, top_y, temp_range, temp_fc_font, pal.ink)

                # Bottom row: Short condition text + optional rain % (NO icons)
                bot_y = fc_bottom - 18
                pop_str = f"{day.precip_prob}%" if (day.precip_prob is not None and day.precip_prob >= 15) else ""
                pop_w = text_size(draw, pop_str, cond_fc_font)[0] + (8 if pop_str else 0)
                cond_short = truncate_text(draw, day.condition, cond_fc_font, (cx1 - cx0) - 24 - pop_w)
                _draw_text_vcenter_left(
                    draw,
                    cx0 + 12,
                    bot_y,
                    cond_short,
                    cond_fc_font,
                    pal.muted if is_today else pal.ink,
                )
                if pop_str:
                    _draw_text_vcenter_right(
                        draw,
                        cx1 - 12,
                        bot_y,
                        pop_str,
                        cond_fc_font,
                        pal.muted if is_today else pal.ink,
                    )

    def _draw_today_temp_graph(
        self,
        draw: ImageDraw.ImageDraw,
        weather: WeatherData,
        now: datetime,
        x0: int,
        y0: int,
        x1: int,
        y1: int,
        scale: float,
        pal: _Palette,
    ) -> None:
        """Draw a smooth 24-hour temperature curve for today with 4-gray area fill & now marker."""
        draw.rounded_rectangle(
            (x0, y0, x1, y1),
            radius=20,
            fill=WHITE,
            outline=pal.card_outline,
            width=2,
        )

        # Build 24 hourly points (use fetched hourly_today or fallback diurnal curve)
        pts: list[HourlyTempPoint] = list(weather.hourly_today)
        if len(pts) < 2:
            if weather.forecast:
                lo = weather.forecast[0].temp_min
                hi = weather.forecast[0].temp_max
            else:
                lo = weather.temperature - 3.0
                hi = weather.temperature + 3.0
            pts = [
                HourlyTempPoint(
                    hour=hr,
                    temp=round((lo + hi) / 2.0 + ((hi - lo) / 2.0) * math.sin((hr - 9.0) * math.pi / 12.0), 1),
                )
                for hr in range(24)
            ]

        pts.sort(key=lambda p: p.hour)
        temps = [p.temp for p in pts]
        raw_min, raw_max = min(temps), max(temps)
        span = max(4.0, raw_max - raw_min)
        y_min = math.floor(raw_min - span * 0.12)
        y_max = math.ceil(raw_max + span * 0.18)
        if y_max - y_min < 4:
            y_max = y_min + 4

        plot_x0 = x0 + 52
        plot_x1 = x1 - 24
        plot_y0 = y0 + 24
        plot_y1 = y1 - 28
        plot_w = max(1, plot_x1 - plot_x0)
        plot_h = max(1, plot_y1 - plot_y0)

        axis_font = get_font(int(12 * scale), bold=False)
        callout_font = get_font(int(12 * scale), bold=True)

        def map_x(hour_f: float) -> float:
            return plot_x0 + (max(0.0, min(23.0, hour_f)) / 23.0) * plot_w

        def map_y(temp_f: float) -> float:
            frac = (temp_f - y_min) / float(y_max - y_min)
            return plot_y1 - max(0.0, min(1.0, frac)) * plot_h

        # Horizontal gridlines & Y-axis labels (min, mid, max)
        y_mid = (y_min + y_max) / 2.0
        for val in (y_max, y_mid, y_min):
            gy = round(map_y(val))
            draw.line((plot_x0, gy, plot_x1, gy), fill=pal.divider, width=1)
            lbl = f"{round(val)}°"
            _draw_text_vcenter_right(draw, plot_x0 - 10, gy, lbl, axis_font, pal.muted)

        # Build curve screen coordinates
        coords = [(map_x(float(p.hour)), map_y(p.temp)) for p in pts]

        # Soft 4-gray filled area under curve
        if pal.is_4gray and len(coords) >= 2:
            poly = [(coords[0][0], plot_y1)] + coords + [(coords[-1][0], plot_y1)]
            draw.polygon([(round(px), round(py)) for px, py in poly], fill=LIGHT_GRAY)
            # Re-draw subtle white horizontal reference lines inside the shaded area for polish
            for val in (y_mid,):
                gy = round(map_y(val))
                draw.line((plot_x0, gy, plot_x1, gy), fill=WHITE, width=1)

        # Crisp baseline
        draw.line((plot_x0, plot_y1, plot_x1, plot_y1), fill=pal.card_outline, width=1)

        # X-axis hour markers & ticks
        for hr in (0, 4, 8, 12, 16, 20, 23):
            tx = round(map_x(float(hr)))
            draw.line((tx, plot_y1, tx, plot_y1 + 4), fill=pal.card_outline, width=1)
            _draw_text_centered(draw, tx, plot_y1 + 14, f"{hr:02d}:00", axis_font, pal.muted)

        # Temperature polyline curve
        if len(coords) >= 2:
            draw.line([(round(px), round(py)) for px, py in coords], fill=pal.ink, width=3, joint="curve")

        # Interpolate current time along today's hourly curve
        cur_hr = max(0.0, min(23.0, now.hour + now.minute / 60.0))
        hr_map = {p.hour: p.temp for p in pts}
        h_lo = max(0, min(23, int(math.floor(cur_hr))))
        h_hi = max(0, min(23, int(math.ceil(cur_hr))))
        t_lo = hr_map.get(h_lo, weather.temperature)
        t_hi = hr_map.get(h_hi, t_lo)
        frac_h = cur_hr - h_lo
        cur_t = t_lo + (t_hi - t_lo) * frac_h
        nx = round(map_x(cur_hr))
        ny = round(map_y(cur_t))

        # Dotted vertical line at current time
        for yy in range(ny + 7, plot_y1, 6):
            draw.line((nx, yy, nx, min(plot_y1, yy + 3)), fill=pal.ink, width=2)

        # Current time dot
        draw.ellipse((nx - 6, ny - 6, nx + 6, ny + 6), fill=pal.ink)
        draw.ellipse((nx - 2, ny - 2, nx + 2, ny + 2), fill=WHITE)

        # Floating temperature pill for current time (auto-positioned so it stays inside card)
        now_lbl = f"{round(weather.temperature)}°"
        nw, _ = text_size(draw, now_lbl, callout_font)
        pill_w = max(36, nw + 16)
        pill_h = 20
        px0 = max(plot_x0 + 2, min(plot_x1 - pill_w - 2, nx - pill_w // 2))
        py0 = ny - pill_h - 10
        if py0 < y0 + 6:
            py0 = ny + 10
        _draw_pill(
            draw,
            px0,
            py0,
            px0 + pill_w,
            py0 + pill_h,
            now_lbl,
            callout_font,
            fill=pal.ink,
            text_fill=WHITE,
            radius=10,
        )

    # ------------------------------------------------------------------
    # View 2: Calendar (Multi-column timeslot grid with spanning events)
    # ------------------------------------------------------------------
    def _draw_calendar_view(
        self,
        draw: ImageDraw.ImageDraw,
        design: ScreenDesignConfig,
        events: list[CalendarEvent],
        now: datetime,
        pal: _Palette,
    ) -> None:
        scale = design.font_scale
        pad_x = 18
        pad_y = 16
        x0, x1 = pad_x, EPD_WIDTH - pad_x
        y_bottom = EPD_HEIGHT - pad_y

        num_days = max(2, min(5, int(design.calendar_days)))
        base_date = now.date()
        days = [base_date + timedelta(days=i) for i in range(num_days)]
        day_index_map = {d: idx for idx, d in enumerate(days)}

        # Partition visible events into all-day vs timed per column
        all_day_by_col: list[list[CalendarEvent]] = [[] for _ in range(num_days)]
        timed_by_col: list[list[tuple[float, float, CalendarEvent]]] = [[] for _ in range(num_days)]

        start_hour = int(design.calendar_start_hour)
        end_hour = int(design.calendar_end_hour)
        if end_hour <= start_hour + 2:
            end_hour = min(24, start_hour + 12)

        for ev in events[: design.max_calendar_events]:
            ev_date = ev.start.date()
            if ev_date not in day_index_map:
                continue
            col_idx = day_index_map[ev_date]
            if ev.all_day:
                all_day_by_col[col_idx].append(ev)
            else:
                s_h = ev.start.hour + ev.start.minute / 60.0
                if ev.end and ev.end > ev.start:
                    if ev.end.date() > ev_date:
                        e_h = 24.0
                    else:
                        e_h = ev.end.hour + ev.end.minute / 60.0
                else:
                    e_h = min(24.0, s_h + 1.0)
                e_h = max(s_h + 0.35, min(24.0, e_h))
                timed_by_col[col_idx].append((s_h, e_h, ev))
                # Expand hour window automatically if an event falls outside defaults
                if s_h < start_hour:
                    start_hour = max(0, int(math.floor(s_h)))
                if e_h > end_hour:
                    end_hour = min(24, int(math.ceil(e_h)))

        gutter_w = 50
        col_gap = 10
        grid_x0 = x0 + gutter_w + 6
        col_w = (x1 - grid_x0 - col_gap * (num_days - 1)) // num_days

        hdr_font = get_font(int(14 * scale), bold=True)
        time_axis_font = get_font(int(11 * scale), bold=False, mono=True)
        allday_font = get_font(int(12 * scale), bold=True)
        ev_title_font = get_font(int(13 * scale), bold=True)
        ev_meta_font = get_font(int(11 * scale), bold=False)

        # Day Column Headers (y = pad_y .. pad_y + 32)
        hdr_h = 32
        for idx, d in enumerate(days):
            cx0 = grid_x0 + idx * (col_w + col_gap)
            cx1 = x1 if idx == num_days - 1 else (cx0 + col_w)
            is_today = idx == 0
            if num_days <= 3:
                lbl = f"Today · {d.strftime('%d %b')}" if is_today else d.strftime("%a · %d %b")
            else:
                lbl = f"Today {d.day}" if is_today else d.strftime("%a %d")
            _draw_pill(
                draw,
                cx0,
                pad_y,
                cx1,
                pad_y + hdr_h,
                truncate_text(draw, lbl, hdr_font, (cx1 - cx0) - 14),
                hdr_font,
                fill=pal.ink if is_today else pal.soft_fill,
                text_fill=WHITE if is_today else pal.ink,
                outline=None if is_today else pal.soft_outline,
                width=1,
                radius=12,
            )

        cur_top = pad_y + hdr_h + 8

        # Optional All-Day Strip (only when at least one visible day has all-day events)
        has_all_day = any(all_day_by_col)
        if has_all_day:
            ad_h = 26
            _draw_text_vcenter_right(draw, grid_x0 - 8, cur_top + ad_h / 2, "all-day", time_axis_font, pal.muted)
            for idx, ad_events in enumerate(all_day_by_col):
                cx0 = grid_x0 + idx * (col_w + col_gap)
                cx1 = x1 if idx == num_days - 1 else (cx0 + col_w)
                if not ad_events:
                    draw.rounded_rectangle(
                        (cx0, cur_top, cx1, cur_top + ad_h),
                        radius=9,
                        fill=WHITE,
                        outline=pal.divider,
                        width=1,
                    )
                else:
                    label = ad_events[0].title
                    if len(ad_events) > 1:
                        label = f"{label} (+{len(ad_events) - 1})"
                    _draw_pill(
                        draw,
                        cx0,
                        cur_top,
                        cx1,
                        cur_top + ad_h,
                        truncate_text(draw, label, allday_font, (cx1 - cx0) - 14),
                        allday_font,
                        fill=pal.muted if pal.is_4gray else pal.ink,
                        text_fill=WHITE,
                        radius=9,
                    )
            cur_top += ad_h + 8

        # Timed Grid Area
        grid_top = cur_top
        grid_bottom = y_bottom
        grid_h = max(60, grid_bottom - grid_top)
        total_hours = max(1, end_hour - start_hour)
        px_per_hour = grid_h / float(total_hours)

        def hour_to_y(h_val: float) -> float:
            clamped = max(float(start_hour), min(float(end_hour), h_val))
            return grid_top + (clamped - start_hour) * px_per_hour

        # Draw each rounded day column frame & hourly gridlines
        label_step = 1 if total_hours <= 10 else 2
        for idx in range(num_days):
            cx0 = grid_x0 + idx * (col_w + col_gap)
            cx1 = x1 if idx == num_days - 1 else (cx0 + col_w)
            draw.rounded_rectangle(
                (cx0, grid_top, cx1, grid_bottom),
                radius=14,
                fill=WHITE,
                outline=pal.card_outline,
                width=1,
            )
            for hr in range(start_hour + 1, end_hour):
                gy = round(hour_to_y(float(hr)))
                draw.line((cx0 + 4, gy, cx1 - 4, gy), fill=pal.divider, width=1)

        # Left time-axis hour labels
        for hr in range(start_hour, end_hour + 1):
            if (hr - start_hour) % label_step != 0 and hr != end_hour:
                continue
            gy = round(hour_to_y(float(hr)))
            # Keep top and bottom labels cleanly inside vertical bounds
            lbl_y = max(grid_top + 6, min(grid_bottom - 6, gy))
            _draw_text_vcenter_right(draw, grid_x0 - 8, lbl_y, f"{hr:02d}:00", time_axis_font, pal.muted)

        # Current time indicator bar inside Today's column (drawn behind event blocks so text stays crisp)
        now_h = now.hour + now.minute / 60.0
        now_y: Optional[int] = None
        if start_hour <= now_h <= end_hour:
            now_y = round(hour_to_y(now_h))
            draw.line((grid_x0 + 4, now_y, grid_x0 + col_w - 3, now_y), fill=pal.ink, width=2)

        # Draw spanning event blocks per column (with overlap lane support)
        ev_compact_title_font = get_font(int(12 * scale), bold=True)
        for idx in range(num_days):
            cx0 = grid_x0 + idx * (col_w + col_gap)
            cx1 = x1 if idx == num_days - 1 else (cx0 + col_w)
            inner_x0 = cx0 + 5
            inner_x1 = cx1 - 5
            inner_w = max(20, inner_x1 - inner_x0)

            laned = _assign_overlap_lanes(timed_by_col[idx])
            for s_h, e_h, ev, lane_idx, total_lanes in laned:
                lane_gap = 4 if total_lanes > 1 else 0
                lane_w = (inner_w - lane_gap * (total_lanes - 1)) // total_lanes
                bx0 = inner_x0 + lane_idx * (lane_w + lane_gap)
                bx1 = inner_x1 if lane_idx == total_lanes - 1 else (bx0 + lane_w)

                ey0 = round(hour_to_y(s_h)) + 1
                ey1 = round(hour_to_y(e_h)) - 1
                if ey1 - ey0 < 22:
                    ey1 = min(grid_bottom - 2, ey0 + 22)
                bh = ey1 - ey0

                # Modern rounded spanning event card with bold left accent bar
                draw.rounded_rectangle(
                    (bx0, ey0, bx1, ey1),
                    radius=9,
                    fill=pal.soft_fill,
                    outline=pal.ink,
                    width=2,
                )
                # Left accent bar inside rounded box
                accent_y0 = ey0 + 5
                accent_y1 = max(accent_y0 + 4, ey1 - 5)
                draw.rounded_rectangle((bx0 + 4, accent_y0, bx0 + 8, accent_y1), radius=2, fill=pal.ink)

                tx = bx0 + 13
                avail_w = max(20, (bx1 - 6) - tx)
                time_str = ev.start.strftime("%H:%M")
                if ev.end and ev.end > ev.start:
                    time_str += f"–{ev.end.strftime('%H:%M')}"

                if bh >= 52:
                    title_lines = wrap_text(draw, ev.title, ev_title_font, avail_w, max_lines=2)
                    ty = ey0 + 6
                    for tline in title_lines:
                        draw.text((tx, ty), tline, fill=pal.ink, font=ev_title_font)
                        ty += 15
                    meta = time_str
                    if design.show_event_location and ev.location and bh >= 66:
                        draw.text((tx, ty + 1), truncate_text(draw, meta, ev_meta_font, avail_w), fill=pal.ink, font=ev_meta_font)
                        draw.text(
                            (tx, ty + 15),
                            truncate_text(draw, ev.location, ev_meta_font, avail_w),
                            fill=pal.ink,
                            font=ev_meta_font,
                        )
                    else:
                        if design.show_event_location and ev.location:
                            meta = f"{time_str} · {ev.location}"
                        draw.text((tx, ty + 1), truncate_text(draw, meta, ev_meta_font, avail_w), fill=pal.ink, font=ev_meta_font)
                elif bh >= 34:
                    _draw_text_vcenter_left(
                        draw,
                        tx,
                        ey0 + bh * 0.33,
                        truncate_text(draw, ev.title, ev_title_font, avail_w),
                        ev_title_font,
                        pal.ink,
                    )
                    sub = f"{time_str} · {ev.location}" if (design.show_event_location and ev.location) else time_str
                    _draw_text_vcenter_left(
                        draw,
                        tx,
                        ey0 + bh * 0.72,
                        truncate_text(draw, sub, ev_meta_font, avail_w),
                        ev_meta_font,
                        pal.ink,
                    )
                else:
                    start_tag = ev.start.strftime("%H:%M")
                    st_w, _ = text_size(draw, start_tag, ev_meta_font)
                    _draw_text_vcenter_right(draw, bx1 - 7, ey0 + bh / 2, start_tag, ev_meta_font, pal.ink)
                    _draw_text_vcenter_left(
                        draw,
                        tx,
                        ey0 + bh / 2,
                        truncate_text(draw, ev.title, ev_compact_title_font, max(20, avail_w - st_w - 8)),
                        ev_compact_title_font,
                        pal.ink,
                    )

        # Draw current-time marker dot on left edge of Today's column (always visible on top)
        if now_y is not None:
            draw.ellipse((grid_x0 - 4, now_y - 4, grid_x0 + 4, now_y + 4), fill=pal.ink)

    # ------------------------------------------------------------------
    # View 3: Chores (Compact, readable list — NO checkboxes!)
    # ------------------------------------------------------------------
    def _draw_chores_view(
        self,
        draw: ImageDraw.ImageDraw,
        design: ScreenDesignConfig,
        tasks: list[TaskItem],
        pal: _Palette,
    ) -> None:
        scale = design.font_scale
        pad_x = 24
        pad_y = 20
        x0, x1 = pad_x, EPD_WIDTH - pad_x
        y_bottom = EPD_HEIGHT - pad_y

        pill_font = get_font(int(13 * scale), bold=True)
        pct_font = get_font(int(13 * scale), bold=True)
        item_font = get_font(int(16 * scale), bold=True)
        item_done_font = get_font(int(15 * scale), bold=False)
        note_font = get_font(int(13 * scale), bold=False)
        badge_font = get_font(int(11 * scale), bold=True)

        visible = [t for t in tasks if design.show_completed_chores or not t.completed]
        total = len(tasks)
        done = sum(1 for t in tasks if t.completed)
        remaining = total - done
        pct = int(round((done / total) * 100)) if total > 0 else 100

        # Compact Top Summary Strip (36px tall)
        strip_h = 36
        strip_y1 = pad_y + strip_h
        draw.rounded_rectangle(
            (x0, pad_y, x1, strip_y1),
            radius=13,
            fill=pal.soft_fill,
            outline=pal.soft_outline,
            width=1 if pal.soft_outline is not None else 0,
        )

        left_txt = f"{remaining} open"
        done_txt = f"{done} done"
        lw, _ = text_size(draw, left_txt, pill_font)
        dw, _ = text_size(draw, done_txt, pill_font)
        p1_w = lw + 20
        p2_w = dw + 20
        _draw_pill(
            draw,
            x0 + 8,
            pad_y + 6,
            x0 + 8 + p1_w,
            strip_y1 - 6,
            left_txt,
            pill_font,
            fill=pal.ink,
            text_fill=WHITE,
            radius=12,
        )
        _draw_pill(
            draw,
            x0 + 14 + p1_w,
            pad_y + 6,
            x0 + 14 + p1_w + p2_w,
            strip_y1 - 6,
            done_txt,
            pill_font,
            fill=WHITE,
            text_fill=pal.ink,
            outline=pal.soft_outline,
            width=1,
            radius=12,
        )

        _draw_text_vcenter_right(draw, x1 - 14, pad_y + strip_h / 2, f"{pct}%", pct_font, pal.ink)
        bar_x1 = x1 - 56
        bar_x0 = max(x0 + 26 + p1_w + p2_w, bar_x1 - 210)
        bar_cy = pad_y + strip_h // 2
        _draw_progress_bar(draw, bar_x0, bar_cy - 5, bar_x1, bar_cy + 5, done / total if total > 0 else 1.0, pal)

        list_top = strip_y1 + 12

        if not visible:
            card_x0, card_y0, card_x1, card_y1 = 170, list_top + 60, EPD_WIDTH - 170, y_bottom - 60
            draw.rounded_rectangle(
                (card_x0, card_y0, card_x1, card_y1),
                radius=22,
                fill=pal.soft_fill,
                outline=pal.soft_outline,
                width=2 if pal.soft_outline is not None else 0,
            )
            _draw_text_centered(
                draw,
                EPD_WIDTH / 2,
                (card_y0 + card_y1) / 2,
                "All done for today",
                get_font(int(21 * scale), bold=True),
                pal.ink,
            )
            return

        # Compact single-column list fits ~9 items; auto-switches to 2 columns if > 9 items
        use_two_cols = len(visible) > 9
        col_gap = 14
        col_w = ((x1 - x0 - col_gap) // 2) if use_two_cols else (x1 - x0)
        col_xs = [x0, x0 + col_w + col_gap] if use_two_cols else [x0]

        row_h = 38
        row_gap = 6
        col_idx = 0
        cur_y = list_top

        for task in visible[: design.max_chores_display]:
            if cur_y + row_h > y_bottom:
                if use_two_cols and col_idx == 0:
                    col_idx = 1
                    cur_y = list_top
                else:
                    break

            cx0 = col_xs[col_idx]
            cx1 = cx0 + col_w
            mid_y = cur_y + row_h / 2

            # Clean rounded compact row (no checkbox!)
            if task.completed:
                draw.rounded_rectangle(
                    (cx0, cur_y, cx1, cur_y + row_h),
                    radius=11,
                    fill=pal.soft_fill,
                    outline=pal.soft_outline,
                    width=1 if pal.soft_outline is not None else 0,
                )
                # Subtle hollow dot for completed item
                draw.ellipse((cx0 + 13, round(mid_y) - 3, cx0 + 19, round(mid_y) + 3), outline=pal.ink, width=1)
            else:
                draw.rounded_rectangle(
                    (cx0, cur_y, cx1, cur_y + row_h),
                    radius=11,
                    fill=WHITE,
                    outline=pal.card_outline,
                    width=1,
                )
                # Crisp solid bullet dot for active item
                draw.ellipse((cx0 + 13, round(mid_y) - 3, cx0 + 19, round(mid_y) + 3), fill=pal.ink)

            badge_text = ""
            if design.show_chore_source_badge:
                badge_map = {
                    "webhook": "iCloud",
                    "pyicloud": "iCloud",
                    "caldav": "iCloud",
                    "telegram": "Telegram",
                    "local": task.recurrence.capitalize(),
                }
                badge_text = badge_map.get(task.source, task.source)
                if task.due_time:
                    badge_text = f"{task.due_time} · {badge_text}"

            badge_w = 0
            if badge_text:
                bw, _ = text_size(draw, badge_text, badge_font)
                badge_w = min(132, bw + 18)
                bh = 22
                by0 = cur_y + (row_h - bh) // 2
                _draw_pill(
                    draw,
                    cx1 - 9 - badge_w,
                    by0,
                    cx1 - 9,
                    by0 + bh,
                    truncate_text(draw, badge_text, badge_font, badge_w - 10),
                    badge_font,
                    fill=WHITE if task.completed else pal.soft_fill,
                    text_fill=pal.ink,
                    outline=pal.soft_outline,
                    width=1,
                    radius=10,
                )

            tx = cx0 + 30
            avail_w = max(50, (cx1 - (badge_w + 18 if badge_w else 12)) - tx)
            active_font = item_done_font if task.completed else item_font
            title_txt = truncate_text(draw, task.title, active_font, avail_w)
            _draw_text_vcenter_left(draw, tx, mid_y, title_txt, active_font, pal.ink)

            tw, _ = text_size(draw, title_txt, active_font)
            if task.completed and title_txt:
                draw.line((tx, round(mid_y), tx + tw, round(mid_y)), fill=pal.ink, width=2)

            # Inline muted notes if space allows (keeps each row single-line & super compact!)
            if task.notes and not use_two_cols:
                rem_w = avail_w - tw - 14
                if rem_w > 70:
                    note_txt = truncate_text(draw, f"·  {task.notes}", note_font, rem_w)
                    _draw_text_vcenter_left(
                        draw,
                        tx + tw + 10,
                        mid_y + 1,
                        note_txt,
                        note_font,
                        pal.ink if task.completed else pal.muted,
                    )

            cur_y += row_h + row_gap

    # ------------------------------------------------------------------
    # View 4: System Status & Diagnostics (rounded dashboard cards)
    # ------------------------------------------------------------------
    def _draw_system_status_view(
        self,
        draw: ImageDraw.ImageDraw,
        design: ScreenDesignConfig,
        diagnostics: Optional[SystemDiagnostics],
        pal: _Palette,
    ) -> None:
        scale = design.font_scale
        pad_x = 26
        pad_y = 22
        x0, x1 = pad_x, EPD_WIDTH - pad_x
        y_bottom = EPD_HEIGHT - pad_y

        badge_font = get_font(int(12 * scale), bold=True)
        label_font = get_font(int(13 * scale), bold=False)
        val_font = get_font(int(13 * scale), bold=True)
        mono_font = get_font(int(13 * scale), bold=False, mono=True)
        tag_font = get_font(int(11 * scale), bold=True)

        if not diagnostics:
            draw.rounded_rectangle(
                (x0, pad_y, x1, y_bottom),
                radius=22,
                fill=pal.soft_fill,
                outline=pal.soft_outline,
                width=2 if pal.soft_outline is not None else 0,
            )
            _draw_text_centered(
                draw,
                EPD_WIDTH / 2,
                EPD_HEIGHT / 2,
                "System diagnostics unavailable",
                get_font(int(20 * scale), bold=True),
                pal.muted,
            )
            return

        card_top = pad_y
        card_h = 228
        card_bottom = card_top + card_h
        gap = 14
        card_w = (x1 - x0 - gap * 2) // 3

        # --- Card 1: Host & Resource Bars ---
        c1_x0 = x0
        c1_x1 = c1_x0 + card_w
        draw.rounded_rectangle(
            (c1_x0, card_top, c1_x1, card_bottom),
            radius=18,
            fill=pal.soft_fill,
            outline=pal.soft_outline,
            width=2 if pal.soft_outline is not None else 0,
        )
        host_txt = truncate_text(draw, diagnostics.hostname, badge_font, card_w - 92)
        hw, _ = text_size(draw, host_txt, badge_font)
        _draw_pill(
            draw,
            c1_x0 + 14,
            card_top + 14,
            c1_x0 + 14 + hw + 18,
            card_top + 38,
            host_txt,
            badge_font,
            fill=pal.ink,
            text_fill=WHITE,
            radius=12,
        )
        _draw_text_vcenter_right(
            draw,
            c1_x1 - 14,
            card_top + 26,
            _format_uptime(diagnostics.uptime_seconds),
            val_font,
            pal.ink,
        )
        _draw_text_vcenter_left(
            draw,
            c1_x0 + 16,
            card_top + 54,
            truncate_text(draw, diagnostics.platform, label_font, card_w - 32),
            label_font,
            pal.ink,
        )

        resources = [
            ("CPU", diagnostics.cpu_percent),
            ("RAM", diagnostics.memory_percent),
            ("Disk", diagnostics.disk_percent),
        ]
        ry = card_top + 74
        for r_label, r_pct in resources:
            _draw_text_vcenter_left(draw, c1_x0 + 16, ry + 7, r_label, label_font, pal.ink)
            _draw_text_vcenter_right(draw, c1_x1 - 16, ry + 7, f"{r_pct:.0f}%", val_font, pal.ink)
            _draw_progress_bar(draw, c1_x0 + 16, ry + 18, c1_x1 - 16, ry + 27, r_pct / 100.0, pal)
            ry += 38

        if diagnostics.cpu_temp_c is not None:
            _draw_pill(
                draw,
                c1_x0 + 14,
                card_bottom - 34,
                c1_x1 - 14,
                card_bottom - 12,
                f"CPU Temp  {diagnostics.cpu_temp_c:.1f}°C",
                val_font,
                fill=WHITE,
                text_fill=pal.ink,
                outline=pal.soft_outline,
                width=1,
                radius=11,
            )

        # --- Card 2: Network & Hardware ---
        c2_x0 = c1_x1 + gap
        c2_x1 = c2_x0 + card_w
        draw.rounded_rectangle(
            (c2_x0, card_top, c2_x1, card_bottom),
            radius=18,
            fill=pal.soft_fill,
            outline=pal.soft_outline,
            width=2 if pal.soft_outline is not None else 0,
        )
        _draw_pill(
            draw,
            c2_x0 + 14,
            card_top + 14,
            c2_x0 + 106,
            card_top + 38,
            "HARDWARE",
            badge_font,
            fill=pal.ink,
            text_fill=WHITE,
            radius=12,
        )

        printer_short = (diagnostics.printer_ip or "mock").replace("/dev/", "")
        hw_rows = [
            ("Wi-Fi", diagnostics.wifi_ip, None),
            ("Display", _shorten_backend(diagnostics.display_backend), None),
            ("Printer", printer_short, "OK" if diagnostics.printer_reachable else "OFF"),
            ("Telegram", "Bot", "ON" if diagnostics.telegram_running else "OFF"),
        ]
        hy = card_top + 48
        row_h = 37
        for h_lbl, h_val, status_tag in hw_rows:
            draw.rounded_rectangle(
                (c2_x0 + 12, hy, c2_x1 - 12, hy + row_h),
                radius=11,
                fill=WHITE,
                outline=pal.soft_outline,
                width=1 if pal.soft_outline is not None else 0,
            )
            mid_y = hy + row_h / 2
            _draw_text_vcenter_left(draw, c2_x0 + 22, mid_y, h_lbl, label_font, pal.muted)
            if status_tag is not None:
                is_ok = status_tag in ("OK", "ON")
                tag_w = 40
                _draw_pill(
                    draw,
                    c2_x1 - 18 - tag_w,
                    hy + 8,
                    c2_x1 - 18,
                    hy + row_h - 8,
                    status_tag,
                    tag_font,
                    fill=pal.ink if is_ok else pal.soft_fill,
                    text_fill=WHITE if is_ok else pal.muted,
                    outline=None if is_ok else pal.card_outline,
                    width=1,
                    radius=10,
                )
                if h_lbl == "Printer":
                    val_max_w = (c2_x1 - 24 - tag_w) - (c2_x0 + 74)
                    _draw_text_vcenter_right(
                        draw,
                        c2_x1 - 24 - tag_w,
                        mid_y,
                        truncate_text(draw, h_val.split(":")[0], val_font, max(20, val_max_w)),
                        val_font,
                        pal.ink,
                    )
            else:
                val_max_w = (c2_x1 - 22) - (c2_x0 + 78)
                _draw_text_vcenter_right(
                    draw,
                    c2_x1 - 22,
                    mid_y,
                    truncate_text(draw, h_val, val_font, max(40, val_max_w)),
                    val_font,
                    pal.ink,
                )
            hy += row_h + 7

        # --- Card 3: Sync & Print Schedule ---
        c3_x0 = c2_x1 + gap
        c3_x1 = x1
        draw.rounded_rectangle(
            (c3_x0, card_top, c3_x1, card_bottom),
            radius=18,
            fill=pal.soft_fill,
            outline=pal.soft_outline,
            width=2 if pal.soft_outline is not None else 0,
        )
        _draw_pill(
            draw,
            c3_x0 + 14,
            card_top + 14,
            c3_x0 + 104,
            card_top + 38,
            "SCHEDULE",
            badge_font,
            fill=pal.ink,
            text_fill=WHITE,
            radius=12,
        )

        inner_top = card_top + 48
        inner_bot = card_bottom - 12
        draw.rounded_rectangle(
            (c3_x0 + 12, inner_top, c3_x1 - 12, inner_bot),
            radius=12,
            fill=WHITE,
            outline=pal.soft_outline,
            width=1 if pal.soft_outline is not None else 0,
        )
        sync_rows = [
            ("Weather", diagnostics.last_weather_sync or "—"),
            ("Calendar", diagnostics.last_calendar_sync or "—"),
            ("Tasks", diagnostics.last_tasks_sync or "Local"),
            ("Last Print", diagnostics.last_morning_print or "None"),
            ("Next Print", diagnostics.next_morning_print or "Off"),
        ]
        s_step = (inner_bot - inner_top) / len(sync_rows)
        for idx, (s_lbl, s_val) in enumerate(sync_rows):
            cy = inner_top + s_step * (idx + 0.5)
            _draw_text_vcenter_left(draw, c3_x0 + 22, cy, s_lbl, label_font, pal.muted)
            _draw_text_vcenter_right(
                draw,
                c3_x1 - 22,
                cy,
                truncate_text(draw, s_val, val_font, (c3_x1 - c3_x0) - 120),
                val_font,
                pal.ink,
            )
            if idx < len(sync_rows) - 1:
                ly = round(inner_top + s_step * (idx + 1))
                draw.line((c3_x0 + 22, ly, c3_x1 - 22, ly), fill=pal.divider, width=1)

        # --- Bottom Card: Recent Warnings & Errors ---
        err_top = card_bottom + 14
        draw.rounded_rectangle(
            (x0, err_top, x1, y_bottom),
            radius=18,
            fill=WHITE,
            outline=pal.card_outline,
            width=2,
        )

        err_count = len(diagnostics.recent_errors)
        status_pill_txt = "ALL NOMINAL" if err_count == 0 else f"{err_count} ISSUE{'S' if err_count != 1 else ''}"
        spw, _ = text_size(draw, status_pill_txt, badge_font)
        _draw_pill(
            draw,
            x0 + 16,
            err_top + 14,
            x0 + 16 + spw + 22,
            err_top + 38,
            status_pill_txt,
            badge_font,
            fill=pal.soft_fill if err_count == 0 else pal.ink,
            text_fill=pal.ink if err_count == 0 else WHITE,
            outline=pal.soft_outline if err_count == 0 else None,
            width=1,
            radius=12,
        )

        ey = err_top + 50
        if not diagnostics.recent_errors:
            _draw_text_centered(
                draw,
                EPD_WIDTH / 2,
                (ey + y_bottom) / 2 - 4,
                "No warnings or error messages recorded.",
                get_font(int(16 * scale), bold=False),
                pal.muted,
            )
            return

        for rec in diagnostics.recent_errors[: design.max_status_errors]:
            if ey + 24 > y_bottom - 10:
                break
            is_warn = rec.level == "WARNING"
            tag = "WARN" if is_warn else "ERR"
            _draw_pill(
                draw,
                x0 + 16,
                ey,
                x0 + 68,
                ey + 20,
                tag,
                tag_font,
                fill=pal.soft_fill if is_warn else pal.ink,
                text_fill=pal.ink if is_warn else WHITE,
                outline=pal.card_outline if is_warn else None,
                width=1,
                radius=9,
            )
            ts = rec.timestamp.strftime("%H:%M:%S")
            msg_line = f"{ts}  {rec.component}: {rec.message}"
            wrapped = wrap_text(draw, msg_line, mono_font, (x1 - x0) - 96, max_lines=2)
            for w_idx, wline in enumerate(wrapped):
                if ey + 18 > y_bottom - 8:
                    break
                if w_idx == 0:
                    _draw_text_vcenter_left(draw, x0 + 78, ey + 10, wline, mono_font, pal.ink)
                    ey += 22
                else:
                    _draw_text_vcenter_left(draw, x0 + 78, ey + 8, wline, mono_font, pal.muted)
                    ey += 19
            ey += 5
