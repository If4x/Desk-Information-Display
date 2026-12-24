"""1-bit monochrome thermal receipt table parser and renderer.

Supports Markdown pipe tables with optional ``{{table ...}}`` styling directives,
multiple border styles (solid, dotted, dashed, double, rounded, horizontal, none),
grid modes, patterned 1-bit cell backgrounds (white, light, medium, hatch, black),
alternating row stripes, column widths, alignments, and per-cell inline tags.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
import shlex
from typing import Callable, Optional

from PIL import Image, ImageDraw

from src.rendering.fonts import get_font, text_size, wrap_text

BLACK = 0
WHITE = 255

_SEP_CELL_RE = re.compile(r"^:?-{2,}:?$")
_CELL_TAG_RE = re.compile(r"^\[([^\]]+)\]\s*(.*)$")

BORDER_STYLES = {"none", "solid", "double", "dashed", "dotted", "rounded", "horizontal"}
GRID_MODES = {"all", "rows", "cols", "outer", "inner", "none"}
FILL_ALIASES: dict[str, str] = {
    "white": "white",
    "none": "white",
    "clear": "white",
    "light": "light",
    "lightgray": "light",
    "lightgrey": "light",
    "light_gray": "light",
    "light_grey": "light",
    "gray": "light",
    "grey": "light",
    "medium": "medium",
    "midgray": "medium",
    "midgrey": "medium",
    "mid_gray": "medium",
    "mid_grey": "medium",
    "shaded": "medium",
    "darkgrey": "medium",
    "darkgray": "medium",
    "hatch": "hatch",
    "hatched": "hatch",
    "striped": "hatch",
    "diagonal": "hatch",
    "black": "black",
    "dark": "black",
    "inverted": "black",
    "solid": "black",
}


@dataclass
class TableOptions:
    border: str = "solid"
    grid: str = "all"
    header: str = "light"
    header_explicit: bool = False
    stripe: str = "none"
    fill: str = "white"
    size: str = "normal"  # small | normal | large
    widths: list[float] = field(default_factory=list)
    default_align: str = "left"  # left | center | right
    square: bool = False
    row_height: int = 0
    max_width: int = 0
    cols: int = 0
    rows: int = 0


@dataclass
class TableCell:
    text: str
    bg: Optional[str] = None
    bold: Optional[bool] = None
    align: Optional[str] = None


@dataclass
class ParsedTable:
    options: TableOptions
    rows: list[list[TableCell]]
    col_aligns: list[str]
    has_header: bool


def normalize_fill(value: Optional[str], default: str = "white") -> str:
    if not value:
        return default
    return FILL_ALIASES.get(value.strip().lower(), default)


def parse_table_options(attr_str: str) -> TableOptions:
    """Parse attributes from ``{{table border=dotted header=black stripe=light ...}}``."""
    opts = TableOptions()
    raw = (attr_str or "").strip()
    if not raw:
        return opts

    try:
        tokens = shlex.split(raw)
    except ValueError:
        tokens = raw.split()

    attrs: dict[str, str] = {}
    for tok in tokens:
        if "=" in tok:
            k, v = tok.split("=", 1)
            attrs[k.strip().lower()] = v.strip()
        else:
            # Allow bare shorthand tokens like `compact`, `borderless`, or `square`
            low = tok.strip().lower()
            if low == "compact":
                attrs["size"] = "small"
            elif low == "borderless":
                attrs["border"] = "none"
            elif low == "square":
                attrs["square"] = "true"

    border = attrs.get("border", "solid").lower()
    if border == "rules":
        border = "horizontal"
    if border not in BORDER_STYLES:
        border = "solid"
    opts.border = border

    if "grid" in attrs:
        g = attrs["grid"].lower()
        opts.grid = g if g in GRID_MODES else "all"
    elif border == "none":
        opts.grid = "none"
    elif border == "horizontal":
        opts.grid = "rows"
    else:
        opts.grid = "all"

    if "header" in attrs:
        h_raw = attrs["header"].lower()
        opts.header_explicit = True
        if h_raw in ("none", "off", "false", "0"):
            opts.header = "none"
        else:
            opts.header = normalize_fill(h_raw, default="light")

    if "stripe" in attrs or "zebra" in attrs:
        s_raw = (attrs.get("stripe") or attrs.get("zebra") or "none").lower()
        if s_raw in ("none", "off", "false", "0", "white"):
            opts.stripe = "none"
        else:
            opts.stripe = normalize_fill(s_raw, default="light")

    if "fill" in attrs or "bg" in attrs:
        f_raw = attrs.get("fill") or attrs.get("bg") or "white"
        opts.fill = normalize_fill(f_raw, default="white")

    size = attrs.get("size", "").lower()
    if attrs.get("compact", "").lower() in ("1", "true", "yes", "on"):
        size = "small"
    if size in ("small", "compact", "sm"):
        opts.size = "small"
    elif size in ("large", "lg", "big"):
        opts.size = "large"
    else:
        opts.size = "normal"

    align = attrs.get("align", "").lower()
    if align in ("left", "center", "right"):
        opts.default_align = align

    if "widths" in attrs:
        parts = [p.strip().rstrip("%") for p in re.split(r"[,:/\s]+", attrs["widths"]) if p.strip()]
        parsed_w: list[float] = []
        for p in parts:
            try:
                val = float(p)
                if val > 0:
                    parsed_w.append(val)
            except ValueError:
                pass
        opts.widths = parsed_w

    if attrs.get("square", "").lower() in ("1", "true", "yes", "on"):
        opts.square = True

    for key in ("row_height", "height", "cell_height"):
        if key in attrs:
            try:
                opts.row_height = max(0, min(260, int(attrs[key])))
            except ValueError:
                pass
            break

    if "width" in attrs:
        try:
            opts.max_width = max(120, min(576, int(attrs["width"])))
        except ValueError:
            pass

    if "cols" in attrs:
        try:
            opts.cols = max(1, min(12, int(attrs["cols"])))
        except ValueError:
            pass

    if "rows" in attrs:
        try:
            opts.rows = max(1, min(20, int(attrs["rows"])))
        except ValueError:
            pass

    return opts


def is_table_pipe_line(line: str, allow_unframed: bool = False) -> bool:
    s = line.strip()
    if not s or "|" not in s:
        return False
    if s.startswith("|"):
        return s.count("|") >= 2
    return allow_unframed and s.count("|") >= 1


def _split_pipe_row(line: str) -> list[str]:
    """Split a Markdown pipe row while respecting escaped ``\\|`` characters."""
    s = line.strip()
    has_outer_left = s.startswith("|")
    if has_outer_left:
        s = s[1:]
        if s.endswith("|") and not s.endswith("\\|"):
            s = s[:-1]

    cells: list[str] = []
    buf: list[str] = []
    i = 0
    while i < len(s):
        ch = s[i]
        if ch == "\\" and i + 1 < len(s) and s[i + 1] == "|":
            buf.append("|")
            i += 2
            continue
        if ch == "|":
            cells.append("".join(buf).strip())
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    cells.append("".join(buf).strip())
    return cells


def _is_separator_cells(cells: list[str]) -> bool:
    return bool(cells) and all(_SEP_CELL_RE.match(c.strip()) for c in cells)


def _parse_separator_aligns(cells: list[str], default_align: str) -> list[str]:
    aligns: list[str] = []
    for c in cells:
        s = c.strip()
        left_c = s.startswith(":")
        right_c = s.endswith(":")
        if left_c and right_c:
            aligns.append("center")
        elif right_c:
            aligns.append("right")
        elif left_c:
            aligns.append("left")
        else:
            aligns.append(default_align)
    return aligns


def _parse_cell_inline_style(raw_text: str) -> TableCell:
    """Parse optional leading ``[light bold right]`` tag and ``**bold**`` markers."""
    text = raw_text.strip()
    bg: Optional[str] = None
    bold: Optional[bool] = None
    align: Optional[str] = None

    m = _CELL_TAG_RE.match(text)
    if m:
        tag_content = m.group(1).strip()
        rest = m.group(2).strip()
        tokens = tag_content.split()
        if tokens:
            parsed_bg: Optional[str] = None
            parsed_bold: Optional[bool] = None
            parsed_align: Optional[str] = None
            all_valid = True
            for tok in tokens:
                low = tok.lower()
                if low.startswith("bg=") or low.startswith("fill="):
                    val = low.split("=", 1)[1]
                    if val in FILL_ALIASES:
                        parsed_bg = FILL_ALIASES[val]
                    else:
                        all_valid = False
                        break
                elif low in FILL_ALIASES:
                    parsed_bg = FILL_ALIASES[low]
                elif low in ("bold", "b"):
                    parsed_bold = True
                elif low in ("left", "center", "right"):
                    parsed_align = low
                else:
                    all_valid = False
                    break
            if all_valid:
                bg = parsed_bg
                bold = parsed_bold
                align = parsed_align
                text = rest

    if text.startswith("**") and text.endswith("**") and len(text) > 4:
        bold = True
        text = text[2:-2].strip()

    return TableCell(text=text, bg=bg, bold=bold, align=align)


def parse_markdown_table(
    raw_lines: list[str],
    options: Optional[TableOptions] = None,
    interpolate: Optional[Callable[[str], str]] = None,
    allow_unframed: bool = False,
) -> Optional[ParsedTable]:
    """Parse a block of pipe lines (or shorthand ``cols=N rows=M``) into a normalized ``ParsedTable``."""
    opts = options or TableOptions()
    raw_rows = [_split_pipe_row(ln) for ln in raw_lines if is_table_pipe_line(ln, allow_unframed=allow_unframed)]

    # Support shorthand empty game grids like `{{table border=solid square=true cols=3 rows=3}}`
    if not raw_rows and opts.cols > 0 and opts.rows > 0:
        raw_rows = [["" for _ in range(opts.cols)] for _ in range(opts.rows)]

    if not raw_rows:
        return None

    has_sep = len(raw_rows) >= 2 and _is_separator_cells(raw_rows[1])
    sep_aligns: list[str] = []
    if has_sep:
        sep_aligns = _parse_separator_aligns(raw_rows[1], opts.default_align)
        data_rows_raw = [raw_rows[0]] + [r for r in raw_rows[2:] if not _is_separator_cells(r)]
    else:
        data_rows_raw = [r for r in raw_rows if not _is_separator_cells(r)]

    if not data_rows_raw:
        return None

    num_cols = max(opts.cols, max(len(r) for r in data_rows_raw))
    if num_cols <= 0:
        return None

    col_aligns = [
        sep_aligns[c] if c < len(sep_aligns) else opts.default_align
        for c in range(num_cols)
    ]

    parsed_rows: list[list[TableCell]] = []
    for raw_r in data_rows_raw:
        padded = list(raw_r) + [""] * (num_cols - len(raw_r))
        row_cells: list[TableCell] = []
        for raw_cell in padded:
            resolved = interpolate(raw_cell) if interpolate is not None else raw_cell
            row_cells.append(_parse_cell_inline_style(resolved))
        parsed_rows.append(row_cells)

    first_row_all_empty = all(not c.text and c.bg is None for c in parsed_rows[0])
    if opts.header_explicit:
        has_header = opts.header != "none"
    else:
        has_header = has_sep and not first_row_all_empty

    return ParsedTable(
        options=opts,
        rows=parsed_rows,
        col_aligns=col_aligns,
        has_header=has_header,
    )


# ---------------------------------------------------------------------------
# 1-bit Thermal Pattern & Border Drawing Helpers
# ---------------------------------------------------------------------------

def _make_pattern_tile(style: str) -> Optional[Image.Image]:
    if style == "light":
        # Airy staggered 1-bit stipple (~5.5% ink) — soft light grey on thermal paper
        tile = Image.new("L", (6, 6), WHITE)
        tile.putpixel((1, 1), BLACK)
        tile.putpixel((4, 4), BLACK)
        return tile
    if style == "medium":
        # Crisp medium grey stipple (~12.5% ink)
        tile = Image.new("L", (4, 4), WHITE)
        tile.putpixel((0, 0), BLACK)
        tile.putpixel((2, 2), BLACK)
        return tile
    if style == "hatch":
        # Clean diagonal hatching (45-degree lines spaced 6px apart)
        tile = Image.new("L", (6, 6), WHITE)
        for y in range(6):
            for x in range(6):
                if (x + y) % 6 == 0:
                    tile.putpixel((x, y), BLACK)
        return tile
    return None


def _fill_rect_pattern(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    fill_style: str,
) -> None:
    if fill_style == "white" or x1 <= x0 or y1 <= y0:
        return
    if fill_style == "black":
        draw.rectangle((x0, y0, x1, y1), fill=BLACK)
        return
    tile = _make_pattern_tile(fill_style)
    if tile is None:
        return
    w = x1 - x0 + 1
    h = y1 - y0 + 1
    patch = Image.new("L", (w, h), WHITE)
    tw, th = tile.size
    for ty in range(0, h, th):
        for tx in range(0, w, tw):
            patch.paste(tile, (tx, ty))
    canvas.paste(patch, (x0, y0))


def _draw_styled_hline(
    draw: ImageDraw.ImageDraw,
    x0: int,
    x1: int,
    y: int,
    style: str,
    width: int = 1,
) -> None:
    if style == "none" or x1 <= x0:
        return
    if style == "dotted":
        step = 5
        for x in range(x0, x1 + 1, step):
            draw.rectangle((x, y, min(x + width, x1), y + width - 1), fill=BLACK)
    elif style == "dashed":
        dash, gap = 8, 5
        x = x0
        while x <= x1:
            draw.line((x, y, min(x + dash - 1, x1), y), fill=BLACK, width=width)
            x += dash + gap
    elif style == "double":
        draw.line((x0, y - 1, x1, y - 1), fill=BLACK, width=1)
        draw.line((x0, y + 2, x1, y + 2), fill=BLACK, width=1)
    else:
        draw.line((x0, y, x1, y), fill=BLACK, width=width)


def _draw_styled_vline(
    draw: ImageDraw.ImageDraw,
    x: int,
    y0: int,
    y1: int,
    style: str,
    width: int = 1,
) -> None:
    if style == "none" or y1 <= y0:
        return
    if style == "dotted":
        step = 5
        for y in range(y0, y1 + 1, step):
            draw.rectangle((x, y, x + width - 1, min(y + width, y1)), fill=BLACK)
    elif style == "dashed":
        dash, gap = 8, 5
        y = y0
        while y <= y1:
            draw.line((x, y, x, min(y + dash - 1, y1)), fill=BLACK, width=width)
            y += dash + gap
    elif style == "double":
        draw.line((x - 1, y0, x - 1, y1), fill=BLACK, width=1)
        draw.line((x + 2, y0, x + 2, y1), fill=BLACK, width=1)
    else:
        draw.line((x, y0, x, y1), fill=BLACK, width=width)


def _draw_cell_text(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    font,
    bg_style: str,
) -> None:
    if bg_style == "black":
        draw.text((x, y), text, fill=WHITE, font=font)
        return
    if bg_style in ("light", "medium", "hatch"):
        # Clean 1px white knockout halo keeps black text razor-sharp over 1-bit stipple/hatch
        for ox, oy in ((-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (1, -1), (-1, 1), (1, 1)):
            draw.text((x + ox, y + oy), text, fill=WHITE, font=font)
    draw.text((x, y), text, fill=BLACK, font=font)


def _compute_col_widths(
    table: ParsedTable,
    total_w: int,
    measure_draw: ImageDraw.ImageDraw,
    reg_font,
    bold_font,
    pad_x: int,
) -> list[int]:
    num_cols = len(table.col_aligns)
    if num_cols == 1:
        return [total_w]

    min_col = max(38, min(64, total_w // (num_cols + 1)))

    if table.options.widths and len(table.options.widths) >= num_cols:
        weights = table.options.widths[:num_cols]
        s = sum(weights) or float(num_cols)
        cols = [max(min_col, int(round(total_w * (w / s)))) for w in weights]
    else:
        natural = [min_col] * num_cols
        for r_idx, row in enumerate(table.rows):
            is_hdr = table.has_header and r_idx == 0
            for c_idx, cell in enumerate(row):
                f = bold_font if (is_hdr or cell.bold) else reg_font
                tw = text_size(measure_draw, cell.text or " ", f)[0]
                natural[c_idx] = max(natural[c_idx], tw + pad_x * 2 + 4)

        sum_nat = sum(natural)
        if sum_nat <= total_w:
            extra = total_w - sum_nat
            cols = [
                natural[c] + int(round(extra * (natural[c] / float(sum_nat))))
                for c in range(num_cols)
            ]
        else:
            # Keep short columns compact and wrap wide columns gracefully
            fair = total_w / float(num_cols)
            cols = [0] * num_cols
            remaining_w = total_w
            wide_indices: list[int] = []
            for c in range(num_cols):
                if natural[c] <= fair:
                    cols[c] = max(min_col, natural[c])
                    remaining_w -= cols[c]
                else:
                    wide_indices.append(c)
            if not wide_indices:
                cols = [max(min_col, int(total_w * natural[c] / sum_nat)) for c in range(num_cols)]
            else:
                wide_nat_sum = sum(natural[c] for c in wide_indices) or 1
                for c in wide_indices:
                    share = int(round(remaining_w * (natural[c] / float(wide_nat_sum))))
                    cols[c] = max(min_col, share)

    # Adjust rounding drift on the widest column so columns sum to exact total_w
    diff = total_w - sum(cols)
    if diff != 0:
        widest = max(range(num_cols), key=lambda c: cols[c])
        cols[widest] = max(min_col, cols[widest] + diff)
        # Final clamp if still off
        final_diff = total_w - sum(cols)
        if final_diff != 0:
            cols[-1] = max(24, cols[-1] + final_diff)
    return cols


def render_table_image(
    table: ParsedTable,
    width_px: int,
    font_scale: float = 1.0,
) -> Image.Image:
    """Render a ``ParsedTable`` as a crisp 1-bit monochrome Pillow image of exact width ``width_px``."""
    opts = table.options
    base_size = 15 if opts.size == "small" else 20 if opts.size == "large" else 17
    font_px = max(12, int(round(base_size * font_scale)))
    reg_font = get_font(font_px, bold=False)
    bold_font = get_font(font_px, bold=True)

    pad_x = 6 if opts.size == "small" else 10 if opts.size == "large" else 8
    pad_y = 6 if opts.size == "small" else 10 if opts.size == "large" else 8
    line_gap = 4

    target_w = min(width_px, opts.max_width) if opts.max_width > 0 else width_px
    outer_pad = 3 if opts.border == "double" else 1 if opts.border != "none" else 0
    inner_total_w = max(80, target_w - outer_pad * 2)

    measure_img = Image.new("L", (16, 16), WHITE)
    measure_draw = ImageDraw.Draw(measure_img)

    if opts.square and not opts.widths:
        # Equal column widths for crisp square game grids (Tic-Tac-Toe, Sudoku, Bingo)
        num_cols = len(table.col_aligns)
        base_cw = inner_total_w // num_cols
        col_widths = [base_cw] * num_cols
        col_widths[-1] += inner_total_w - sum(col_widths)
    else:
        col_widths = _compute_col_widths(table, inner_total_w, measure_draw, reg_font, bold_font, pad_x)

    # Pre-wrap every cell and determine row heights
    wrapped_grid: list[list[tuple[list[str], object, str, str]]] = []
    row_heights: list[int] = []

    sample_h = max(12, measure_draw.textbbox((0, 0), "Mg", font=reg_font)[3] - measure_draw.textbbox((0, 0), "Mg", font=reg_font)[1])
    min_row_h = sample_h + pad_y * 2
    if opts.square:
        square_cell_h = max(36, min(170, int(round(sum(col_widths) / max(1, len(col_widths))))))
        min_row_h = max(min_row_h, square_cell_h)
    if opts.row_height > 0:
        min_row_h = max(min_row_h, opts.row_height)

    for r_idx, row in enumerate(table.rows):
        is_hdr = table.has_header and r_idx == 0
        data_idx = r_idx - 1 if table.has_header else r_idx
        row_items: list[tuple[list[str], object, str, str]] = []
        max_cell_h = (sample_h + pad_y * 2) if is_hdr else min_row_h

        for c_idx, cell in enumerate(row):
            # Resolve background
            if cell.bg is not None:
                bg = cell.bg
            elif is_hdr:
                bg = opts.header if opts.header != "none" else "white"
            elif opts.stripe != "none" and (data_idx % 2 == 1):
                bg = opts.stripe
            else:
                bg = opts.fill

            # Resolve bold & alignment
            is_bold = bool(cell.bold) if cell.bold is not None else (is_hdr or bg == "black")
            font = bold_font if is_bold else reg_font
            align = cell.align or table.col_aligns[c_idx]

            avail_w = max(20, col_widths[c_idx] - pad_x * 2)
            lines = wrap_text(measure_draw, cell.text, font, avail_w) if cell.text else [""]

            total_text_h = 0
            for ln in lines:
                bbox = measure_draw.textbbox((0, 0), ln or " ", font=font)
                total_text_h += max(sample_h, bbox[3] - bbox[1])
            if len(lines) > 1:
                total_text_h += line_gap * (len(lines) - 1)
            max_cell_h = max(max_cell_h, total_text_h + pad_y * 2)
            row_items.append((lines, font, bg, align))

        wrapped_grid.append(row_items)
        row_heights.append(max_cell_h)

    total_h = outer_pad * 2 + sum(row_heights) + 1
    canvas = Image.new("L", (target_w, total_h), WHITE)
    draw = ImageDraw.Draw(canvas)

    # Column X boundaries & Row Y boundaries
    col_xs = [outer_pad]
    for cw in col_widths:
        col_xs.append(col_xs[-1] + cw)

    row_ys = [outer_pad]
    for rh in row_heights:
        row_ys.append(row_ys[-1] + rh)

    # 1. Fill cell backgrounds
    for r_idx, row_items in enumerate(wrapped_grid):
        ry0, ry1 = row_ys[r_idx], row_ys[r_idx + 1]
        for c_idx, (_, _, bg, _) in enumerate(row_items):
            if bg != "white":
                cx0, cx1 = col_xs[c_idx], col_xs[c_idx + 1]
                _fill_rect_pattern(canvas, draw, cx0, ry0, cx1, ry1, bg)

    # Clip rounded corners cleanly if border == "rounded"
    x_left, x_right = col_xs[0], col_xs[-1]
    y_top, y_bot = row_ys[0], row_ys[-1]
    if opts.border == "rounded":
        mask = Image.new("L", (target_w, total_h), 0)
        ImageDraw.Draw(mask).rounded_rectangle((x_left, y_top, x_right, y_bot), radius=10, fill=255)
        white_bg = Image.new("L", (target_w, total_h), WHITE)
        canvas = Image.composite(canvas, white_bg, mask)
        draw = ImageDraw.Draw(canvas)

    # 2. Draw text inside each cell
    for r_idx, row_items in enumerate(wrapped_grid):
        ry0, ry1 = row_ys[r_idx], row_ys[r_idx + 1]
        row_h = ry1 - ry0
        for c_idx, (lines, font, bg, align) in enumerate(row_items):
            cx0, cx1 = col_xs[c_idx], col_xs[c_idx + 1]
            cell_w = cx1 - cx0

            # Measure total block height to vertically center neatly
            line_metrics = []
            block_h = 0
            for ln in lines:
                bbox = draw.textbbox((0, 0), ln or " ", font=font)
                lw = bbox[2] - bbox[0]
                lh = max(sample_h, bbox[3] - bbox[1])
                line_metrics.append((ln, bbox, lw, lh))
                block_h += lh
            if len(lines) > 1:
                block_h += line_gap * (len(lines) - 1)

            cur_y = ry0 + max(pad_y, (row_h - block_h) // 2)
            for ln, bbox, lw, lh in line_metrics:
                if ln:
                    if align == "center":
                        tx = cx0 + max(pad_x, (cell_w - lw) // 2) - bbox[0]
                    elif align == "right":
                        tx = cx1 - pad_x - lw - bbox[0]
                    else:
                        tx = cx0 + pad_x - bbox[0]
                    _draw_cell_text(draw, int(tx), int(cur_y - bbox[1]), ln, font, bg)
                cur_y += lh + line_gap

    # 3. Draw inner grid lines & outer frame
    if opts.border != "none":
        inner_style = "solid" if opts.border in ("rounded", "double", "horizontal") else opts.border
        show_inner_rows = opts.grid in ("all", "rows", "inner")
        show_inner_cols = opts.grid in ("all", "cols", "inner")
        show_outer = opts.grid in ("all", "outer", "cols") or opts.border == "rounded"
        if opts.grid == "inner":
            show_outer = False
        inner_w = 2 if (opts.grid == "inner" and inner_style == "solid") else 1

        # Horizontal inner row rules
        if show_inner_rows:
            for r_idx in range(1, len(row_ys) - 1):
                is_hdr_rule = table.has_header and r_idx == 1
                w = 2 if (is_hdr_rule and inner_style == "solid") else inner_w
                _draw_styled_hline(draw, x_left, x_right, row_ys[r_idx], inner_style, width=w)

        # Vertical inner column rules
        if show_inner_cols:
            for c_idx in range(1, len(col_xs) - 1):
                _draw_styled_vline(draw, col_xs[c_idx], y_top, y_bot, inner_style, width=inner_w)

        # Outer frame
        if opts.border == "rounded" and show_outer:
            draw.rounded_rectangle((x_left, y_top, x_right, y_bot), radius=10, outline=BLACK, width=2)
        elif opts.border == "double" and show_outer:
            draw.rectangle((x_left - 2, y_top - 2, x_right + 2, y_bot + 2), outline=BLACK, width=1)
            draw.rectangle((x_left + 1, y_top + 1, x_right - 1, y_bot - 1), outline=BLACK, width=1)
        elif opts.border == "horizontal" and opts.grid != "inner":
            _draw_styled_hline(draw, x_left, x_right, y_top, "solid", width=2)
            _draw_styled_hline(draw, x_left, x_right, y_bot, "solid", width=2)
        elif show_outer:
            outer_w = 2 if opts.border == "solid" else 1
            _draw_styled_hline(draw, x_left, x_right, y_top, opts.border, width=outer_w)
            _draw_styled_hline(draw, x_left, x_right, y_bot, opts.border, width=outer_w)
            _draw_styled_vline(draw, x_left, y_top, y_bot, opts.border, width=outer_w)
            _draw_styled_vline(draw, x_right, y_top, y_bot, opts.border, width=outer_w)
        elif opts.grid == "rows":
            # Subtle top & bottom rules matching border style
            _draw_styled_hline(draw, x_left, x_right, y_top, inner_style, width=1)
            _draw_styled_hline(draw, x_left, x_right, y_bot, inner_style, width=1)

    return canvas.convert("1", dither=Image.Dither.NONE)


def format_table_plain_text(table: ParsedTable, max_cols: int = 42) -> list[str]:
    """Produce a clean aligned plain-text representation for ESC/POS text fallback."""
    num_cols = len(table.col_aligns)
    if num_cols <= 0:
        return []
    sep = " | " if table.options.border != "none" else "  "
    avail = max(num_cols * 4, max_cols - len(sep) * (num_cols - 1))

    natural = [
        max((len(row[c].text) for row in table.rows), default=1)
        for c in range(num_cols)
    ]
    total_nat = sum(natural) or 1
    if total_nat <= avail:
        col_w = [max(1, n) for n in natural]
    else:
        col_w = [max(3, int(avail * (n / total_nat))) for n in natural]

    lines: list[str] = []
    for r_idx, row in enumerate(table.rows):
        cells_fmt = []
        for c_idx, cell in enumerate(row):
            w = col_w[c_idx]
            txt = cell.text[:w]
            align = cell.align or table.col_aligns[c_idx]
            if align == "right":
                cells_fmt.append(txt.rjust(w))
            elif align == "center":
                cells_fmt.append(txt.center(w))
            else:
                cells_fmt.append(txt.ljust(w))
        lines.append(sep.join(cells_fmt).rstrip())
        if table.has_header and r_idx == 0 and table.options.border != "none":
            rule_ch = "=" if table.options.border == "double" else "." if table.options.border == "dotted" else "-"
            lines.append((rule_ch * min(max_cols, len(lines[-1]))))
    return lines
