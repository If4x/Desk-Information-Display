"""ePaper display drivers (Waveshare 7.5" V2 800x480 4-gray/1-bit and Mock simulator)."""

from __future__ import annotations

import logging
import os
import threading
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Literal, Optional

from PIL import Image

from src.models import HardwareConfig

logger = logging.getLogger(__name__)

EPD_WIDTH = 800
EPD_HEIGHT = 480

# Exact Waveshare epd7in5_V2 4-Grayscale pixel levels (used by getbuffer_4Gray):
# 0x00 -> Black, 0x80 -> Dark Gray, 0xC0 -> Light Gray, 0xFF -> White
GRAY_BLACK = 0x00
GRAY_DARK = 0x80
GRAY_LIGHT = 0xC0
GRAY_WHITE = 0xFF

_LUT_4GRAY = [
    GRAY_BLACK if v < 64 else GRAY_DARK if v < 160 else GRAY_LIGHT if v < 224 else GRAY_WHITE
    for v in range(256)
]


def quantize_4gray(image: Image.Image) -> Image.Image:
    """Quantize any image strictly to Waveshare's 4 hardware grayscale levels."""
    return image.convert("L").point(_LUT_4GRAY, mode="L")


def quantize_1bit(image: Image.Image) -> Image.Image:
    """Convert to crisp 1-bit B&W, keeping dark gray ink black and light gray fills white."""
    gray = image.convert("L")
    return gray.point(lambda p: 255 if p >= 160 else 0, mode="1")


def _atomic_save_png(image: Image.Image, target_path: Path) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_suffix(".tmp.png")
    image.save(tmp_path, format="PNG")
    os.replace(tmp_path, target_path)


class BaseDisplay(ABC):
    width: int = EPD_WIDTH
    height: int = EPD_HEIGHT

    def __init__(
        self,
        preview_path: Path,
        rotation: int = 0,
        grayscale_mode: Literal["4gray", "1bit"] = "4gray",
    ) -> None:
        self.preview_path = preview_path
        self.rotation = rotation
        self.grayscale_mode = grayscale_mode
        self._lock = threading.Lock()

    @property
    @abstractmethod
    def name(self) -> str:
        ...

    def _prepare_image(self, image: Image.Image) -> Image.Image:
        img = image.convert("L")
        if self.rotation in (90, 180, 270):
            img = img.rotate(self.rotation, expand=True)
        if img.size != (self.width, self.height):
            resample = getattr(Image, "Resampling", Image).LANCZOS
            img = img.resize((self.width, self.height), resample)
        if self.grayscale_mode == "4gray":
            return quantize_4gray(img)
        return quantize_1bit(img)

    @abstractmethod
    def show(self, image: Image.Image) -> None:
        ...

    def sleep(self) -> None:
        pass


class MockDisplay(BaseDisplay):
    """Cross-platform display simulator: saves the exact 4-gray/1-bit 800x480 PNG for Web UI."""

    @property
    def name(self) -> str:
        return f"mock ({self.grayscale_mode})"

    def show(self, image: Image.Image) -> None:
        with self._lock:
            prepared = self._prepare_image(image)
            _atomic_save_png(prepared.convert("L"), self.preview_path)
            logger.debug("MockDisplay updated preview at %s", self.preview_path)


class Waveshare7in5V2Display(BaseDisplay):
    """Driver wrapper for Waveshare 7.5-inch e-Paper V2 (800x480, 4-Gray & 1-Bit)."""

    def __init__(
        self,
        preview_path: Path,
        rotation: int = 0,
        grayscale_mode: Literal["4gray", "1bit"] = "4gray",
    ) -> None:
        super().__init__(preview_path=preview_path, rotation=rotation, grayscale_mode=grayscale_mode)
        self._epd = None

    @property
    def name(self) -> str:
        return f"waveshare_epd7in5_v2 ({self.grayscale_mode})"

    def _load_epd(self):
        if self._epd is None:
            from waveshare_epd import epd7in5_V2  # type: ignore[import-not-found]

            self._epd = epd7in5_V2.EPD()
        return self._epd

    def show(self, image: Image.Image) -> None:
        with self._lock:
            prepared = self._prepare_image(image)
            # Always keep Web UI preview synchronized
            _atomic_save_png(prepared.convert("L"), self.preview_path)

            epd = self._load_epd()
            supports_4gray = (
                hasattr(epd, "init_4Gray")
                and hasattr(epd, "getbuffer_4Gray")
                and hasattr(epd, "display_4Gray")
            )
            if self.grayscale_mode == "4gray" and supports_4gray:
                epd.init_4Gray()
                epd.display_4Gray(epd.getbuffer_4Gray(prepared))
            else:
                if self.grayscale_mode == "4gray" and not supports_4gray:
                    logger.warning(
                        "Installed waveshare_epd epd7in5_V2 driver does not expose 4-Gray methods; using 1-bit mode."
                    )
                bw_img = quantize_1bit(prepared)
                epd.init()
                epd.display(epd.getbuffer(bw_img))

            # Putting the ePaper controller to deep sleep after every update
            # prevents high-voltage stress and extends display lifespan.
            epd.sleep()
            logger.info("Waveshare 7.5\" V2 display refreshed (%s) and put to sleep.", self.grayscale_mode)

    def sleep(self) -> None:
        with self._lock:
            if self._epd is not None:
                try:
                    self._epd.sleep()
                except Exception as exc:
                    logger.warning("Failed to sleep Waveshare display: %s", exc)


def create_display(
    config: HardwareConfig,
    preview_path: Path,
    on_fallback: Optional[callable] = None,
) -> BaseDisplay:
    if config.display_backend == "waveshare_epd7in5_v2":
        try:
            # Verify library is importable before committing to hardware driver
            import waveshare_epd.epd7in5_V2  # type: ignore[import-not-found]  # noqa: F401

            return Waveshare7in5V2Display(
                preview_path=preview_path,
                rotation=config.display_rotation,
                grayscale_mode=config.display_grayscale_mode,
            )
        except Exception as exc:
            msg = f"Waveshare 7.5\" V2 driver unavailable ({exc}); falling back to MockDisplay."
            logger.warning(msg)
            if on_fallback:
                on_fallback(msg)
    return MockDisplay(
        preview_path=preview_path,
        rotation=config.display_rotation,
        grayscale_mode=config.display_grayscale_mode,
    )
