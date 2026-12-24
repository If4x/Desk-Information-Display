"""Unit tests for 800x480 ePaper screen renderer (all 4 views, 4-gray & 1-bit) and 80mm receipt renderer."""

from __future__ import annotations

from io import BytesIO

import pytest
from PIL import Image

from src.hardware.display import (
    EPD_HEIGHT,
    EPD_WIDTH,
    GRAY_BLACK,
    GRAY_DARK,
    GRAY_LIGHT,
    GRAY_WHITE,
)
from src.models import (
    AppConfig,
    DitherMethod,
    ErrorRecord,
    ReceiptDesignConfig,
    ScreenDesignConfig,
    ScreenView,
    SystemDiagnostics,
    TaskItem,
    WeatherConfig,
)
from src.rendering.receipt_renderer import ReceiptRenderer
from src.rendering.screen_renderer import ScreenRenderer
from src.services.icloud_calendar import build_sample_events
from src.services.weather import build_mock_weather


def _sample_tasks() -> list[TaskItem]:
    return [
        TaskItem(id="1", title="Water plants", notes="Desk & window", source="local", recurrence="daily", completed=False),
        TaskItem(id="2", title="Buy coffee beans", source="webhook", due_time="10:30", completed=True),
    ]


def _sample_diagnostics() -> SystemDiagnostics:
    return SystemDiagnostics(
        hostname="desk-pi",
        platform="Linux 6.6",
        uptime_seconds=7420,
        cpu_percent=12.0,
        memory_percent=38.0,
        disk_percent=24.0,
        cpu_temp_c=44.5,
        wifi_ip="192.168.1.50",
        printer_ip="192.168.10.2:9100",
        printer_reachable=True,
        printer_backend="escpos_network",
        display_backend="waveshare_epd7in5_v2",
        telegram_running=True,
        last_weather_sync="08:00",
        last_calendar_sync="08:00",
        next_morning_print="Tomorrow 07:00",
        recent_errors=[ErrorRecord(component="calendar", level="WARNING", message="Using sample events")],
    )


@pytest.mark.parametrize(
    "view",
    [ScreenView.WEATHER, ScreenView.CALENDAR, ScreenView.CHORES, ScreenView.SYSTEM_STATUS],
)
@pytest.mark.parametrize("grayscale_mode", ["4gray", "1bit"])
def test_screen_renderer_all_views(view: ScreenView, grayscale_mode: str) -> None:
    renderer = ScreenRenderer()
    design = ScreenDesignConfig()
    img = renderer.render(
        view=view,
        design=design,
        weather=build_mock_weather(WeatherConfig()),
        events=build_sample_events(),
        tasks=_sample_tasks(),
        diagnostics=_sample_diagnostics(),
        grayscale_mode=grayscale_mode,  # type: ignore[arg-type]
    )
    assert img.size == (EPD_WIDTH, EPD_HEIGHT)
    colors = {c for _, c in (img.getcolors() or [])}
    if grayscale_mode == "4gray":
        assert img.mode == "L"
        assert colors.issubset({GRAY_BLACK, GRAY_DARK, GRAY_LIGHT, GRAY_WHITE})
        assert GRAY_BLACK in colors and GRAY_WHITE in colors
        assert GRAY_LIGHT in colors or GRAY_DARK in colors
    else:
        assert img.mode == "1"
        assert 0 in colors and 255 in colors


def test_legacy_screen_config_loads_cleanly() -> None:
    legacy_json = """
    {
        "screen": {
            "title_text": "DESK DISPLAY",
            "invert_header": true,
            "show_footer": true,
            "footer_text": "Press button to switch view",
            "weather_position": "left",
            "chores_title": "OLD CHORES",
            "status_title": "OLD STATUS",
            "date_format": "%d.%m.%Y",
            "forecast_days": 3
        }
    }
    """
    cfg = AppConfig.model_validate_json(legacy_json)
    assert cfg.screen.date_format == "%d.%m.%Y"
    assert cfg.screen.forecast_days == 3
    assert cfg.hardware.display_grayscale_mode == "4gray"
    assert cfg.hardware.printer_serial_port == "auto"
    assert cfg.hardware.printer_baudrate == 38400
    assert cfg.hardware.printer_width_px == 512


def test_calendar_overlapping_events_and_many_chores() -> None:
    from datetime import datetime, time
    from src.models import CalendarEvent

    now = datetime(2026, 12, 22, 11, 0)
    today = now.date()
    overlapping = [
        CalendarEvent(title="Meeting A", start=datetime.combine(today, time(10, 0)), end=datetime.combine(today, time(11, 30))),
        CalendarEvent(title="Meeting B", start=datetime.combine(today, time(10, 30)), end=datetime.combine(today, time(12, 0))),
    ]
    many_chores = [
        TaskItem(id=f"c-{i}", title=f"Chore #{i}", notes="Details", source="local", recurrence="daily", completed=(i < 2))
        for i in range(12)
    ]
    renderer = ScreenRenderer()
    cal_img = renderer.render(ScreenView.CALENDAR, ScreenDesignConfig(), None, overlapping, [], None, now=now)
    chores_img = renderer.render(ScreenView.CHORES, ScreenDesignConfig(max_chores_display=15), None, [], many_chores, None, now=now)
    assert cal_img.size == (EPD_WIDTH, EPD_HEIGHT)
    assert chores_img.size == (EPD_WIDTH, EPD_HEIGHT)


def test_morning_receipt_renderer_custom_order() -> None:
    renderer = ReceiptRenderer()
    design = ReceiptDesignConfig(
        header_title="TEST BRIEFING",
        divider_style="double",
        checkbox_style="circle",
        section_order=["chores", "calendar", "weather", "notes"],
    )
    rendered = renderer.render_morning_receipt(
        design=design,
        weather=build_mock_weather(WeatherConfig()),
        events=build_sample_events(),
        tasks=_sample_tasks(),
        printer_width_px=576,
    )
    assert rendered.image.mode == "1"
    assert rendered.image.width == 576
    assert rendered.image.height > 250
    assert "TEST BRIEFING" in rendered.plain_text
    assert "Water plants" in rendered.plain_text


def test_text_and_image_receipt_renderers() -> None:
    renderer = ReceiptRenderer()
    text_res = renderer.render_text_receipt("Hello from Telegram!\nSecond line with ümlauts äöüß.", sender="Tester")
    assert text_res.image.mode == "1"
    assert text_res.image.width == 576

    sample = Image.new("RGB", (300, 200), (120, 180, 90))
    buf = BytesIO()
    sample.save(buf, format="PNG")
    img_res = renderer.render_image_receipt(
        buf.getvalue(),
        caption="Test photo",
        sender="Tester",
        dither=DitherMethod.ATKINSON,
    )
    assert img_res.image.mode == "1"
    assert img_res.image.width == 576
    assert img_res.image.height > 200


@pytest.mark.parametrize("font_scale", [0.75, 1.0, 1.4])
@pytest.mark.parametrize("with_hourly", [True, False])
def test_weather_command_receipt_includes_temperature_graph(font_scale: float, with_hourly: bool) -> None:
    from datetime import datetime
    from src.models import CommandTemplate
    from src.services.command_templates import TemplateRenderContext

    weather = build_mock_weather(WeatherConfig(location_name="Stuttgart", unit="C"), forecast_days=1)
    if not with_hourly:
        weather.hourly_today = []

    tpl = CommandTemplate(
        id="tpl-weather",
        command="weather",
        name="Weather Report",
        header_title="WEATHER REPORT",
        header_subtitle="{location_label}",
        font_scale=font_scale,
        body="{{weather days={days} location={location}}}",
    )
    ctx = TemplateRenderContext(
        template=tpl,
        values={"location_label": "Stuttgart", "days": "1", "location": ""},
        weather_blocks={"{{weather days={days} location={location}}}": weather},
        reminders_blocks={},
        calendar_blocks={},
    )
    rendered = ReceiptRenderer().render_command_template_receipt(
        ctx=ctx,
        printer_width_px=576,
        now=datetime(2026, 12, 22, 14, 30),
    )
    assert rendered.image.mode == "1"
    assert rendered.image.width == 576
    # Graph adds ~185-255px to the weather receipt compared to text-only (~175px at 0.75x)
    assert rendered.image.height >= 360
    assert "Today: 00h:" in rendered.plain_text
    assert "12h:" in rendered.plain_text
