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


def test_morning_receipt_template_body_weather_graph_and_ascii() -> None:
    from datetime import datetime

    renderer = ReceiptRenderer()
    # Default morning config synthesizes template body including the weather graph
    default_cfg = ReceiptDesignConfig()
    assert default_cfg.body is not None
    assert "{{weather days=1}}" in default_cfg.body
    assert "{{calendar days=1 day=today heading=false}}" in default_cfg.body
    assert "{{reminders day=today}}" in default_cfg.body

    default_rendered = renderer.render_morning_receipt(
        design=default_cfg,
        weather=build_mock_weather(WeatherConfig(location_name="Berlin")),
        events=build_sample_events(),
        tasks=_sample_tasks(),
        printer_width_px=576,
        now=datetime(2026, 12, 22, 8, 0),
    )
    assert default_rendered.image.mode == "1"
    assert "Today: 00h:" in default_rendered.plain_text
    assert "Water plants" in default_rendered.plain_text

    # Custom morning template body with ASCII art, standalone {{weather_graph}},
    # {{weather graph=false}}, {{chores}}, weather placeholders, empty=, and divider_style="none"
    custom_cfg = ReceiptDesignConfig(
        header_title="RISE & SHINE ({location_label})",
        header_subtitle="{weekday} · {weather_temp} {weather_condition}",
        divider_style="none",
        checkbox_style="brackets",
        body=(
            "```\n  /\\_/\\\n ( o.o )\n```\n"
            "^ Coffee first! ({weather_min} - {weather_max})\n"
            "# GRAPH ONLY\n"
            '{{weather_graph title="TEMPERATUR HEUTE"}}\n'
            "# TEXT WEATHER\n"
            "{{weather days=2 graph=false}}\n"
            "# CALENDAR\n"
            '{{calendar days=1 heading=false empty="Keine Termine"}}\n'
            "# CHORES\n"
            "{{chores day=today}}\n"
        ),
    )
    custom_rendered = renderer.render_morning_receipt(
        design=custom_cfg,
        weather=build_mock_weather(WeatherConfig(location_name="Munich"), forecast_days=3),
        events=[],
        tasks=_sample_tasks(),
        printer_width_px=576,
        now=datetime(2026, 12, 22, 8, 0),
    )
    assert custom_rendered.image.mode == "1"
    assert "RISE & SHINE (Munich)" in custom_rendered.plain_text
    assert "Tuesday · 18°C Partly Cloudy" in custom_rendered.plain_text
    assert "( o.o )" in custom_rendered.plain_text
    assert "Coffee first! (12°C - 20°C)" in custom_rendered.plain_text
    assert "Today: 00h:" in custom_rendered.plain_text
    assert "[2-DAY FORECAST]" in custom_rendered.plain_text
    assert "Keine Termine" in custom_rendered.plain_text
    assert "[ ] Water plants" in custom_rendered.plain_text
    assert "[X] Buy coffee beans" in custom_rendered.plain_text


def test_legacy_morning_config_migrates_sections_into_body() -> None:
    legacy_json = """
    {
        "receipt": {
            "header_title": "OLD MORNING",
            "section_order": ["notes", "weather", "chores", "calendar"],
            "show_weather": true,
            "show_calendar": false,
            "show_chores": true,
            "show_notes": true,
            "custom_note": "Stay focused!"
        }
    }
    """
    cfg = AppConfig.model_validate_json(legacy_json)
    assert cfg.receipt.body is not None
    assert "Stay focused!" in cfg.receipt.body
    assert "{{weather days=1}}" in cfg.receipt.body
    assert "{{reminders day=today}}" in cfg.receipt.body
    assert "{{calendar" not in cfg.receipt.body
    assert cfg.receipt.body.index("Stay focused!") < cfg.receipt.body.index("{{weather")


@pytest.mark.parametrize(
    "border_style",
    ["solid", "dotted", "dashed", "double", "rounded", "horizontal", "none"],
)
def test_receipt_table_all_border_styles_and_fills(border_style: str) -> None:
    from datetime import datetime
    from src.hardware.printer import GS_L_PRINT_BUFFERED, build_native_receipt_payload

    design = ReceiptDesignConfig(
        header_title="TABLE TEST",
        show_date=False,
        divider_style="none",
        body=(
            f"{{{{table border={border_style} header=black stripe=light}}}}\n"
            "| Metric | Value | Status |\n"
            "| :--- | :---: | ---: |\n"
            "| Temp | {weather_temp} | [light bold] OK |\n"
            "| Focus | Deep Work | [medium] Active |\n"
            "| Tasks | [ ] Check mail | [hatch right] 2 left |\n"
            "| Alert | [black center] HIGH | [white] Done |\n"
        ),
    )
    rendered = ReceiptRenderer().render_morning_receipt(
        design=design,
        weather=build_mock_weather(WeatherConfig(location_name="Berlin")),
        events=[],
        tasks=[],
        printer_width_px=512,
        now=datetime(2026, 12, 24, 9, 0),
    )
    assert rendered.image.mode == "1"
    assert rendered.image.width == 512
    assert rendered.image.height >= 160
    assert "Metric" in rendered.plain_text
    assert "18°C" in rendered.plain_text
    # Literal checkbox `[ ]` inside a cell is preserved untouched (not eaten as a style tag)
    assert "[ ] Check mail" in rendered.plain_text
    assert "HIGH" in rendered.plain_text

    # Native ESC/POS embeds the crisp table bitmap via buffered GS ( L
    native = build_native_receipt_payload(rendered.escpos_ops, target_width_px=512)
    assert GS_L_PRINT_BUFFERED in native


def test_standalone_markdown_table_and_custom_widths() -> None:
    from datetime import datetime

    design = ReceiptDesignConfig(
        header_title="",
        show_date=False,
        divider_style="none",
        body=(
            "| Item | Qty | Price |\n"
            "| :--- | :---: | ---: |\n"
            "| Espresso \\| Double | 2 | 6.00 |\n"
            "| Croissant | 1 | 3.20 |\n"
            "\n"
            "{{table border=none header=none fill=light widths=1,2 size=small}}\n"
            "| [bold] Note | Borderless shaded summary row |\n"
        ),
    )
    rendered = ReceiptRenderer().render_morning_receipt(
        design=design,
        weather=None,
        events=[],
        tasks=[],
        printer_width_px=576,
        now=datetime(2026, 12, 24, 9, 0),
    )
    assert rendered.image.mode == "1"
    assert "Espresso | Double" in rendered.plain_text
    assert "Borderless shaded summary row" in rendered.plain_text


def test_empty_table_cells_and_tictactoe_game_grids() -> None:
    from datetime import datetime

    # 1. Classic Tic-Tac-Toe empty square grid with inner-only # borders
    ttt = ReceiptDesignConfig(
        header_title="TIC TAC TOE",
        show_date=False,
        divider_style="none",
        body=(
            "{{table border=solid grid=inner square=true width=360 header=none}}\n\n"
            "|   |   |   |\n"
            "|   |   |   |\n"
            "|   |   |   |\n"
        ),
    )
    res_ttt = ReceiptRenderer().render_morning_receipt(
        design=ttt, weather=None, events=[], tasks=[], printer_width_px=512, now=datetime(2026, 12, 24, 9, 0)
    )
    assert res_ttt.image.mode == "1"
    assert res_ttt.image.height >= 360  # 3 square rows (~120px each) + header
    # Inner borders are genuinely drawn (non-white pixels)
    black_pixels = sum(1 for p in res_ttt.image.getdata() if p == 0)
    assert black_pixels > 1500

    # 2. Unframed empty pipe rows + repeated separators + shorthand cols/rows
    shorthand = ReceiptDesignConfig(
        header_title="",
        show_date=False,
        divider_style="none",
        body=(
            "{{table border=solid square=true cols=3 rows=3 header=none}}\n\n"
            "  |   |  \n"
            "---|---|---\n"
            "  |   |  \n"
            "---|---|---\n"
            "  |   |  \n"
        ),
    )
    res_short = ReceiptRenderer().render_morning_receipt(
        design=shorthand, weather=None, events=[], tasks=[], printer_width_px=512, now=datetime(2026, 12, 24, 9, 0)
    )
    assert res_short.image.mode == "1"
    assert res_short.image.height >= 300


@pytest.mark.parametrize("shape", ["square", "round", "free", "diamond", "hex"])
@pytest.mark.parametrize("difficulty", ["easy", "medium", "hard", "expert"])
def test_maze_generator_all_shapes_and_difficulties(shape: str, difficulty: str) -> None:
    from datetime import datetime
    from src.hardware.printer import GS_L_PRINT_BUFFERED, build_native_receipt_payload

    design = ReceiptDesignConfig(
        header_title="MAZE",
        show_date=False,
        divider_style="none",
        body=f"{{{{maze shape={shape} difficulty={difficulty} seed=42 solution=true}}}}",
    )
    rendered = ReceiptRenderer().render_morning_receipt(
        design=design,
        weather=None,
        events=[],
        tasks=[],
        printer_width_px=512,
        now=datetime(2026, 12, 24, 9, 0),
    )
    assert rendered.image.mode == "1"
    assert rendered.image.width == 512
    assert rendered.image.height >= 260
    assert f"{shape.upper()} MAZE" in rendered.plain_text
    assert difficulty.upper() in rendered.plain_text
    native = build_native_receipt_payload(rendered.escpos_ops, target_width_px=512)
    assert GS_L_PRINT_BUFFERED in native
