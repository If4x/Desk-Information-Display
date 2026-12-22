"""Unit tests for B&W thermal image conversion and dithering algorithms."""

from __future__ import annotations

from io import BytesIO

import pytest
from PIL import Image, ImageDraw

from src.models import DitherMethod
from src.rendering.image_processing import convert_to_thermal_bw


def _make_gradient_image(w: int = 800, h: int = 400) -> Image.Image:
    img = Image.new("RGB", (w, h))
    draw = ImageDraw.Draw(img)
    for x in range(w):
        val = int((x / max(1, w - 1)) * 255)
        draw.line((x, 0, x, h), fill=(val, val, val))
    return img


@pytest.mark.parametrize(
    "method",
    [
        DitherMethod.ATKINSON,
        DitherMethod.FLOYD_STEINBERG,
        DitherMethod.BAYER,
        DitherMethod.THRESHOLD,
    ],
)
def test_convert_to_thermal_bw_all_methods(method: DitherMethod) -> None:
    src = _make_gradient_image(900, 450)
    out = convert_to_thermal_bw(src, max_width=576, method=method, contrast=1.15)
    assert out.mode == "1"
    assert out.width == 576
    assert out.height == 288
    # Gradient image must produce both black (0) and white (255) pixels
    colors = {c for _, c in (out.getcolors() or [])}
    assert 0 in colors and 255 in colors


def test_convert_rgba_transparency_onto_white() -> None:
    img = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
    buf = BytesIO()
    img.save(buf, format="PNG")
    out = convert_to_thermal_bw(buf.getvalue(), max_width=576, method=DitherMethod.THRESHOLD)
    assert out.mode == "1"
    # Fully transparent image should composite onto white paper (255), not solid black
    extrema = out.getextrema()
    assert extrema == (255, 255)
