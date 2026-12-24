"""Unit tests for raw ESC/POS Epson TM-T88IV serial driver (Windows COM & Linux tty)."""

from __future__ import annotations

from io import BytesIO
import sys
import types
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from src.hardware import printer as printer_mod
from src.hardware.printer import (
    ESC_ALIGN_CENTER,
    ESC_ALIGN_LEFT,
    ESC_BOLD_OFF,
    ESC_BOLD_ON,
    ESC_CODEPAGE_CP1252,
    ESC_FONT_A,
    ESC_FONT_B,
    ESC_INIT,
    FONT_A_COLS,
    FTDI_PID,
    FTDI_VID,
    GS_CUT_PARTIAL,
    GS_L_PRINT_BUFFERED,
    GS_REVERSE_OFF,
    GS_REVERSE_ON,
    GS_SIZE_2X2,
    GS_SIZE_NORMAL,
    EscposSerialPrinter,
    build_native_receipt_payload,
    build_raster_receipt_payload,
    build_text_receipt_payload,
    create_printer,
    find_printer_port,
    list_serial_ports,
    resolve_serial_port,
    wrap_receipt_text,
)
from src.models import DitherMethod, HardwareConfig, ReceiptDesignConfig, TaskItem, WeatherConfig
from src.rendering.receipt_renderer import ReceiptRenderer
from src.services.icloud_calendar import build_sample_events
from src.services.weather import build_mock_weather


class _FakePortInfo:
    def __init__(
        self,
        device: str,
        description: str = "",
        hwid: str = "",
        vid: int | None = None,
        pid: int | None = None,
        serial_number: str | None = None,
    ) -> None:
        self.device = device
        self.description = description
        self.hwid = hwid
        self.vid = vid
        self.pid = pid
        self.serial_number = serial_number


def _install_fake_serial(
    monkeypatch: pytest.MonkeyPatch,
    ports: list[_FakePortInfo] | None = None,
    dsr_value: bool = True,
    write_error: Exception | None = None,
) -> dict[str, Any]:
    """Install a lightweight fake `serial` + `serial.tools.list_ports` module."""
    recorded: dict[str, Any] = {"opens": [], "writes": [], "flushed": 0, "closed": 0}

    class SerialException(Exception):
        pass

    class SerialTimeoutException(SerialException):
        pass

    class FakeSerial:
        def __init__(self, **kwargs: Any) -> None:
            recorded["opens"].append(kwargs)
            self.kwargs = kwargs
            self.dsr = dsr_value
            self.is_open = True

        def __enter__(self) -> "FakeSerial":
            return self

        def __exit__(self, exc_type, exc, tb) -> None:
            self.close()

        def write(self, data: bytes) -> int:
            if write_error is not None:
                if write_error == "timeout":
                    raise SerialTimeoutException("Write timeout")
                if write_error == "serial":
                    raise SerialException("Port disconnected")
                raise write_error
            recorded["writes"].append(bytes(data))
            return len(data)

        def flush(self) -> None:
            recorded["flushed"] += 1

        def close(self) -> None:
            self.is_open = False
            recorded["closed"] += 1

    fake_serial = types.ModuleType("serial")
    fake_serial.EIGHTBITS = 8  # type: ignore[attr-defined]
    fake_serial.PARITY_NONE = "N"  # type: ignore[attr-defined]
    fake_serial.STOPBITS_ONE = 1  # type: ignore[attr-defined]
    fake_serial.Serial = FakeSerial  # type: ignore[attr-defined]
    fake_serial.SerialException = SerialException  # type: ignore[attr-defined]
    fake_serial.SerialTimeoutException = SerialTimeoutException  # type: ignore[attr-defined]

    fake_tools = types.ModuleType("serial.tools")
    fake_list_ports = types.ModuleType("serial.tools.list_ports")
    fake_list_ports.comports = lambda: list(ports or [])  # type: ignore[attr-defined]
    fake_tools.list_ports = fake_list_ports  # type: ignore[attr-defined]
    fake_serial.tools = fake_tools  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "serial", fake_serial)
    monkeypatch.setitem(sys.modules, "serial.tools", fake_tools)
    monkeypatch.setitem(sys.modules, "serial.tools.list_ports", fake_list_ports)
    return recorded


def test_ftdi_port_auto_detection_and_sorting(monkeypatch: pytest.MonkeyPatch) -> None:
    ports = [
        _FakePortInfo("COM3", "Communications Port (COM3)", "ACPI\\PNP0501", None, None, None),
        _FakePortInfo("COM15", "USB Serial Port (COM15)", "USB VID:PID=0403:6001 SER=A98PC5I5A", FTDI_VID, FTDI_PID, "A98PC5I5A"),
    ]
    _install_fake_serial(monkeypatch, ports=ports)

    detected = list_serial_ports()
    assert len(detected) == 2
    # FTDI printer adapter is sorted first and tagged
    assert detected[0]["device"] == "COM15"
    assert detected[0]["is_ftdi_printer"] is True
    assert detected[0]["vid"] == "0403"
    assert detected[0]["pid"] == "6001"
    assert detected[0]["serial_number"] == "A98PC5I5A"

    assert find_printer_port() == "COM15"
    assert resolve_serial_port("auto") == "COM15"
    assert resolve_serial_port("") == "COM15"
    assert resolve_serial_port("COM9") == "COM9"

    # Migrated Raspberry Pi /dev/ttyUSB0 config auto-falls back to FTDI COM port on Windows
    monkeypatch.setattr(printer_mod.platform, "system", lambda: "Windows")
    assert resolve_serial_port("/dev/ttyUSB0") == "COM15"


def test_text_receipt_payload_verified_escpos_bytes() -> None:
    sample = (
        "HEADER\r\n"
        "Price: 12,50 € — äöüß ÄÖÜ 😀\r\n"
        "This is a very long receipt line that definitely exceeds forty-two characters in Font A."
    )
    payload = build_text_receipt_payload(sample, feed_lines=3, cut_paper=True)

    # Exact verified header & reset sequence
    expected_prefix = ESC_INIT + ESC_CODEPAGE_CP1252 + ESC_FONT_A + GS_SIZE_NORMAL + ESC_ALIGN_LEFT
    assert payload.startswith(expected_prefix)
    # Exact verified trailing feed (ESC d 3) + partial cut (GS V 66 0)
    assert payload.endswith(b"\n\x1bd\x03" + GS_CUT_PARTIAL)

    # Verify cp1252 encoding of Euro sign & German umlauts and safe emoji replacement
    body_bytes = payload[len(expected_prefix) : -len(b"\n\x1bd\x03" + GS_CUT_PARTIAL)]
    decoded = body_bytes.decode("cp1252")
    assert "\r" not in decoded
    assert "12,50 €" in decoded
    assert "äöüß ÄÖÜ" in decoded
    assert "?" in decoded  # emoji replaced safely without raising
    for line in decoded.split("\n"):
        assert len(line) <= FONT_A_COLS

    # Cut can be disabled cleanly
    no_cut = build_text_receipt_payload("No cut test", feed_lines=2, cut_paper=False)
    assert no_cut.endswith(b"\n\x1bd\x02")
    assert GS_CUT_PARTIAL not in no_cut


def test_wrap_receipt_text_preserves_short_centered_lines() -> None:
    centered = "            GOOD MORNING                  "
    wrapped = wrap_receipt_text(centered + "\r\n" + "-" * 42)
    assert wrapped.splitlines()[0] == centered
    assert wrapped.splitlines()[1] == "-" * 42


def test_raster_receipt_payload_uses_buffered_gs_l_and_polarity() -> None:
    # 16x4 image: top 2 rows pure black (0), bottom 2 rows pure white (255)
    img = Image.new("1", (16, 4), 255)
    for y in range(2):
        for x in range(16):
            img.putpixel((x, y), 0)

    payload = build_raster_receipt_payload(
        img,
        target_width_px=512,
        strip_height=64,
        feed_lines=3,
        cut_paper=True,
        image_quality="fine",
    )
    assert payload.startswith(ESC_INIT + ESC_ALIGN_CENTER)
    # GS ( L fn=112: pL=18 (10+8), pH=0, m=48, fn=112, a=48, bx=1, by=1, c=49, x=16, y=4
    # followed by 2 black rows (0xFF) + 2 white rows (0x00) + GS ( L fn=50 print trigger
    expected_block = bytes([
        0x1D, 0x28, 0x4C, 18, 0,
        48, 112, 48, 1, 1, 49,
        16, 0, 4, 0,
        0xFF, 0xFF, 0xFF, 0xFF,
        0x00, 0x00, 0x00, 0x00,
    ]) + GS_L_PRINT_BUFFERED
    assert expected_block in payload
    assert payload.endswith(ESC_ALIGN_LEFT + b"\x1bd\x03" + GS_CUT_PARTIAL)


def test_raster_skips_blank_rows_with_esc_j_and_trims_symmetric_margins() -> None:
    # 64x30 image: 2 black bars centered horizontally (x=16..47) separated by 12 blank white rows
    img = Image.new("1", (64, 30), 255)
    for y in list(range(0, 4)) + list(range(16, 20)):
        for x in range(16, 48):
            img.putpixel((x, y), 0)

    payload = build_raster_receipt_payload(
        img,
        target_width_px=64,
        feed_lines=0,
        cut_paper=False,
        trim_vertical_whitespace=True,
        image_quality="fine",
    )
    # 12 blank rows at 180 dpi -> 24 vertical motion units (1/360 in) -> ESC J 24
    assert b"\x1bJ\x18" in payload
    # Symmetric 16px (2-byte) left & right margins cropped -> 32px wide blocks instead of 64px
    assert bytes([0x1D, 0x28, 0x4C, 26, 0, 48, 112, 48, 1, 1, 49, 32, 0, 4, 0]) in payload


def test_serial_printer_uses_verified_38400_dsrdtr_reuses_handle_and_flushes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    ports = [_FakePortInfo("COM15", "USB Serial Port (COM15)", "", FTDI_VID, FTDI_PID, "A98PC5I5A")]
    rec = _install_fake_serial(monkeypatch, ports=ports, dsr_value=True)

    cfg = HardwareConfig(
        printer_backend="escpos_serial",
        printer_serial_port="auto",
        printer_baudrate=38400,
        printer_flow_control="dsrdtr",
        printer_mode="raster",
        printer_image_quality="fine",
        printer_width_px=512,
    )
    printer = create_printer(cfg, receipts_dir=tmp_path)
    assert isinstance(printer, EscposSerialPrinter)
    assert printer.describe_endpoint() == "COM15 (auto) @38400"
    assert printer.check_reachable() is True
    assert printer.check_reachable() is True
    # Persistent handle avoids opening/closing COM15 repeatedly on status polls
    assert len(rec["opens"]) == 1

    # Print a tall 512x200 image with ink so multiple 2048-byte chunks are exercised
    img = Image.new("1", (512, 200), 255)
    for y in range(200):
        img.putpixel((y % 512, y), 0)
    filename = printer.print_receipt(img, plain_text_fallback="Hello TM-T88IV")
    assert (tmp_path / filename).exists()
    # Still reused the same open COM handle without closing/reopening
    assert len(rec["opens"]) == 1

    open_kwargs = rec["opens"][0]
    assert open_kwargs == {
        "port": "COM15",
        "baudrate": 38400,
        "bytesize": 8,
        "parity": "N",
        "stopbits": 1,
        "timeout": 2.0,
        "write_timeout": 5.0,
        "dsrdtr": True,
        "rtscts": False,
        "xonxoff": False,
    }
    assert len(rec["writes"]) > 1  # chunked writes
    assert rec["flushed"] == 1
    full_written = b"".join(rec["writes"])
    assert full_written.startswith(ESC_INIT)
    assert full_written.endswith(b"\x1bd\x03" + GS_CUT_PARTIAL)

    # Closing the printer releases the persistent handle cleanly
    printer.close()
    assert rec["closed"] == 1


def test_serial_printer_dsr_offline_and_timeout_handling(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    ports = [_FakePortInfo("COM15", "USB Serial Port (COM15)", "", FTDI_VID, FTDI_PID, "A98PC5I5A")]
    rec = _install_fake_serial(monkeypatch, ports=ports, dsr_value=False, write_error="timeout")

    cfg = HardwareConfig(
        printer_backend="escpos_serial",
        printer_serial_port="COM15",
        printer_baudrate=38400,
        printer_flow_control="dsrdtr",
        printer_mode="escpos_text",
    )
    printer = EscposSerialPrinter(receipts_dir=tmp_path, config=cfg)

    # DSR low -> printer powered off / cover open / out of paper -> unreachable
    assert printer.check_reachable() is False

    # Write timeout raises clean RuntimeError and closes handle
    img = Image.new("1", (64, 32), 255)
    with pytest.raises(RuntimeError, match="timed out on COM15"):
        printer.print_receipt(img, plain_text_fallback="Test timeout")
    assert rec["closed"] >= 1


def test_native_escpos_morning_receipt_is_styled_and_dramatically_smaller_than_raster() -> None:
    renderer = ReceiptRenderer()
    sample_tasks = [
        TaskItem(id="1", title="Water desk plants", notes="Check soil", source="local", recurrence="daily"),
        TaskItem(id="2", title="Buy coffee", source="webhook", due_time="10:00", completed=True),
    ]
    # Default morning receipt includes the embedded 24h temperature graph via buffered GS ( L
    rendered = renderer.render_morning_receipt(
        design=ReceiptDesignConfig(),
        weather=build_mock_weather(WeatherConfig()),
        events=build_sample_events(),
        tasks=sample_tasks,
        printer_width_px=512,
    )
    assert rendered.escpos_ops

    native_bytes = build_native_receipt_payload(rendered.escpos_ops, target_width_px=512, feed_lines=3, cut_paper=True)
    raster_bytes = build_raster_receipt_payload(
        rendered.image, target_width_px=512, feed_lines=3, cut_paper=True, trim_vertical_whitespace=True
    )
    assert GS_L_PRINT_BUFFERED in native_bytes
    assert len(raster_bytes) > len(native_bytes) * 2

    # Text-only morning receipt (graph=false, monospace brackets) is >15x smaller than full raster
    text_only_design = ReceiptDesignConfig(
        checkbox_style="brackets",
        body=(
            "# WEATHER\n{{weather days=1 graph=false}}\n\n"
            "# TODAY'S SCHEDULE\n{{calendar days=1 day=today heading=false}}\n\n"
            "# TODAY'S CHORES & TASKS\n{{reminders day=today}}\n"
        ),
    )
    text_only_rendered = renderer.render_morning_receipt(
        design=text_only_design,
        weather=build_mock_weather(WeatherConfig()),
        events=build_sample_events(),
        tasks=sample_tasks,
        printer_width_px=512,
    )
    text_only_native = build_native_receipt_payload(
        text_only_rendered.escpos_ops, target_width_px=512, feed_lines=3, cut_paper=True
    )
    text_only_raster = build_raster_receipt_payload(
        text_only_rendered.image, target_width_px=512, feed_lines=3, cut_paper=True, trim_vertical_whitespace=True
    )
    assert len(text_only_native) < 2000
    assert len(text_only_raster) > len(text_only_native) * 15

    # Section headings span full 42-column printable width, left-aligned (no center indent!)
    expected_weather_banner = b" WEATHER".ljust(FONT_A_COLS)
    assert GS_REVERSE_ON + expected_weather_banner + GS_REVERSE_OFF in native_bytes
    assert ESC_ALIGN_LEFT + ESC_BOLD_ON + GS_REVERSE_ON in text_only_native or (
        GS_REVERSE_ON + expected_weather_banner + GS_REVERSE_OFF in text_only_native
    )

    # Drawn square-box & circle checkboxes render as crisp left-aligned GS ( L graphics, not ASCII `[ ]`
    box_design = ReceiptDesignConfig(
        header_title="",
        show_date=False,
        divider_style="none",
        checkbox_style="box",
        body="{{reminders day=today}}",
    )
    box_rendered = renderer.render_morning_receipt(
        design=box_design,
        weather=None,
        events=[],
        tasks=sample_tasks,
        printer_width_px=512,
    )
    box_native = build_native_receipt_payload(box_rendered.escpos_ops, target_width_px=512)
    assert GS_L_PRINT_BUFFERED in box_native
    assert b"[ ] Water desk plants" not in box_native

    # Simple text receipt is ultra-compact (< 250 bytes, ~0.06s at 38400 baud)
    text_rendered = renderer.render_text_receipt("Hallo!", title="TELEGRAM MESSAGE", sender="User", printer_width_px=512)
    text_native = build_native_receipt_payload(text_rendered.escpos_ops, target_width_px=512)
    assert len(text_native) < 250

    # Contains verified TM-T88IV commands: reset, cp1252, 2x2 centered title, reverse banners, cut
    assert native_bytes.startswith(ESC_INIT + ESC_CODEPAGE_CP1252)
    assert ESC_ALIGN_CENTER + GS_SIZE_2X2 + ESC_BOLD_ON in native_bytes
    assert GS_REVERSE_ON in native_bytes and GS_REVERSE_OFF in native_bytes
    assert ESC_BOLD_OFF in native_bytes
    assert native_bytes.endswith(b"\x1bd\x03" + GS_CUT_PARTIAL)


def test_photo_quality_modes_cut_serial_payload_4x_in_fast_mode() -> None:
    # Realistic 600x800 portrait photo with mid-gray gradient (produces rich dithering dots)
    photo = Image.new("RGB", (600, 800))
    pix = photo.load()
    for y in range(800):
        for x in range(600):
            v = int((x * 180 / 600) + (y * 60 / 800)) % 256
            pix[x, y] = (v, v, v)
    buf = BytesIO()
    photo.save(buf, format="PNG")

    rendered = ReceiptRenderer().render_image_receipt(
        buf.getvalue(),
        caption="Bench photo",
        sender="Tester",
        printer_width_px=512,
        dither=DitherMethod.ATKINSON,
    )
    fast_bytes = build_native_receipt_payload(rendered.escpos_ops, target_width_px=512, image_quality="fast")
    balanced_bytes = build_native_receipt_payload(rendered.escpos_ops, target_width_px=512, image_quality="balanced")
    fine_bytes = build_native_receipt_payload(rendered.escpos_ops, target_width_px=512, image_quality="fine")

    # Fast (90x90 dpi, bx=2, by=2) is ~4x smaller than fine (180x180 dpi); balanced (~2x smaller)
    assert len(fast_bytes) < len(fine_bytes) * 0.30
    assert len(balanced_bytes) < len(fine_bytes) * 0.56
    assert GS_L_PRINT_BUFFERED in fast_bytes
    assert GS_L_PRINT_BUFFERED in balanced_bytes
    assert GS_L_PRINT_BUFFERED in fine_bytes


def test_native_escpos_embeds_buffered_gs_l_for_images_and_switches_font_b_for_wide_ascii() -> None:
    sample_img = Image.new("1", (16, 4), 255)
    for x in range(16):
        sample_img.putpixel((x, 1), 0)

    ops = [
        ("centered_text", "PHOTO TEST", 26, True),
        ("image", sample_img),
        ("ascii", ["#" * 50]),  # >42 cols -> auto Font B (56 cols)
    ]
    payload = build_native_receipt_payload(ops, target_width_px=512, feed_lines=3, cut_paper=True)

    assert b"PHOTO TEST" in payload
    assert b"\x1d(L" in payload and GS_L_PRINT_BUFFERED in payload  # buffered GS ( L graphics
    assert ESC_FONT_B in payload and ESC_FONT_A in payload
    assert payload.endswith(b"\x1bd\x03" + GS_CUT_PARTIAL)

