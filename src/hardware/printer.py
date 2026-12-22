"""POS thermal printer drivers (Epson TM-T88IV via USB-to-RS232 Serial, LAN, or Mock simulator)."""

from __future__ import annotations

import logging
import socket
import threading
import uuid
from abc import ABC, abstractmethod
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from PIL import Image, ImageDraw

from src.models import HardwareConfig

logger = logging.getLogger(__name__)


def list_serial_ports() -> list[dict[str, str]]:
    """Return available USB-to-RS232 / serial ports detected on the host."""
    try:
        from serial.tools import list_ports  # type: ignore[import-untyped]

        ports = []
        for p in sorted(list_ports.comports(), key=lambda x: x.device):
            ports.append(
                {
                    "device": p.device,
                    "description": p.description or "",
                    "hwid": p.hwid or "",
                }
            )
        return ports
    except Exception:
        return []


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
) -> None:
    """Send either native ESC/POS text or strip-sliced raster bitmap to a python-escpos printer."""
    if config.printer_mode == "escpos_text" and plain_text_fallback:
        printer.set(align="left", font="a", width=1, height=1)
        printer.text(plain_text_fallback)
        printer.text("\n\n")
    else:
        img = receipt_image.convert("1")
        target_w = int(config.printer_width_px)
        if img.width > target_w:
            ratio = target_w / float(img.width)
            new_h = max(1, int(img.height * ratio))
            resample = getattr(Image, "Resampling", Image).LANCZOS
            img = img.resize((target_w, new_h), resample).convert("1")

        for top in range(0, img.height, strip_height):
            bottom = min(top + strip_height, img.height)
            strip = img.crop((0, top, img.width, bottom))
            printer.image(strip, impl="bitImageRaster")

        printer.text("\n")

    if config.printer_cut_paper:
        printer.cut()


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

    def print_receipt(
        self,
        receipt_image: Image.Image,
        plain_text_fallback: Optional[str] = None,
    ) -> str:
        with self._lock:
            filename = self._save_preview_file(receipt_image)
            logger.info("MockPrinter saved simulated receipt to %s", filename)
            return filename

    def check_reachable(self) -> bool:
        return True


class EscposSerialPrinter(BasePrinter):
    """Epson TM-T88IV M129H via USB-to-RS232 serial adapter (python-escpos + pyserial)."""

    # Smaller raster strip height keeps serial buffer happy at 19200/38400 baud
    RASTER_STRIP_HEIGHT = 128

    @property
    def name(self) -> str:
        return "escpos_serial"

    def check_reachable(self) -> bool:
        port = (self.config.printer_serial_port or "").strip()
        if not port:
            return False
        try:
            import serial  # type: ignore[import-untyped]

            with serial.Serial(
                port=port,
                baudrate=int(self.config.printer_baudrate),
                timeout=0.6,
            ):
                return True
        except Exception:
            return False

    def print_receipt(
        self,
        receipt_image: Image.Image,
        plain_text_fallback: Optional[str] = None,
    ) -> str:
        with self._lock:
            filename = self._save_preview_file(receipt_image)
            from escpos.printer import Serial  # type: ignore[import-untyped]

            flow = self.config.printer_flow_control
            printer = Serial(
                devfile=self.config.printer_serial_port,
                baudrate=int(self.config.printer_baudrate),
                bytesize=8,
                parity="N",
                stopbits=1,
                timeout=4.0,
                dsrdtr=(flow == "dsrdtr"),
                rtscts=(flow == "rtscts"),
            )
            try:
                if flow == "xonxoff" and getattr(printer, "device", None) is not None:
                    printer.device.xonxoff = True
                _send_to_escpos(
                    printer,
                    self.config,
                    receipt_image,
                    plain_text_fallback,
                    strip_height=self.RASTER_STRIP_HEIGHT,
                )
            finally:
                try:
                    printer.close()
                except Exception:
                    pass

            logger.info(
                "EscposSerialPrinter printed receipt to %s @ %s baud (%s) (preview: %s)",
                self.config.printer_serial_port,
                self.config.printer_baudrate,
                flow,
                filename,
            )
            return filename


class EscposNetworkPrinter(BasePrinter):
    """Optional: Epson TM-T88IV over Ethernet/LAN (TCP port 9100 via python-escpos)."""

    RASTER_STRIP_HEIGHT = 256

    @property
    def name(self) -> str:
        return "escpos_network"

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
    on_fallback: Optional[callable] = None,
) -> BasePrinter:
    if config.printer_backend == "escpos_serial":
        try:
            import escpos.printer  # type: ignore[import-untyped]  # noqa: F401
            import serial  # type: ignore[import-untyped]  # noqa: F401

            return EscposSerialPrinter(receipts_dir=receipts_dir, config=config)
        except Exception as exc:
            msg = f"USB-RS232 serial printer dependencies unavailable ({exc}); falling back to MockPrinter."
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
