"""Black & white image conversion and dithering optimized for 80mm thermal POS printers."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
from typing import Union

from PIL import Image, ImageEnhance, ImageOps

from src.models import DitherMethod

# Classic 4x4 Bayer ordered dithering threshold matrix (0..255)
_BAYER_4X4 = [
    [15, 135, 45, 165],
    [195, 75, 225, 105],
    [60, 180, 30, 150],
    [240, 120, 210, 90],
]


def _atkinson_dither(gray: Image.Image) -> Image.Image:
    """Atkinson dithering — diffuses 6/8 of quantization error, keeping thermal prints crisp."""
    w, h = gray.size
    buf = list(gray.tobytes())
    out = bytearray(w * h)

    for y in range(h):
        row_offset = y * w
        for x in range(w):
            idx = row_offset + x
            old = buf[idx]
            new = 255 if old >= 128 else 0
            out[idx] = new
            err = (old - new) >> 3  # 1/8 of error distributed to 6 neighbors
            if err == 0:
                continue
            if x + 1 < w:
                buf[idx + 1] += err
            if x + 2 < w:
                buf[idx + 2] += err
            if y + 1 < h:
                next_row = idx + w
                if x - 1 >= 0:
                    buf[next_row - 1] += err
                buf[next_row] += err
                if x + 1 < w:
                    buf[next_row + 1] += err
            if y + 2 < h:
                buf[idx + 2 * w] += err

    result = Image.frombytes("L", (w, h), bytes(out))
    return result.convert("1", dither=Image.Dither.NONE)


def _bayer_dither(gray: Image.Image) -> Image.Image:
    w, h = gray.size
    src = gray.tobytes()
    out = bytearray(w * h)
    for y in range(h):
        b_row = _BAYER_4X4[y & 3]
        row_offset = y * w
        for x in range(w):
            out[row_offset + x] = 255 if src[row_offset + x] > b_row[x & 3] else 0
    return Image.frombytes("L", (w, h), bytes(out)).convert("1", dither=Image.Dither.NONE)


def convert_to_thermal_bw(
    source: Union[Image.Image, bytes, Path],
    max_width: int = 576,
    method: DitherMethod = DitherMethod.ATKINSON,
    contrast: float = 1.15,
    brightness: float = 1.0,
    threshold: int = 128,
    max_height: int = 1400,
) -> Image.Image:
    """Convert any input image to a crisp 1-bit monochrome image sized for a thermal printer."""
    if isinstance(source, bytes):
        img = Image.open(BytesIO(source))
    elif isinstance(source, Path):
        img = Image.open(source)
    else:
        img = source.copy()

    # Respect smartphone camera EXIF rotation
    img = ImageOps.exif_transpose(img)

    # Composite transparency onto clean white paper background
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        white_bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        img = Image.alpha_composite(white_bg, rgba).convert("RGB")

    # Resize to fit thermal printer width (and sensible height cap)
    w, h = img.size
    if w > 0 and h > 0:
        scale = min(max_width / float(w), max_height / float(h), 1.0)
        # Upscale very small icons slightly only if desired; keep aspect ratio
        if scale < 1.0:
            new_w = max(1, int(round(w * scale)))
            new_h = max(1, int(round(h * scale)))
            resample = getattr(Image, "Resampling", Image).LANCZOS
            img = img.resize((new_w, new_h), resample)

    gray = img.convert("L")

    if abs(brightness - 1.0) > 0.01:
        gray = ImageEnhance.Brightness(gray).enhance(brightness)
    if abs(contrast - 1.0) > 0.01:
        gray = ImageEnhance.Contrast(gray).enhance(contrast)

    if method == DitherMethod.ATKINSON:
        return _atkinson_dither(gray)
    if method == DitherMethod.FLOYD_STEINBERG:
        return gray.convert("1", dither=Image.Dither.FLOYDSTEINBERG)
    if method == DitherMethod.BAYER:
        return _bayer_dither(gray)
    # Threshold (great for line art, diagrams, QR codes)
    t = max(1, min(254, int(threshold)))
    return gray.point(lambda p: 255 if p >= t else 0, mode="1")
