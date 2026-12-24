"""Random 1-bit monochrome thermal receipt maze generator.

Supports multiple shapes (square, round/polar, free/organic, diamond, hex)
and difficulty levels (easy, medium, hard, expert), guaranteed 100% connected
and solvable with maximally distant Start (S) and Exit (E) openings.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
import random
import shlex
from typing import Optional

from PIL import Image, ImageDraw

from src.rendering.fonts import get_font, text_size

BLACK = 0
WHITE = 255

SHAPE_ALIASES: dict[str, str] = {
    "square": "square",
    "sq": "square",
    "rect": "square",
    "box": "square",
    "grid": "square",
    "classic": "square",
    "round": "round",
    "circle": "round",
    "circular": "round",
    "polar": "round",
    "ring": "round",
    "free": "free",
    "freeform": "free",
    "organic": "free",
    "random": "free",
    "blob": "free",
    "island": "free",
    "diamond": "diamond",
    "rhombus": "diamond",
    "hex": "hex",
    "hexagon": "hex",
    "hexagonal": "hex",
    "honeycomb": "hex",
}

DIFFICULTY_ALIASES: dict[str, str] = {
    "easy": "easy",
    "1": "easy",
    "simple": "easy",
    "low": "easy",
    "medium": "medium",
    "med": "medium",
    "normal": "medium",
    "2": "medium",
    "hard": "hard",
    "3": "hard",
    "high": "hard",
    "difficult": "hard",
    "expert": "expert",
    "extreme": "expert",
    "insane": "expert",
    "4": "expert",
}


@dataclass
class MazeOptions:
    shape: str = "square"          # square | round | free | diamond | hex
    difficulty: str = "medium"     # easy | medium | hard | expert
    seed: Optional[str] = None
    solution: bool = False
    show_header: bool = True
    title: str = ""


def parse_maze_options(attr_str: str) -> MazeOptions:
    """Parse ``{{maze shape=round difficulty=hard solution=false ...}}`` attributes."""
    opts = MazeOptions()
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
            low = tok.strip().lower()
            if low in SHAPE_ALIASES:
                attrs["shape"] = low
            elif low in DIFFICULTY_ALIASES:
                attrs["difficulty"] = low
            elif low == "solution":
                attrs["solution"] = "true"

    if "shape" in attrs:
        opts.shape = SHAPE_ALIASES.get(attrs["shape"].lower(), "square")
    if "difficulty" in attrs or "level" in attrs:
        d_raw = (attrs.get("difficulty") or attrs.get("level") or "medium").lower()
        opts.difficulty = DIFFICULTY_ALIASES.get(d_raw, "medium")
    if "seed" in attrs and attrs["seed"] != "":
        opts.seed = attrs["seed"]
    if "solution" in attrs:
        opts.solution = attrs["solution"].lower() in ("1", "true", "yes", "on")
    if "header" in attrs:
        opts.show_header = attrs["header"].lower() not in ("0", "false", "no", "off")
    if "title" in attrs:
        opts.title = attrs["title"]
    return opts


def _make_rng(seed: Optional[str]) -> random.Random:
    if seed is None or seed == "":
        return random.Random()
    return random.Random(str(seed))


# ---------------------------------------------------------------------------
# Generic Spanning-Tree Maze & Diameter Solver
# ---------------------------------------------------------------------------

def _carve_spanning_tree(
    nodes: list,
    neighbors_fn,
    rng: random.Random,
    difficulty: str,
) -> dict[object, set[object]]:
    """Build a 100% connected spanning tree via iterative randomized DFS with difficulty bias."""
    adj: dict[object, set[object]] = {n: set() for n in nodes}
    if not nodes:
        return adj

    # Difficulty controls corridor winding vs branching:
    # Higher difficulty -> slightly more branching dead-ends mixed with long corridors
    pop_random_prob = {"easy": 0.05, "medium": 0.14, "hard": 0.22, "expert": 0.28}.get(difficulty, 0.14)

    start = rng.choice(nodes)
    visited = {start}
    stack = [start]

    while stack:
        if len(stack) > 2 and rng.random() < pop_random_prob:
            idx = rng.randrange(max(0, len(stack) - 6), len(stack))
            cur = stack[idx]
        else:
            idx = len(stack) - 1
            cur = stack[idx]

        unvisited = [nb for nb in neighbors_fn(cur) if nb not in visited]
        if unvisited:
            nxt = rng.choice(unvisited)
            adj[cur].add(nxt)
            adj[nxt].add(cur)
            visited.add(nxt)
            stack.append(nxt)
        else:
            stack.pop(idx)

    return adj


def _bfs_distances(adj: dict, start) -> tuple[dict, dict]:
    dist = {start: 0}
    parent = {start: None}
    q = deque([start])
    while q:
        cur = q.popleft()
        for nb in adj.get(cur, ()):
            if nb not in dist:
                dist[nb] = dist[cur] + 1
                parent[nb] = cur
                q.append(nb)
    return dist, parent


def _reconstruct_path(parent: dict, target) -> list:
    path = []
    cur = target
    while cur is not None:
        path.append(cur)
        cur = parent.get(cur)
    path.reverse()
    return path


def _pick_diameter_endpoints(adj: dict, candidates: list) -> tuple[object, object, list]:
    """Find two boundary cells with maximum path distance through the maze tree."""
    if not candidates:
        all_nodes = list(adj.keys())
        return all_nodes[0], all_nodes[-1], [all_nodes[0]]
    cand_set = set(candidates)
    d1, _ = _bfs_distances(adj, candidates[0])
    a = max((n for n in d1 if n in cand_set), key=lambda n: d1[n])
    d2, p2 = _bfs_distances(adj, a)
    b = max((n for n in d2 if n in cand_set), key=lambda n: d2[n])
    return a, b, _reconstruct_path(p2, b)


def _draw_badge(draw: ImageDraw.ImageDraw, cx: float, cy: float, label: str, radius: int, inverted: bool) -> None:
    r = max(8, radius)
    x0, y0, x1, y1 = round(cx - r), round(cy - r), round(cx + r), round(cy + r)
    if inverted:
        draw.ellipse((x0 - 1, y0 - 1, x1 + 1, y1 + 1), fill=WHITE)
        draw.ellipse((x0, y0, x1, y1), fill=BLACK)
        fg = WHITE
    else:
        draw.ellipse((x0, y0, x1, y1), fill=WHITE, outline=BLACK, width=2)
        fg = BLACK
    font = get_font(max(10, int(r * 1.25)), bold=True)
    bbox = draw.textbbox((0, 0), label, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    draw.text((round(cx - tw / 2 - bbox[0]), round(cy - th / 2 - bbox[1])), label, fill=fg, font=font)


def _draw_dotted_polyline(draw: ImageDraw.ImageDraw, pts: list[tuple[float, float]], radius: int = 2) -> None:
    if len(pts) < 2:
        return
    step = max(5, radius * 3)
    carry = 0.0
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        dx, dy = x1 - x0, y1 - y0
        seg_len = math.hypot(dx, dy)
        if seg_len <= 1e-6:
            continue
        pos = carry
        while pos <= seg_len:
            t = pos / seg_len
            px = x0 + dx * t
            py = y0 + dy * t
            draw.ellipse((px - radius, py - radius, px + radius, py + radius), fill=BLACK)
            pos += step
        carry = pos - seg_len


# ---------------------------------------------------------------------------
# Grid-Based Mazes: Square, Diamond, and Freeform Organic
# ---------------------------------------------------------------------------

def _largest_component(cells: set[tuple[int, int]]) -> set[tuple[int, int]]:
    visited: set[tuple[int, int]] = set()
    best: set[tuple[int, int]] = set()
    for cell in cells:
        if cell in visited:
            continue
        comp: set[tuple[int, int]] = set()
        q = deque([cell])
        visited.add(cell)
        while q:
            r, c = q.popleft()
            comp.add((r, c))
            for dr, dc in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                nb = (r + dr, c + dc)
                if nb in cells and nb not in visited:
                    visited.add(nb)
                    q.append(nb)
        if len(comp) > len(best):
            best = comp
    return best


def _build_grid_mask(shape: str, difficulty: str, rng: random.Random) -> set[tuple[int, int]]:
    if shape == "square":
        n = {"easy": 9, "medium": 15, "hard": 21, "expert": 27}[difficulty]
        return {(r, c) for r in range(n) for c in range(n)}

    if shape == "diamond":
        n = {"easy": 11, "medium": 17, "hard": 23, "expert": 29}[difficulty]
        mid = n // 2
        return {(r, c) for r in range(n) for c in range(n) if abs(r - mid) + abs(c - mid) <= mid}

    # "free" — unique organic freeform silhouette via randomized Fourier radial contour
    n = {"easy": 11, "medium": 17, "hard": 23, "expert": 29}[difficulty]
    center = (n - 1) / 2.0
    base_r = n * 0.37

    for _attempt in range(8):
        harmonics = [
            (2, rng.uniform(0.10, 0.24), rng.uniform(0.0, math.tau)),
            (3, rng.uniform(0.08, 0.22), rng.uniform(0.0, math.tau)),
            (4, rng.uniform(0.05, 0.16), rng.uniform(0.0, math.tau)),
            (5, rng.uniform(0.03, 0.11), rng.uniform(0.0, math.tau)),
        ]
        raw_cells: set[tuple[int, int]] = set()
        for r in range(n):
            for c in range(n):
                dx = c - center
                dy = r - center
                dist = math.hypot(dx, dy)
                ang = math.atan2(dy, dx)
                mod = 1.0 + sum(amp * math.cos(freq * ang + phase) for freq, amp, phase in harmonics)
                if dist <= base_r * mod:
                    raw_cells.add((r, c))

        comp = _largest_component(raw_cells)
        # Prune isolated 1-neighbor protruding spikes once for a cleaner organic silhouette
        pruned = {
            (r, c)
            for (r, c) in comp
            if sum(((r + dr, c + dc) in comp) for dr, dc in ((-1, 0), (1, 0), (0, -1), (0, 1))) >= 2
        }
        comp = _largest_component(pruned) if pruned else comp
        if len(comp) >= max(24, int(n * n * 0.28)):
            return comp

    # Safe organic fallback (rounded cross/island)
    return {
        (r, c)
        for r in range(n)
        for c in range(n)
        if math.hypot(r - center, c - center) <= n * 0.42
    }


def _render_grid_maze(
    canvas_w: int,
    shape: str,
    difficulty: str,
    rng: random.Random,
    show_solution: bool,
) -> tuple[Image.Image, int]:
    cells = _build_grid_mask(shape, difficulty, rng)
    min_r = min(r for r, _ in cells)
    max_r = max(r for r, _ in cells)
    min_c = min(c for _, c in cells)
    max_c = max(c for _, c in cells)
    rows = max_r - min_r + 1
    cols = max_c - min_c + 1
    norm_cells = {(r - min_r, c - min_c) for r, c in cells}

    def neighbors_fn(cell: tuple[int, int]) -> list[tuple[int, int]]:
        r, c = cell
        return [
            (r + dr, c + dc)
            for dr, dc in ((-1, 0), (1, 0), (0, -1), (0, 1))
            if (r + dr, c + dc) in norm_cells
        ]

    adj = _carve_spanning_tree(sorted(norm_cells), neighbors_fn, rng, difficulty)

    # Boundary cells (at least one side faces outside the shape)
    boundary = [
        cell
        for cell in sorted(norm_cells)
        if any((cell[0] + dr, cell[1] + dc) not in norm_cells for dr, dc in ((-1, 0), (1, 0), (0, -1), (0, 1)))
    ]

    if shape == "square":
        start_cell = (0, 0)
        end_cell = (rows - 1, cols - 1)
        _, parent = _bfs_distances(adj, start_cell)
        sol_path = _reconstruct_path(parent, end_cell)
    else:
        start_cell, end_cell, sol_path = _pick_diameter_endpoints(adj, boundary)

    # Pick an exterior opening direction for Start and Exit
    def _pick_open_dir(cell: tuple[int, int], prefer_dirs: tuple[tuple[int, int], ...]) -> tuple[int, int]:
        r, c = cell
        for dr, dc in prefer_dirs:
            if (r + dr, c + dc) not in norm_cells:
                return (dr, dc)
        return (-1, 0)

    start_dir = _pick_open_dir(start_cell, ((-1, 0), (0, -1), (1, 0), (0, 1)))
    end_dir = _pick_open_dir(end_cell, ((1, 0), (0, 1), (-1, 0), (0, -1)))

    badge_pad = 24
    avail_w = max(120, canvas_w - badge_pad * 2)
    cell_px = max(12, avail_w // cols)
    wall_w = 3 if cell_px >= 24 else 2

    grid_w = cols * cell_px
    grid_h = rows * cell_px
    ox = (canvas_w - grid_w) // 2
    oy = badge_pad
    img_h = grid_h + badge_pad * 2

    img = Image.new("L", (canvas_w, img_h), WHITE)
    draw = ImageDraw.Draw(img)

    # Draw walls of every cell (skipping carved passages & Start/Exit outer openings)
    for r, c in norm_cells:
        x0 = ox + c * cell_px
        y0 = oy + r * cell_px
        x1 = x0 + cell_px
        y1 = y0 + cell_px

        sides = [
            ((-1, 0), (x0, y0, x1, y0)),
            ((1, 0), (x0, y1, x1, y1)),
            ((0, -1), (x0, y0, x0, y1)),
            ((0, 1), (x1, y0, x1, y1)),
        ]
        for (dr, dc), line_coords in sides:
            nb = (r + dr, c + dc)
            if nb in adj[(r, c)]:
                continue
            if (r, c) == start_cell and (dr, dc) == start_dir:
                continue
            if (r, c) == end_cell and (dr, dc) == end_dir:
                continue
            # Draw wall once for internal shared edges, always for outer perimeter
            if nb in norm_cells and (r, c) > nb:
                continue
            draw.line(line_coords, fill=BLACK, width=wall_w)

    # Optional dotted solution path
    if show_solution and len(sol_path) >= 2:
        pts = [
            (ox + (c + 0.5) * cell_px, oy + (r + 0.5) * cell_px)
            for r, c in sol_path
        ]
        _draw_dotted_polyline(draw, pts, radius=max(1, min(3, cell_px // 8)))

    # Draw crisp S & E badges just outside the open walls
    badge_r = max(9, min(13, int(cell_px * 0.42)))
    sx = ox + (start_cell[1] + 0.5) * cell_px + start_dir[1] * (cell_px * 0.5 + badge_r + 2)
    sy = oy + (start_cell[0] + 0.5) * cell_px + start_dir[0] * (cell_px * 0.5 + badge_r + 2)
    ex = ox + (end_cell[1] + 0.5) * cell_px + end_dir[1] * (cell_px * 0.5 + badge_r + 2)
    ey = oy + (end_cell[0] + 0.5) * cell_px + end_dir[0] * (cell_px * 0.5 + badge_r + 2)

    # Clamp badges neatly within canvas bounds
    sx = max(badge_r + 2, min(canvas_w - badge_r - 2, sx))
    sy = max(badge_r + 2, min(img_h - badge_r - 2, sy))
    ex = max(badge_r + 2, min(canvas_w - badge_r - 2, ex))
    ey = max(badge_r + 2, min(img_h - badge_r - 2, ey))

    _draw_badge(draw, sx, sy, "S", badge_r, inverted=True)
    _draw_badge(draw, ex, ey, "E", badge_r, inverted=False)

    return img, len(sol_path)


# ---------------------------------------------------------------------------
# True Polar Circular Maze
# ---------------------------------------------------------------------------

def _render_round_maze(
    canvas_w: int,
    difficulty: str,
    rng: random.Random,
    show_solution: bool,
) -> tuple[Image.Image, int]:
    num_rings = {"easy": 5, "medium": 7, "hard": 10, "expert": 13}[difficulty]

    # Ring 0 is the central goal room; rings 1..num_rings subdivide sectors as radius grows
    ring_sectors: list[int] = [1]
    for r in range(1, num_rings + 1):
        if r == 1:
            ring_sectors.append(6)
        else:
            prev = ring_sectors[-1]
            # Keep arc length roughly proportional to ring thickness
            circumference_ratio = (math.tau * r) / prev
            ring_sectors.append(prev * 2 if circumference_ratio >= 1.85 else prev)

    nodes: list[tuple[int, int]] = [(0, 0)]
    for r in range(1, num_rings + 1):
        for s in range(ring_sectors[r]):
            nodes.append((r, s))

    def neighbors_fn(node: tuple[int, int]) -> list[tuple[int, int]]:
        r, s = node
        nbs: list[tuple[int, int]] = []
        if r == 0:
            return [(1, k) for k in range(ring_sectors[1])]
        cnt = ring_sectors[r]
        # Clockwise & counter-clockwise on same ring
        nbs.append((r, (s - 1) % cnt))
        nbs.append((r, (s + 1) % cnt))
        # Inward neighbor
        if r == 1:
            nbs.append((0, 0))
        else:
            in_cnt = ring_sectors[r - 1]
            ratio = cnt // in_cnt
            nbs.append((r - 1, s // ratio))
        # Outward neighbor(s)
        if r < num_rings:
            out_cnt = ring_sectors[r + 1]
            ratio = out_cnt // cnt
            for k in range(ratio):
                nbs.append((r + 1, s * ratio + k))
        return nbs

    adj = _carve_spanning_tree(nodes, neighbors_fn, rng, difficulty)

    # Pick the outer-ring sector farthest from the center goal room (0, 0)
    dist, parent = _bfs_distances(adj, (0, 0))
    outer_nodes = [(num_rings, s) for s in range(ring_sectors[num_rings])]
    entry_node = max(outer_nodes, key=lambda n: dist.get(n, 0))
    sol_path = _reconstruct_path(parent, entry_node)

    badge_pad = 26
    outer_radius = max(80, (canvas_w - badge_pad * 2) // 2)
    ring_step = outer_radius / float(num_rings + 1.15)
    inner_r0 = ring_step * 1.15
    wall_w = 3 if ring_step >= 20 else 2

    img_h = outer_radius * 2 + badge_pad * 2
    cx = canvas_w / 2.0
    cy = img_h / 2.0

    img = Image.new("L", (canvas_w, img_h), WHITE)
    draw = ImageDraw.Draw(img)

    def ring_radius(ring_idx: int) -> float:
        return inner_r0 + ring_idx * ring_step

    def draw_arc_seg(radius: float, deg0: float, deg1: float, width: int) -> None:
        bbox = (cx - radius, cy - radius, cx + radius, cy + radius)
        draw.arc(bbox, start=deg0, end=deg1, fill=BLACK, width=width)

    # Draw walls for rings 1..num_rings
    for r in range(1, num_rings + 1):
        cnt = ring_sectors[r]
        r_in = ring_radius(r - 1)
        r_out = ring_radius(r)
        deg_step = 360.0 / cnt

        for s in range(cnt):
            a0 = s * deg_step
            a1 = (s + 1) * deg_step

            # Inward arc wall (between r-1 and r)
            in_nb = (0, 0) if r == 1 else (r - 1, s // (cnt // ring_sectors[r - 1]))
            if in_nb not in adj[(r, s)]:
                draw_arc_seg(r_in, a0, a1, wall_w)

            # Clockwise radial wall (at angle a1, separating s and s+1)
            cw_nb = (r, (s + 1) % cnt)
            if cw_nb not in adj[(r, s)]:
                rad = math.radians(a1)
                x0 = cx + r_in * math.cos(rad)
                y0 = cy + r_in * math.sin(rad)
                x1 = cx + r_out * math.cos(rad)
                y1 = cy + r_out * math.sin(rad)
                draw.line((x0, y0, x1, y1), fill=BLACK, width=wall_w)

            # Outer boundary arc wall (only on outermost ring, open at entry_node)
            if r == num_rings and (r, s) != entry_node:
                draw_arc_seg(r_out, a0, a1, wall_w)

    # Optional dotted solution path from center to entry
    if show_solution and len(sol_path) >= 2:
        pts: list[tuple[float, float]] = []
        for r, s in sol_path:
            if r == 0:
                pts.append((cx, cy))
            else:
                cnt = ring_sectors[r]
                rad = math.radians((s + 0.5) * (360.0 / cnt))
                mid_r = (ring_radius(r - 1) + ring_radius(r)) / 2.0
                pts.append((cx + mid_r * math.cos(rad), cy + mid_r * math.sin(rad)))
        _draw_dotted_polyline(draw, pts, radius=max(1, min(3, int(ring_step // 7))))

    # Draw Start badge outside entry opening & Exit badge in center room
    entry_cnt = ring_sectors[num_rings]
    entry_ang = math.radians((entry_node[1] + 0.5) * (360.0 / entry_cnt))
    badge_r = max(9, min(13, int(ring_step * 0.45)))
    sx = cx + (ring_radius(num_rings) + badge_r + 4) * math.cos(entry_ang)
    sy = cy + (ring_radius(num_rings) + badge_r + 4) * math.sin(entry_ang)
    sx = max(badge_r + 2, min(canvas_w - badge_r - 2, sx))
    sy = max(badge_r + 2, min(img_h - badge_r - 2, sy))

    _draw_badge(draw, sx, sy, "S", badge_r, inverted=True)
    _draw_badge(draw, cx, cy, "E", max(8, min(12, int(inner_r0 * 0.65))), inverted=False)

    return img, len(sol_path)


# ---------------------------------------------------------------------------
# True Hexagonal Honeycomb Maze (axial coordinates)
# ---------------------------------------------------------------------------

_HEX_DIRS: list[tuple[int, int]] = [
    (1, 0),   # edge 0 (right)
    (0, 1),   # edge 1 (bottom-right)
    (-1, 1),  # edge 2 (bottom-left)
    (-1, 0),  # edge 3 (left)
    (0, -1),  # edge 4 (top-left)
    (1, -1),  # edge 5 (top-right)
]


def _render_hex_maze(
    canvas_w: int,
    difficulty: str,
    rng: random.Random,
    show_solution: bool,
) -> tuple[Image.Image, int]:
    hex_radius = {"easy": 3, "medium": 5, "hard": 7, "expert": 9}[difficulty]

    cells: set[tuple[int, int]] = set()
    for q in range(-hex_radius, hex_radius + 1):
        r1 = max(-hex_radius, -q - hex_radius)
        r2 = min(hex_radius, -q + hex_radius)
        for r in range(r1, r2 + 1):
            cells.add((q, r))

    def neighbors_fn(cell: tuple[int, int]) -> list[tuple[int, int]]:
        q, r = cell
        return [(q + dq, r + dr) for dq, dr in _HEX_DIRS if (q + dq, r + dr) in cells]

    adj = _carve_spanning_tree(sorted(cells), neighbors_fn, rng, difficulty)
    boundary = [c for c in sorted(cells) if max(abs(c[0]), abs(c[1]), abs(c[0] + c[1])) == hex_radius]
    start_cell, end_cell, sol_path = _pick_diameter_endpoints(adj, boundary)

    # Pointy-top hex geometry: width = sqrt(3) * size, total horizontal spans (2*R + 1) * sqrt(3) * size
    badge_pad = 24
    avail_w = max(120, canvas_w - badge_pad * 2)
    hex_size = avail_w / ((2 * hex_radius + 1) * math.sqrt(3))
    wall_w = 3 if hex_size >= 18 else 2

    def hex_center(q: int, r: int) -> tuple[float, float]:
        x = hex_size * math.sqrt(3) * (q + r / 2.0)
        y = hex_size * 1.5 * r
        return x, y

    all_centers = [hex_center(q, r) for q, r in cells]
    min_y = min(y for _, y in all_centers) - hex_size
    max_y = max(y for _, y in all_centers) + hex_size
    cx_off = canvas_w / 2.0
    cy_off = badge_pad - min_y
    img_h = int(round((max_y - min_y) + badge_pad * 2))

    # For pointy-top hex, vertex i is at angle 60*i - 30 deg;
    # edge between vertex i and (i+1)%6 faces _HEX_DIRS[i]
    def hex_vertices(cx: float, cy: float) -> list[tuple[float, float]]:
        return [
            (
                cx + hex_size * math.cos(math.radians(60 * i - 30)),
                cy + hex_size * math.sin(math.radians(60 * i - 30)),
            )
            for i in range(6)
        ]

    def pick_outer_dir_idx(cell: tuple[int, int]) -> int:
        q, r = cell
        for d_idx, (dq, dr) in enumerate(_HEX_DIRS):
            if (q + dq, r + dr) not in cells:
                return d_idx
        return 0

    start_edge = pick_outer_dir_idx(start_cell)
    end_edge = pick_outer_dir_idx(end_cell)

    img = Image.new("L", (canvas_w, img_h), WHITE)
    draw = ImageDraw.Draw(img)

    for q, r in cells:
        hx, hy = hex_center(q, r)
        verts = hex_vertices(hx + cx_off, hy + cy_off)
        for d_idx, (dq, dr) in enumerate(_HEX_DIRS):
            nb = (q + dq, r + dr)
            if nb in adj[(q, r)]:
                continue
            if (q, r) == start_cell and d_idx == start_edge:
                continue
            if (q, r) == end_cell and d_idx == end_edge:
                continue
            if nb in cells and (q, r) > nb:
                continue
            p0 = verts[d_idx]
            p1 = verts[(d_idx + 1) % 6]
            draw.line((p0[0], p0[1], p1[0], p1[1]), fill=BLACK, width=wall_w)

    if show_solution and len(sol_path) >= 2:
        pts = [(hex_center(q, r)[0] + cx_off, hex_center(q, r)[1] + cy_off) for q, r in sol_path]
        _draw_dotted_polyline(draw, pts, radius=max(1, min(3, int(hex_size // 6))))

    # Badges outside Start & Exit openings
    badge_r = max(8, min(12, int(hex_size * 0.55)))

    def badge_pos(cell: tuple[int, int], edge_idx: int) -> tuple[float, float]:
        hx, hy = hex_center(cell[0], cell[1])
        verts = hex_vertices(hx + cx_off, hy + cy_off)
        mx = (verts[edge_idx][0] + verts[(edge_idx + 1) % 6][0]) / 2.0
        my = (verts[edge_idx][1] + verts[(edge_idx + 1) % 6][1]) / 2.0
        dx = mx - (hx + cx_off)
        dy = my - (hy + cy_off)
        d = math.hypot(dx, dy) or 1.0
        bx = mx + (dx / d) * (badge_r + 3)
        by = my + (dy / d) * (badge_r + 3)
        return (
            max(badge_r + 2, min(canvas_w - badge_r - 2, bx)),
            max(badge_r + 2, min(img_h - badge_r - 2, by)),
        )

    sx, sy = badge_pos(start_cell, start_edge)
    ex, ey = badge_pos(end_cell, end_edge)
    _draw_badge(draw, sx, sy, "S", badge_r, inverted=True)
    _draw_badge(draw, ex, ey, "E", badge_r, inverted=False)

    return img, len(sol_path)


# ---------------------------------------------------------------------------
# Public Entrypoint
# ---------------------------------------------------------------------------

def render_maze_image(
    options: MazeOptions,
    width_px: int,
    font_scale: float = 1.0,
) -> tuple[Image.Image, str]:
    """Generate a random maze 1-bit image and a plain-text summary line."""
    rng = _make_rng(options.seed)
    shape = options.shape
    diff = options.difficulty

    if shape == "round":
        maze_body, path_len = _render_round_maze(width_px, diff, rng, options.solution)
    elif shape == "hex":
        maze_body, path_len = _render_hex_maze(width_px, diff, rng, options.solution)
    else:
        maze_body, path_len = _render_grid_maze(width_px, shape, diff, rng, options.solution)

    header_txt = options.title.strip() if options.title.strip() else f"{shape.upper()} MAZE · {diff.upper()}"

    if not options.show_header:
        return maze_body.convert("1", dither=Image.Dither.NONE), f"[{header_txt} — path {path_len} steps]"

    hdr_font = get_font(max(13, int(15 * font_scale)), bold=True)
    measure_draw = ImageDraw.Draw(maze_body)
    tw, th = text_size(measure_draw, header_txt, hdr_font)
    hdr_h = th + 12

    full = Image.new("L", (width_px, hdr_h + maze_body.height), WHITE)
    fdraw = ImageDraw.Draw(full)
    bbox = fdraw.textbbox((0, 0), header_txt, font=hdr_font)
    fdraw.text(((width_px - tw) // 2 - bbox[0], 4 - bbox[1]), header_txt, fill=BLACK, font=hdr_font)
    full.paste(maze_body, (0, hdr_h))

    return full.convert("1", dither=Image.Dither.NONE), f"[{header_txt} — path {path_len} steps]"
