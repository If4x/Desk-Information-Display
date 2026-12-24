"""POS thermal printer drivers (Epson TM-T88IV via USB-to-RS232 Serial, LAN, or Mock simulator)."""

from __future__ import annotations

import logging
import platform
import socket
import textwrap
import threading
import time
import uuid
from abc import ABC, abstractmethod
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from PIL import Image, ImageDraw, ImageOps

from src.models import DitherMethod, HardwareConfig
from src.rendering.image_processing import convert_to_thermal_bw

logger = logging.getLogger(__name__)

# Verified FTDI FT232R USB-to-RS232 adapter identifiers (Windows COM* & Linux /dev/ttyUSB*)
FTDI_VID = 0x0403
FTDI_PID = 0x6001

# Verified Epson TM-T88IV printable character widths
FONT_A_COLS = 42
FONT_B_COLS = 56

# Verified raw ESC/POS byte sequences for Epson TM-T88IV
ESC_INIT = b"\x1b@"                # ESC @      : Initialize / reset printer
ESC_CODEPAGE_CP1252 = b"\x1bt\x10"  # ESC t 16   : Select codepage WPC1252 (cp1252)
ESC_ALIGN_LEFT = b"\x1ba\x00"      # ESC a 0    : Left align
ESC_ALIGN_CENTER = b"\x1ba\x01"    # ESC a 1    : Center align
ESC_ALIGN_RIGHT = b"\x1ba\x02"     # ESC a 2    : Right align
ESC_BOLD_ON = b"\x1bE\x01"         # ESC E 1    : Bold ON
ESC_BOLD_OFF = b"\x1bE\x00"        # ESC E 0    : Bold OFF
ESC_FONT_A = b"\x1bM\x00"          # ESC M 0    : Font A (42 cols)
ESC_FONT_B = b"\x1bM\x01"          # ESC M 1    : Font B (56 cols)
GS_SIZE_NORMAL = b"\x1d!\x00"      # GS ! 0x00  : Normal text size
GS_SIZE_2H = b"\x1d!\x01"          # GS ! 0x01  : Double height (42 cols)
GS_SIZE_2W = b"\x1d!\x10"          # GS ! 0x10  : Double width (21 cols)
GS_SIZE_2X2 = b"\x1d!\x11"         # GS ! 0x11  : Double width & height (21 cols)
GS_REVERSE_ON = b"\x1dB\x01"       # GS B 1     : White-on-black reverse print ON
GS_REVERSE_OFF = b"\x1dB\x00"      # GS B 0     : White-on-black reverse print OFF
GS_CUT_PARTIAL = b"\x1dV\x42\x00"  # GS V 66 0  : Feed to cutter & partial cut
GS_L_PRINT_BUFFERED = b"\x1d(L\x02\x0002"  # GS ( L fn=50 : Print buffered graphics

# Epson TM-T88IV GS ( L magnification factors (bx, by) per image quality preset.
# "fast" (2x2 = 90x90 dpi) sends 4x fewer bytes over 38400 baud RS-232 while keeping
# the exact same physical print size; "balanced" (1x2 = 180x90 dpi) sends 2x fewer bytes;
# "fine" (1x1 = 180x180 dpi) sends full native dot density.
IMAGE_QUALITY_SCALES: dict[str, tuple[int, int]] = {
    "fast": (2, 2),
    "balanced": (1, 2),
    "fine": (1, 1),
}

# TM-T88IV volatile graphics buffer is 106 KB; keeping each buffered GS ( L block <= 32 KB
# guarantees the entire block buffers silently in printer RAM before printing in one smooth
# uninterrupted 200 mm/s pass (eliminating start/stop motor stuttering over RS-232).
MAX_GRAPHICS_BLOCK_BYTES = 32768
MIN_SKIP_BLANK_ROWS = 4

# Write chunk size keeps individual serial write() calls well under write_timeout (5.0s)
# (~0.53s per 2KB chunk at 38400 baud) while keeping the TX pipeline saturated and still
# timing out promptly if the printer drops DSR (powered off, cover open, out of paper).
SERIAL_WRITE_CHUNK_BYTES = 2048


def list_serial_ports() -> list[dict[str, Any]]:
    """Return available USB-to-RS232 / serial ports detected on the host (FTDI matches first)."""
    try:
        from serial.tools import list_ports  # type: ignore[import-untyped]

        ports: list[dict[str, Any]] = []
        for p in list_ports.comports():
            vid = getattr(p, "vid", None)
            pid = getattr(p, "pid", None)
            is_ftdi = bool(vid == FTDI_VID and pid == FTDI_PID)
            ports.append(
                {
                    "device": p.device,
                    "description": p.description or "",
                    "hwid": p.hwid or "",
                    "vid": f"{vid:04X}" if vid is not None else "",
                    "pid": f"{pid:04X}" if pid is not None else "",
                    "serial_number": getattr(p, "serial_number", None) or "",
                    "is_ftdi_printer": is_ftdi,
                }
            )
        ports.sort(key=lambda item: (not item["is_ftdi_printer"], item["device"]))
        return ports
    except Exception:
        return []


def find_printer_port(
    fallback: str = "",
    vid: int = FTDI_VID,
    pid: int = FTDI_PID,
) -> Optional[str]:
    """Auto-detect the FTDI USB-to-RS232 adapter by USB VID:PID (0403:6001)."""
    try:
        from serial.tools import list_ports  # type: ignore[import-untyped]

        for port in list_ports.comports():
            if getattr(port, "vid", None) == vid and getattr(port, "pid", None) == pid:
                return str(port.device)
    except Exception:
        pass
    fb = fallback.strip()
    return fb or None


def resolve_serial_port(
    configured_port: str,
    vid: int = FTDI_VID,
    pid: int = FTDI_PID,
) -> Optional[str]:
    """Resolve configured serial port, supporting 'auto', Windows COM ports, and Linux /dev/*."""
    port = (configured_port or "").strip()
    if not port or port.lower() == "auto":
        return find_printer_port(vid=vid, pid=pid)

    # If a Linux device path (e.g. /dev/ttyUSB0 from Raspberry Pi config) is stored while
    # running on Windows, transparently auto-detect the FTDI adapter instead of failing.
    if platform.system().lower() == "windows" and port.startswith("/dev/"):
        detected = find_printer_port(vid=vid, pid=pid)
        if detected:
            return detected
        return None

    return port


def wrap_receipt_text(text: str, width: int = FONT_A_COLS) -> str:
    """Normalize line endings and wrap long lines cleanly on word boundaries."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    wrapped_lines: list[str] = []
    for raw_line in normalized.split("\n"):
        if not raw_line.strip() or len(raw_line) <= width:
            wrapped_lines.append(raw_line)
        else:
            wrapped_lines.append(
                textwrap.fill(
                    raw_line,
                    width=width,
                    break_long_words=True,
                    break_on_hyphens=False,
                )
            )
    return "\n".join(wrapped_lines)


def _feed_lines_cmd(feed_lines: int) -> bytes:
    n = max(0, min(255, int(feed_lines)))
    return b"\x1bd" + bytes([n]) if n > 0 else b""


def _feed_dots_cmd(physical_dots: int) -> bytes:
    """Feed paper by `physical_dots` 180-dpi dot rows using ESC J n.

    Epson TM-T88IV initializes GS P vertical motion units to 1/360 inch (2 units per
    180-dpi physical dot row), so each dot row equals 2 ESC J units.
    """
    units = max(0, int(physical_dots)) * 2
    if units <= 0:
        return b""
    chunks: list[bytes] = []
    while units > 0:
        step = min(254, units)
        chunks.append(b"\x1bJ" + bytes([step]))
        units -= step
    return b"".join(chunks)


def _resolve_quality_scale(image_quality: str) -> tuple[int, int]:
    return IMAGE_QUALITY_SCALES.get(str(image_quality or "fast").lower(), (2, 2))


def build_text_receipt_payload(
    text: str,
    feed_lines: int = 3,
    cut_paper: bool = True,
    width: int = FONT_A_COLS,
) -> bytes:
    """Build raw ESC/POS bytes for plain-text printing on Epson TM-T88IV (cp1252)."""
    wrapped = wrap_receipt_text(text, width=width)
    parts: list[bytes] = [
        ESC_INIT,
        ESC_CODEPAGE_CP1252,
        ESC_FONT_A,
        GS_SIZE_NORMAL,
        ESC_ALIGN_LEFT,
        wrapped.encode("cp1252", errors="replace"),
        b"\n",
    ]
    feed_cmd = _feed_lines_cmd(feed_lines)
    if feed_cmd:
        parts.append(feed_cmd)
    if cut_paper:
        parts.append(GS_CUT_PARTIAL)
    return b"".join(parts)


def _prepare_raster_bitmap(
    receipt_image: Image.Image,
    target_width_px: int,
    trim_vertical_whitespace: bool = True,
    bx: int = 1,
    by: int = 1,
    already_scaled: bool = False,
) -> Image.Image:
    """Convert a PIL image to an inverted 1-bit bitmap (bit 1 = black ink) padded to 8px width."""
    if receipt_image.mode in ("RGBA", "LA"):
        bg = Image.new("RGB", receipt_image.size, (255, 255, 255))
        bg.paste(receipt_image, mask=receipt_image.split()[-1])
        gray = bg.convert("L")
    else:
        gray = receipt_image.convert("L")

    bx = 2 if int(bx) >= 2 else 1
    by = 2 if int(by) >= 2 else 1
    logical_max_w = max(8, (int(target_width_px) // 8) * 8)

    if already_scaled:
        if gray.width > logical_max_w:
            ratio = logical_max_w / float(gray.width)
            new_h = max(1, int(round(gray.height * ratio)))
            resample = getattr(Image, "Resampling", Image).LANCZOS
            gray = gray.resize((logical_max_w, new_h), resample)
    else:
        # Map physical source dimensions onto logical (bx, by) printer dot grid preserving aspect ratio
        phys_max_w = logical_max_w * bx
        scale = min(1.0, phys_max_w / float(max(1, gray.width)))
        target_logical_w = max(1, int(round((gray.width * scale) / float(bx))))
        target_logical_h = max(1, int(round((gray.height * scale) / float(by))))
        if (target_logical_w, target_logical_h) != (gray.width, gray.height):
            resample = getattr(Image, "Resampling", Image).LANCZOS
            gray = gray.resize((target_logical_w, target_logical_h), resample)

    pad_w = (8 - (gray.width % 8)) % 8
    if pad_w:
        padded = Image.new("L", (gray.width + pad_w, gray.height), 255)
        padded.paste(gray, (0, 0))
        gray = padded

    # Invert so black ink (0 in L) becomes bit 1 (thermal burn), white (255) becomes bit 0
    inverted = ImageOps.invert(gray).convert("1", dither=Image.Dither.NONE)
    if trim_vertical_whitespace:
        bbox = inverted.getbbox()
        if bbox:
            inverted = inverted.crop((0, bbox[1], inverted.width, bbox[3]))
    return inverted


def _build_gs_l_graphics_block(
    width_px: int,
    height_px: int,
    raw_bytes: bytes,
    bx: int = 1,
    by: int = 1,
) -> bytes:
    """Build Epson TM-T88IV GS ( L fn=112 (store in print buffer) + fn=50 (print) commands."""
    param_len = 10 + len(raw_bytes)
    header = bytes([
        0x1D,
        0x28,
        0x4C,  # GS ( L
        param_len & 0xFF,
        (param_len >> 8) & 0xFF,
        48,    # m = 48 ('0')
        112,   # fn = 112 ('p') — store raster graphics in volatile print buffer
        48,    # a = 48 ('0') — normal tone
        bx,    # horizontal magnification (1 or 2)
        by,    # vertical magnification (1 or 2)
        49,    # c = 49 ('1') — color 1 (black)
        width_px & 0xFF,
        (width_px >> 8) & 0xFF,
        height_px & 0xFF,
        (height_px >> 8) & 0xFF,
    ])
    return header + raw_bytes + GS_L_PRINT_BUFFERED


def _encode_raster_strips(
    receipt_image: Image.Image,
    target_width_px: int = 512,
    strip_height: int = 512,
    trim_vertical_whitespace: bool = True,
    bx: int = 1,
    by: int = 1,
    trim_horizontal_symmetric: bool = True,
    already_scaled: bool = False,
) -> bytes:
    """Encode a PIL image into buffered GS ( L blocks with blank-row ESC J skipping.

    Using GS ( L fn=112 + fn=50 instead of legacy streaming GS v 0 buffers each graphics
    block in the TM-T88IV's 106 KB volatile print buffer before printing it in one smooth,
    continuous pass — eliminating start/stop motor stuttering on 38400 baud RS-232.
    """
    bx = 2 if int(bx) >= 2 else 1
    by = 2 if int(by) >= 2 else 1
    logical_max_w = max(8, (min(int(target_width_px), 512) // bx // 8) * 8)

    bitmap = _prepare_raster_bitmap(
        receipt_image,
        target_width_px=logical_max_w,
        trim_vertical_whitespace=trim_vertical_whitespace,
        bx=bx,
        by=by,
        already_scaled=already_scaled,
    )
    width_bytes = (bitmap.width + 7) // 8
    height = bitmap.height
    if width_bytes <= 0 or height <= 0:
        return b""

    raw = bitmap.tobytes()
    zero_row = b"\x00" * width_bytes

    # Partition rows into non-empty bands and blank gaps (>= MIN_SKIP_BLANK_ROWS rows)
    segments: list[tuple[str, int, int]] = []  # ("blank"|"data", r0, r1)
    y = 0
    while y < height:
        # Count consecutive empty rows starting at y
        blank_start = y
        while y < height and raw[y * width_bytes : (y + 1) * width_bytes] == zero_row:
            y += 1
        blank_count = y - blank_start
        if blank_count >= MIN_SKIP_BLANK_ROWS:
            segments.append(("blank", blank_start, y))
        elif blank_count > 0:
            # Tiny 1-3 row white gap: merge with adjacent data band to avoid extra commands
            if segments and segments[-1][0] == "data":
                segments[-1] = ("data", segments[-1][1], y)
            else:
                segments.append(("data", blank_start, y))

        data_start = y
        while y < height and raw[y * width_bytes : (y + 1) * width_bytes] != zero_row:
            y += 1
        if y > data_start:
            if segments and segments[-1][0] == "data":
                segments[-1] = ("data", segments[-1][1], y)
            else:
                segments.append(("data", data_start, y))

    if trim_vertical_whitespace:
        while segments and segments[0][0] == "blank":
            segments.pop(0)
        while segments and segments[-1][0] == "blank":
            segments.pop()

    # Enforce TM-T88IV GS ( L hardware limits: height <= 1662/by and block <= 32 KB
    hw_max_rows = 1662 // by
    parts: list[bytes] = []

    for kind, r0, r1 in segments:
        if kind == "blank":
            parts.append(_feed_dots_cmd((r1 - r0) * by))
            continue

        # Optionally trim equal all-zero byte columns from BOTH sides (keeps centering exact)
        left_trim = 0
        right_trim = 0
        if trim_horizontal_symmetric and width_bytes > 2:
            min_left = width_bytes
            min_right = width_bytes
            for row_idx in range(r0, r1):
                row_slice = raw[row_idx * width_bytes : (row_idx + 1) * width_bytes]
                lz = 0
                while lz < width_bytes and row_slice[lz] == 0:
                    lz += 1
                if lz < min_left:
                    min_left = lz
                rz = 0
                while rz < width_bytes and row_slice[width_bytes - 1 - rz] == 0:
                    rz += 1
                if rz < min_right:
                    min_right = rz
                if min_left == 0 or min_right == 0:
                    break
            sym = min(min_left, min_right)
            if sym > 0 and width_bytes - 2 * sym >= 1:
                left_trim = sym
                right_trim = sym

        eff_w_bytes = width_bytes - left_trim - right_trim
        eff_w_px = eff_w_bytes * 8
        max_rows_for_block = max(
            1,
            min(
                int(strip_height),
                hw_max_rows,
                MAX_GRAPHICS_BLOCK_BYTES // eff_w_bytes,
                65520 // eff_w_bytes,
            ),
        )

        for top in range(r0, r1, max_rows_for_block):
            bottom = min(top + max_rows_for_block, r1)
            if left_trim == 0 and right_trim == 0:
                block_bytes = raw[top * width_bytes : bottom * width_bytes]
            else:
                end_col = width_bytes - right_trim
                block_bytes = b"".join(
                    raw[row_idx * width_bytes + left_trim : row_idx * width_bytes + end_col]
                    for row_idx in range(top, bottom)
                )
            parts.append(
                _build_gs_l_graphics_block(
                    width_px=eff_w_px,
                    height_px=bottom - top,
                    raw_bytes=block_bytes,
                    bx=bx,
                    by=by,
                )
            )

    return b"".join(parts)


def build_raster_receipt_payload(
    receipt_image: Image.Image,
    target_width_px: int = 512,
    strip_height: int = 512,
    feed_lines: int = 3,
    cut_paper: bool = True,
    trim_vertical_whitespace: bool = False,
    image_quality: str = "fine",
) -> bytes:
    """Build buffered ESC/POS GS ( L raster graphics payload for Epson TM-T88IV."""
    bx, by = _resolve_quality_scale(image_quality)
    parts: list[bytes] = [
        ESC_INIT,
        ESC_ALIGN_CENTER,
        _encode_raster_strips(
            receipt_image,
            target_width_px=target_width_px,
            strip_height=strip_height,
            trim_vertical_whitespace=trim_vertical_whitespace,
            bx=bx,
            by=by,
        ),
        ESC_ALIGN_LEFT,
    ]
    feed_cmd = _feed_lines_cmd(feed_lines)
    if feed_cmd:
        parts.append(feed_cmd)
    if cut_paper:
        parts.append(GS_CUT_PARTIAL)
    return b"".join(parts)


def _encode_cp1252(text: str) -> bytes:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return normalized.encode("cp1252", errors="replace")


def _wrap_indented(prefix: str, text: str, width: int = FONT_A_COLS) -> list[str]:
    clean = " ".join(text.replace("\r\n", "\n").replace("\r", "\n").split())
    if not clean:
        return [prefix.rstrip()]
    indent = " " * min(len(prefix), max(0, width - 10))
    return textwrap.wrap(
        clean,
        width=width,
        initial_indent=prefix,
        subsequent_indent=indent,
        break_long_words=True,
        break_on_hyphens=False,
    )


def build_native_receipt_payload(
    escpos_ops: list[tuple[Any, ...]],
    target_width_px: int = 512,
    strip_height: int = 512,
    feed_lines: int = 3,
    cut_paper: bool = True,
    image_quality: str = "fast",
) -> bytes:
    """Build fast native ESC/POS commands (200 mm/s text + buffered GS ( L graphics)."""
    parts: list[bytes] = [
        ESC_INIT,
        ESC_CODEPAGE_CP1252,
        ESC_FONT_A,
        GS_SIZE_NORMAL,
        ESC_BOLD_OFF,
        GS_REVERSE_OFF,
        ESC_ALIGN_LEFT,
    ]
    current_align = ESC_ALIGN_LEFT

    def _set_align(align_cmd: bytes) -> None:
        nonlocal current_align
        if current_align != align_cmd:
            parts.append(align_cmd)
            current_align = align_cmd

    for op in escpos_ops:
        kind = op[0]

        if kind == "spacer":
            px = int(op[1])
            if px >= 12:
                parts.append(b"\n")

        elif kind == "divider":
            style = str(op[1])
            line_map = {
                "double": "=" * FONT_A_COLS,
                "solid": "_" * FONT_A_COLS,
                "dotted": ". " * (FONT_A_COLS // 2),
                "stars": "* " * (FONT_A_COLS // 2),
                "dashed": "-" * FONT_A_COLS,
            }
            line = line_map.get(style, "-" * FONT_A_COLS)
            _set_align(ESC_ALIGN_LEFT)
            parts.append(_encode_cp1252(line) + b"\n")

        elif kind == "centered_text":
            _, text, font_size, bold = op
            clean = str(text or "").strip()
            if not clean:
                continue
            words = clean.split()
            max_word = max((len(w) for w in words), default=0)
            if font_size >= 26 and bold and max_word <= 21:
                size_cmd = GS_SIZE_2X2
                cols = FONT_A_COLS // 2
            elif font_size >= 24:
                size_cmd = GS_SIZE_2H
                cols = FONT_A_COLS
            else:
                size_cmd = GS_SIZE_NORMAL
                cols = FONT_A_COLS
            wrapped = wrap_receipt_text(clean, width=cols)
            _set_align(ESC_ALIGN_CENTER)
            if size_cmd != GS_SIZE_NORMAL:
                parts.append(size_cmd)
            if bold:
                parts.append(ESC_BOLD_ON)
            parts.append(_encode_cp1252(wrapped) + b"\n")
            if bold:
                parts.append(ESC_BOLD_OFF)
            if size_cmd != GS_SIZE_NORMAL:
                parts.append(GS_SIZE_NORMAL)

        elif kind == "left_text":
            _, text, font_size, bold, indent_chars, use_font_b = op
            raw_text = str(text or "")
            cols = FONT_B_COLS if use_font_b else FONT_A_COLS
            pad = " " * max(0, min(int(indent_chars), 12))
            lines: list[str] = []
            for raw_line in raw_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
                if not raw_line.strip():
                    lines.append("")
                else:
                    lines.extend(_wrap_indented(pad, raw_line, width=cols))
            _set_align(ESC_ALIGN_LEFT)
            if use_font_b:
                parts.append(ESC_FONT_B)
            if bold:
                parts.append(ESC_BOLD_ON)
            parts.append(_encode_cp1252("\n".join(lines)) + b"\n")
            if bold:
                parts.append(ESC_BOLD_OFF)
            if use_font_b:
                parts.append(ESC_FONT_A)

        elif kind == "section_heading":
            _, title = op
            banner = f" {str(title).strip()} ".ljust(FONT_A_COLS)[:FONT_A_COLS]
            _set_align(ESC_ALIGN_LEFT)
            parts.extend([
                ESC_BOLD_ON,
                GS_REVERSE_ON,
                _encode_cp1252(banner),
                GS_REVERSE_OFF,
                ESC_BOLD_OFF,
                b"\n",
            ])

        elif kind == "checkbox":
            title = op[1]
            subtitle = op[2]
            checked = op[3]
            style = op[4]
            strip_img = op[5] if len(op) > 5 else None
            _set_align(ESC_ALIGN_LEFT)
            if style in ("box", "circle") and isinstance(strip_img, Image.Image):
                parts.append(
                    _encode_raster_strips(
                        strip_img,
                        target_width_px=min(int(target_width_px), 512),
                        strip_height=strip_height,
                        trim_vertical_whitespace=False,
                        trim_horizontal_symmetric=False,
                        bx=1,
                        by=1,
                    )
                )
                parts.append(_feed_dots_cmd(8))
            else:
                if style == "circle":
                    mark = "(X) " if checked else "( ) "
                else:
                    mark = "[X] " if checked else "[ ] "
                for ln in _wrap_indented(mark, str(title), width=FONT_A_COLS):
                    parts.append(_encode_cp1252(ln) + b"\n")
                if subtitle:
                    parts.append(ESC_FONT_B)
                    for sln in _wrap_indented("    ", str(subtitle), width=FONT_B_COLS):
                        parts.append(_encode_cp1252(sln) + b"\n")
                    parts.append(ESC_FONT_A)

        elif kind == "key_value":
            _, left, right, bold_left = op
            _set_align(ESC_ALIGN_LEFT)
            left_str = str(left).strip()
            right_str = str(right).strip()
            prefix = f"{left_str} " if left_str else ""
            wrapped_lines = _wrap_indented(prefix, right_str, width=FONT_A_COLS)
            for idx, ln in enumerate(wrapped_lines):
                if idx == 0 and bold_left and prefix and ln.startswith(prefix):
                    parts.extend([
                        ESC_BOLD_ON,
                        _encode_cp1252(prefix),
                        ESC_BOLD_OFF,
                        _encode_cp1252(ln[len(prefix) :]),
                        b"\n",
                    ])
                else:
                    parts.append(_encode_cp1252(ln) + b"\n")

        elif kind == "ascii":
            _, lines = op
            cleaned = [str(ln).rstrip("\r") for ln in lines]
            while cleaned and not cleaned[0].strip():
                cleaned.pop(0)
            while cleaned and not cleaned[-1].strip():
                cleaned.pop()
            if not cleaned:
                continue
            _set_align(ESC_ALIGN_LEFT)
            max_len = max((len(ln) for ln in cleaned), default=0)
            use_b = max_len > FONT_A_COLS
            cols = FONT_B_COLS if use_b else FONT_A_COLS
            pad = " " * max(0, (cols - min(max_len, cols)) // 2)
            if use_b:
                parts.append(ESC_FONT_B)
            for ln in cleaned:
                parts.append(_encode_cp1252((pad + ln)[:cols]) + b"\n")
            if use_b:
                parts.append(ESC_FONT_A)

        elif kind == "photo":
            _, raw_image_bytes, dither, contrast, brightness = op
            bx, by = _resolve_quality_scale(image_quality)
            phys_w = min(int(target_width_px), 512)
            dither_enum = dither if isinstance(dither, DitherMethod) else DitherMethod(str(dither))
            bw_photo = convert_to_thermal_bw(
                source=raw_image_bytes,
                max_width=phys_w,
                method=dither_enum,
                contrast=float(contrast),
                brightness=float(brightness),
                max_height=960,
                scale_x=bx,
                scale_y=by,
            )
            _set_align(ESC_ALIGN_CENTER)
            parts.append(
                _encode_raster_strips(
                    bw_photo,
                    target_width_px=phys_w,
                    strip_height=strip_height,
                    trim_vertical_whitespace=True,
                    bx=bx,
                    by=by,
                    already_scaled=True,
                )
            )
            parts.append(b"\n")

        elif kind == "image":
            pil_img = op[1]
            high_detail = bool(op[2]) if len(op) > 2 else True
            if isinstance(pil_img, Image.Image):
                bx, by = (1, 1) if high_detail else _resolve_quality_scale(image_quality)
                _set_align(ESC_ALIGN_CENTER)
                parts.append(
                    _encode_raster_strips(
                        pil_img,
                        target_width_px=min(int(target_width_px), 512),
                        strip_height=strip_height,
                        trim_vertical_whitespace=True,
                        bx=bx,
                        by=by,
                    )
                )
                parts.append(b"\n")

    _set_align(ESC_ALIGN_LEFT)
    parts.extend([GS_SIZE_NORMAL, ESC_BOLD_OFF, GS_REVERSE_OFF, ESC_FONT_A])
    feed_cmd = _feed_lines_cmd(feed_lines)
    if feed_cmd:
        parts.append(feed_cmd)
    if cut_paper:
        parts.append(GS_CUT_PARTIAL)
    return b"".join(parts)


def _decorate_receipt_preview(receipt_1bit: Image.Image) -> Image.Image:
    """Add realistic thermal paper margins and serrated tear edges for Web UI preview."""
    src = receipt_1bit.convert("L")
    pad_x = 22
    pad_y = 20
    tooth_h = 8
    tooth_w = 16

    paper_w = src.width + pad_x * 2
    paper_h = src.height + pad_y * 2 + tooth_h * 2
    outer_pad = 12

    canvas = Image.new("RGB", (paper_w + outer_pad * 2, paper_h + outer_pad * 2), (228, 230, 235))
    draw = ImageDraw.Draw(canvas)

    x0 = outer_pad
    y0 = outer_pad
    x1 = x0 + paper_w
    y1 = y0 + paper_h

    # Subtle drop shadow
    draw.rectangle((x0 + 3, y0 + 3, x1 + 3, y1 + 3), fill=(200, 204, 212))

    # Build serrated paper polygon
    points: list[tuple[int, int]] = []
    x = x0
    up = True
    while x < x1:
        points.append((x, y0 + (0 if up else tooth_h)))
        x += tooth_w // 2
        up = not up
    points.append((x1, y0 + (0 if up else tooth_h)))

    x = x1
    up = True
    while x > x0:
        points.append((x, y1 - (0 if up else tooth_h)))
        x -= tooth_w // 2
        up = not up
    points.append((x0, y1 - (0 if up else tooth_h)))

    paper_color = (252, 252, 250)
    draw.polygon(points, fill=paper_color, outline=(210, 210, 205))

    # Convert dark thermal pixels to slightly charcoal-black for realistic thermal look
    thermal_rgb = Image.new("RGB", src.size, paper_color)
    ink = Image.new("RGB", src.size, (22, 24, 28))
    mask = src.point(lambda p: 255 if p < 128 else 0, mode="L")
    thermal_rgb.paste(ink, (0, 0), mask)

    canvas.paste(thermal_rgb, (x0 + pad_x, y0 + tooth_h + pad_y))
    return canvas


def _send_to_escpos(
    printer: Any,
    config: HardwareConfig,
    receipt_image: Image.Image,
    plain_text_fallback: Optional[str],
    strip_height: int,
    escpos_ops: Optional[list[tuple[Any, ...]]] = None,
) -> None:
    """Send either fast native ESC/POS or buffered GS ( L raster bitmap to a python-escpos printer."""
    if config.printer_mode == "escpos_text":
        if escpos_ops:
            printer._raw(
                build_native_receipt_payload(
                    escpos_ops,
                    target_width_px=int(config.printer_width_px),
                    strip_height=strip_height,
                    feed_lines=config.printer_feed_lines,
                    cut_paper=config.printer_cut_paper,
                    image_quality=config.printer_image_quality,
                )
            )
            return
        if plain_text_fallback:
            printer._raw(
                build_text_receipt_payload(
                    plain_text_fallback,
                    feed_lines=config.printer_feed_lines,
                    cut_paper=config.printer_cut_paper,
                )
            )
            return

    printer._raw(
        build_raster_receipt_payload(
            receipt_image,
            target_width_px=int(config.printer_width_px),
            strip_height=strip_height,
            feed_lines=config.printer_feed_lines,
            cut_paper=config.printer_cut_paper,
            trim_vertical_whitespace=True,
            image_quality=config.printer_image_quality,
        )
    )


class BasePrinter(ABC):
    def __init__(self, receipts_dir: Path, config: HardwareConfig) -> None:
        self.receipts_dir = receipts_dir
        self.receipts_dir.mkdir(parents=True, exist_ok=True)
        self.config = config
        self._lock = threading.Lock()

    @property
    @abstractmethod
    def name(self) -> str:
        ...

    def describe_endpoint(self) -> str:
        return self.name

    def close(self) -> None:
        """Release any held hardware resources (e.g., persistent serial port)."""
        return None

    def _save_preview_file(self, receipt_image: Image.Image) -> str:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        short_id = uuid.uuid4().hex[:6]
        filename = f"receipt_{stamp}_{short_id}.png"
        decorated = _decorate_receipt_preview(receipt_image)
        decorated.save(self.receipts_dir / filename, format="PNG")
        return filename

    @abstractmethod
    def print_receipt(
        self,
        receipt_image: Image.Image,
        plain_text_fallback: Optional[str] = None,
        escpos_ops: Optional[list[tuple[Any, ...]]] = None,
    ) -> str:
        """Print the receipt and return the saved preview PNG filename."""
        ...

    @abstractmethod
    def check_reachable(self) -> bool:
        ...


class MockPrinter(BasePrinter):
    """Windows/dev POS printer simulator: saves a realistic 80mm receipt PNG."""

    @property
    def name(self) -> str:
        return "mock"

    def describe_endpoint(self) -> str:
        return "mock"

    def print_receipt(
        self,
        receipt_image: Image.Image,
        plain_text_fallback: Optional[str] = None,
        escpos_ops: Optional[list[tuple[Any, ...]]] = None,
    ) -> str:
        with self._lock:
            filename = self._save_preview_file(receipt_image)
            logger.info("MockPrinter saved simulated receipt to %s", filename)
            return filename

    def check_reachable(self) -> bool:
        return True


class EscposSerialPrinter(BasePrinter):
    """Epson TM-T88IV via USB-to-RS232 serial adapter using raw ESC/POS over pyserial.

    Works on both Windows (COM* / auto-detect FTDI 0403:6001) and Linux/Raspberry Pi
    (/dev/ttyUSB* / auto-detect FTDI 0403:6001) without any OS printer driver.
    Keeps the serial handle persistently open (matching test_printer.py) to avoid
    per-job COM-port open/close overhead and repeated DTR toggles during status polling.
    """

    # Up to 512 rows per buffered GS ( L block (capped at 32 KB internally) so images
    # buffer in TM-T88IV RAM and print in one continuous smooth pass with zero stuttering.
    RASTER_STRIP_HEIGHT = 512

    def __init__(self, receipts_dir: Path, config: HardwareConfig) -> None:
        super().__init__(receipts_dir=receipts_dir, config=config)
        self._conn: Any = None
        self._conn_port: Optional[str] = None

    @property
    def name(self) -> str:
        return "escpos_serial"

    def resolve_port(self) -> Optional[str]:
        return resolve_serial_port(self.config.printer_serial_port)

    def describe_endpoint(self) -> str:
        configured = (self.config.printer_serial_port or "auto").strip()
        resolved = self.resolve_port()
        baud = int(self.config.printer_baudrate)
        if not configured or configured.lower() == "auto":
            port_label = f"{resolved} (auto)" if resolved else "auto (not found)"
        elif resolved and resolved != configured:
            port_label = f"{resolved} (auto)"
        else:
            port_label = resolved or configured
        return f"{port_label} @{baud}"

    def _open_serial(self, port: str, read_timeout: Optional[float] = None, write_timeout: Optional[float] = None) -> Any:
        import serial  # type: ignore[import-untyped]

        flow = self.config.printer_flow_control
        return serial.Serial(
            port=port,
            baudrate=int(self.config.printer_baudrate),
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE,
            timeout=float(self.config.printer_read_timeout if read_timeout is None else read_timeout),
            write_timeout=float(self.config.printer_write_timeout if write_timeout is None else write_timeout),
            dsrdtr=(flow == "dsrdtr"),
            rtscts=(flow == "rtscts"),
            xonxoff=(flow == "xonxoff"),
        )

    def _close_unlocked(self) -> None:
        conn = self._conn
        self._conn = None
        self._conn_port = None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def _ensure_open_unlocked(self, port: str) -> Any:
        if self._conn is not None:
            if getattr(self._conn, "is_open", False) and self._conn_port == port:
                return self._conn
            self._close_unlocked()
        conn = self._open_serial(port)
        self._conn = conn
        self._conn_port = port
        return conn

    def close(self) -> None:
        with self._lock:
            self._close_unlocked()

    def check_reachable(self) -> bool:
        port = self.resolve_port()
        if not port:
            return False

        # On Windows, COM ports allow only one exclusive open handle at a time.
        # If a print job is currently holding the lock, report reachable without colliding.
        if not self._lock.acquire(blocking=False):
            return True

        try:
            conn = self._ensure_open_unlocked(port)
            if self.config.printer_flow_control == "dsrdtr":
                return bool(conn.dsr)
            return True
        except Exception:
            self._close_unlocked()
            return False
        finally:
            self._lock.release()

    def build_payload(
        self,
        receipt_image: Image.Image,
        plain_text_fallback: Optional[str] = None,
        escpos_ops: Optional[list[tuple[Any, ...]]] = None,
    ) -> bytes:
        if self.config.printer_mode == "escpos_text":
            if escpos_ops:
                return build_native_receipt_payload(
                    escpos_ops,
                    target_width_px=int(self.config.printer_width_px),
                    strip_height=self.RASTER_STRIP_HEIGHT,
                    feed_lines=self.config.printer_feed_lines,
                    cut_paper=self.config.printer_cut_paper,
                    image_quality=self.config.printer_image_quality,
                )
            if plain_text_fallback:
                return build_text_receipt_payload(
                    plain_text_fallback,
                    feed_lines=self.config.printer_feed_lines,
                    cut_paper=self.config.printer_cut_paper,
                )
        return build_raster_receipt_payload(
            receipt_image,
            target_width_px=int(self.config.printer_width_px),
            strip_height=self.RASTER_STRIP_HEIGHT,
            feed_lines=self.config.printer_feed_lines,
            cut_paper=self.config.printer_cut_paper,
            trim_vertical_whitespace=True,
            image_quality=self.config.printer_image_quality,
        )

    def _write_payload_unlocked(self, conn: Any, payload: bytes) -> None:
        if len(payload) <= SERIAL_WRITE_CHUNK_BYTES:
            conn.write(payload)
        else:
            for offset in range(0, len(payload), SERIAL_WRITE_CHUNK_BYTES):
                conn.write(payload[offset : offset + SERIAL_WRITE_CHUNK_BYTES])
        conn.flush()

    def print_receipt(
        self,
        receipt_image: Image.Image,
        plain_text_fallback: Optional[str] = None,
        escpos_ops: Optional[list[tuple[Any, ...]]] = None,
    ) -> str:
        import serial  # type: ignore[import-untyped]

        with self._lock:
            target_port = self.resolve_port()
            if not target_port:
                raise RuntimeError(
                    "No POS serial printer port found (FTDI VID:PID 0403:6001 not detected). "
                    "Connect the USB-to-RS232 adapter or set a COM/tty port in Settings."
                )

            payload = self.build_payload(
                receipt_image,
                plain_text_fallback=plain_text_fallback,
                escpos_ops=escpos_ops,
            )

            t0 = time.perf_counter()
            reused = self._conn is not None and self._conn_port == target_port
            try:
                conn = self._ensure_open_unlocked(target_port)
                try:
                    self._write_payload_unlocked(conn, payload)
                except serial.SerialTimeoutException:
                    raise
                except serial.SerialException:
                    if not reused:
                        raise
                    # Cached handle may have gone stale (e.g. USB unplug/replug); reopen once.
                    self._close_unlocked()
                    conn = self._ensure_open_unlocked(target_port)
                    self._write_payload_unlocked(conn, payload)
            except serial.SerialTimeoutException as exc:
                self._close_unlocked()
                raise RuntimeError(
                    f"Printer write timed out on {target_port} "
                    f"(check that the TM-T88IV is powered on, closed, and has paper): {exc}"
                ) from exc
            except serial.SerialException as exc:
                self._close_unlocked()
                raise RuntimeError(
                    f"Serial error on {target_port}: {exc}"
                ) from exc
            elapsed = max(0.001, time.perf_counter() - t0)

            filename = self._save_preview_file(receipt_image)

            logger.info(
                "EscposSerialPrinter printed %d bytes in %.2fs (%.0f B/s) to %s @ %s baud (%s, mode=%s, quality=%s) (preview: %s)",
                len(payload),
                elapsed,
                len(payload) / elapsed,
                target_port,
                self.config.printer_baudrate,
                self.config.printer_flow_control,
                self.config.printer_mode,
                self.config.printer_image_quality,
                filename,
            )
            return filename


class EscposNetworkPrinter(BasePrinter):
    """Optional: Epson TM-T88IV over Ethernet/LAN (TCP port 9100 via python-escpos)."""

    RASTER_STRIP_HEIGHT = 512

    @property
    def name(self) -> str:
        return "escpos_network"

    def describe_endpoint(self) -> str:
        return f"{self.config.printer_host}:{self.config.printer_port}"

    def check_reachable(self) -> bool:
        try:
            with socket.create_connection(
                (self.config.printer_host, int(self.config.printer_port)),
                timeout=1.5,
            ):
                return True
        except OSError:
            return False

    def print_receipt(
        self,
        receipt_image: Image.Image,
        plain_text_fallback: Optional[str] = None,
        escpos_ops: Optional[list[tuple[Any, ...]]] = None,
    ) -> str:
        with self._lock:
            filename = self._save_preview_file(receipt_image)
            from escpos.printer import Network  # type: ignore[import-untyped]

            printer = Network(
                host=self.config.printer_host,
                port=int(self.config.printer_port),
                timeout=8,
            )
            try:
                _send_to_escpos(
                    printer,
                    self.config,
                    receipt_image,
                    plain_text_fallback,
                    strip_height=self.RASTER_STRIP_HEIGHT,
                    escpos_ops=escpos_ops,
                )
            finally:
                try:
                    printer.close()
                except Exception:
                    pass

            logger.info(
                "EscposNetworkPrinter printed receipt to %s:%s (preview: %s)",
                self.config.printer_host,
                self.config.printer_port,
                filename,
            )
            return filename


def create_printer(
    config: HardwareConfig,
    receipts_dir: Path,
    on_fallback: Optional[Callable[[str], None]] = None,
) -> BasePrinter:
    if config.printer_backend == "escpos_serial":
        try:
            import serial  # type: ignore[import-untyped]  # noqa: F401

            return EscposSerialPrinter(receipts_dir=receipts_dir, config=config)
        except Exception as exc:
            msg = f"pyserial unavailable ({exc}); install 'pyserial' to use the USB-RS232 printer. Falling back to MockPrinter."
            logger.warning(msg)
            if on_fallback:
                on_fallback(msg)
    elif config.printer_backend == "escpos_network":
        try:
            import escpos.printer  # type: ignore[import-untyped]  # noqa: F401

            return EscposNetworkPrinter(receipts_dir=receipts_dir, config=config)
        except Exception as exc:
            msg = f"python-escpos unavailable ({exc}); falling back to MockPrinter."
            logger.warning(msg)
            if on_fallback:
                on_fallback(msg)
    return MockPrinter(receipts_dir=receipts_dir, config=config)
