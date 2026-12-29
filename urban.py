"""
urban.py – Character-Driven Road Network & Spatial Zoning Engine
================================================================
Implements `generate_urban(terrain, manifest, params, seed)` returning a
complete road network, district layout, and placed building list in pixel
coordinates (0-1024 range).

Pure stdlib + numpy only (heapq, math, collections, itertools, random).
No third-party imports.
"""

from __future__ import annotations

import heapq
import math
import random
import itertools
import collections
from typing import Any

import numpy as np

# ---------------------------------------------------------------------------
# Public constants
# ---------------------------------------------------------------------------

MAP_SIZE = 1024          # pixel dimension of output map
GRID_SIZE = 128          # heightfield grid dimension
SCALE = MAP_SIZE / GRID_SIZE  # pixels per heightfield cell  (8.0)

# Zone type IDs (match compiler.py convention)
ZONE_RESIDENTIAL = "residential"
ZONE_COMMERCIAL  = "commercial"
ZONE_INDUSTRIAL  = "industrial"
ZONE_PARK        = "park"
ZONE_CIVIC       = "civic"
ZONE_MIXED       = "mixed"


# ---------------------------------------------------------------------------
# Helpers – coordinate quantisation
# ---------------------------------------------------------------------------

def _q(v: float) -> float:
    """Quantise a single float to 1 decimal place."""
    return round(float(v), 1)


def _qpt(pt: tuple[float, float]) -> tuple[float, float]:
    return (_q(pt[0]), _q(pt[1]))


def _qpts(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    return [_qpt(p) for p in pts]


# ---------------------------------------------------------------------------
# 1. Slope cost-map
# ---------------------------------------------------------------------------

def _build_cost_map(heightfield: np.ndarray, water_mask: np.ndarray) -> np.ndarray:
    """
    Return a (128,128) float32 cost-map for path routing.
    Cost = slope magnitude + large penalty inside water.
    """
    gy, gx = np.gradient(heightfield.astype(np.float32))
    slope = np.sqrt(gx ** 2 + gy ** 2)

    # Normalise slope to [0,1]
    s_max = slope.max()
    if s_max > 0:
        slope /= s_max

    cost = 0.2 + 0.8 * slope          # base traversal cost ∈ [0.2, 1.0]
    cost += water_mask.astype(np.float32) * 50.0   # strong water barrier
    return cost.astype(np.float32)


# ---------------------------------------------------------------------------
# 2. Dijkstra path-finder on 128×128 grid
# ---------------------------------------------------------------------------

def _dijkstra(cost: np.ndarray, start: tuple[int, int],
              end: tuple[int, int]) -> list[tuple[int, int]]:
    """
    Return shortest path (list of (row,col) grid cells) using Dijkstra.
    4-connected movement.  cost shape must be (GRID_SIZE, GRID_SIZE).
    """
    rows, cols = cost.shape
    dist: np.ndarray = np.full((rows, cols), np.inf, dtype=np.float64)
    prev: dict[tuple[int, int], tuple[int, int] | None] = {}

    sr, sc = start
    er, ec = end
    dist[sr, sc] = 0.0
    heap: list[tuple[float, int, int]] = [(0.0, sr, sc)]

    while heap:
        d, r, c = heapq.heappop(heap)
        if d > dist[r, c]:
            continue
        if (r, c) == (er, ec):
            break
        for dr, dc in ((-1, 0), (1, 0), (0, -1), (0, 1)):
            nr, nc = r + dr, c + dc
            if 0 <= nr < rows and 0 <= nc < cols:
                nd = d + float(cost[nr, nc])
                if nd < dist[nr, nc]:
                    dist[nr, nc] = nd
                    prev[(nr, nc)] = (r, c)
                    heapq.heappush(heap, (nd, nr, nc))

    # Reconstruct path
    path: list[tuple[int, int]] = []
    cur: tuple[int, int] | None = (er, ec)
    if dist[er, ec] == np.inf:
        # Fallback: straight line of cells
        return _straight_path(start, end, rows, cols)
    while cur is not None:
        path.append(cur)
        cur = prev.get(cur)
    path.reverse()
    return path


def _straight_path(start: tuple[int, int], end: tuple[int, int],
                   rows: int, cols: int) -> list[tuple[int, int]]:
    """Bresenham-like straight line path as fallback."""
    r0, c0 = start
    r1, c1 = end
    points = []
    dr = abs(r1 - r0)
    dc = abs(c1 - c0)
    sr = 1 if r1 > r0 else -1
    sc = 1 if c1 > c0 else -1
    err = dr - dc
    r, c = r0, c0
    while True:
        points.append((max(0, min(rows - 1, r)), max(0, min(cols - 1, c))))
        if r == r1 and c == c1:
            break
        e2 = 2 * err
        if e2 > -dc:
            err -= dc
            r += sr
        if e2 < dr:
            err += dr
            c += sc
    return points


def _path_to_pixels(path: list[tuple[int, int]]) -> list[tuple[float, float]]:
    """Convert grid (row,col) path → pixel (x,y) centre coords."""
    return [(_q((c + 0.5) * SCALE), _q((r + 0.5) * SCALE)) for r, c in path]


def _smooth_path(pts: list[tuple[float, float]], window: int = 5) -> list[tuple[float, float]]:
    """Simple moving-average smoother to soften jagged paths."""
    if len(pts) <= window:
        return pts
    out = []
    half = window // 2
    for i, p in enumerate(pts):
        lo = max(0, i - half)
        hi = min(len(pts), i + half + 1)
        xs = [q[0] for q in pts[lo:hi]]
        ys = [q[1] for q in pts[lo:hi]]
        out.append((_q(sum(xs) / len(xs)), _q(sum(ys) / len(ys))))
    return out


# ---------------------------------------------------------------------------
# 3. Arterial / rail routing
# ---------------------------------------------------------------------------

def _town_center(heightfield: np.ndarray, water_mask: np.ndarray) -> tuple[int, int]:
    """
    Heuristic: town centre is the lowest-cost non-water cell in the central
    quarter of the grid.
    """
    rows, cols = heightfield.shape
    q0r, q1r = rows // 4, 3 * rows // 4
    q0c, q1c = cols // 4, 3 * cols // 4
    sub = heightfield[q0r:q1r, q0c:q1c].copy().astype(float)
    sub += water_mask[q0r:q1r, q0c:q1c].astype(float) * 1e6
    idx = int(np.argmin(sub))
    lr, lc = divmod(idx, q1c - q0c)
    return lr + q0r, lc + q0c


def _edge_targets(n: int, rng: random.Random,
                  rows: int, cols: int) -> list[tuple[int, int]]:
    """
    Return n edge targets distributed around the border of the grid,
    avoiding corners.
    """
    targets = []
    # Distribute evenly across all four edges
    total = rows * 2 + cols * 2
    step = total // n
    for i in range(n):
        pos = (i * step + rng.randint(0, step - 1)) % total
        if pos < cols:
            # top edge
            targets.append((0, pos))
        elif pos < cols + rows:
            # right edge
            targets.append((pos - cols, cols - 1))
        elif pos < 2 * cols + rows:
            # bottom edge
            targets.append((rows - 1, 2 * cols + rows - 1 - pos))
        else:
            # left edge
            targets.append((2 * cols + 2 * rows - 1 - pos, 0))
    return targets


def _route_arterials(cost: np.ndarray, center: tuple[int, int],
                     n_arterials: int, rng: random.Random
                     ) -> list[list[tuple[float, float]]]:
    rows, cols = cost.shape
    targets = _edge_targets(n_arterials, rng, rows, cols)
    result = []
    for t in targets:
        path = _dijkstra(cost, center, t)
        pix = _path_to_pixels(path)
        pix = _smooth_path(pix, window=7)
        result.append(pix)
    return result


def _route_rail(cost: np.ndarray, water_mask: np.ndarray,
                rng: random.Random) -> list[tuple[float, float]]:
    """
    Rail follows the absolute lowest cumulative-cost corridor across the map,
    biased towards an edge-to-edge horizontal or vertical crossing.
    """
    rows, cols = cost.shape
    # Pick random opposite edges (horizontal or vertical transit)
    if rng.random() < 0.5:
        # horizontal: left → right
        r = rng.randint(rows // 4, 3 * rows // 4)
        start = (r, 0)
        end   = (r, cols - 1)
    else:
        # vertical: top → bottom
        c = rng.randint(cols // 4, 3 * cols // 4)
        start = (0, c)
        end   = (rows - 1, c)

    # Rail is discouraged in water but not as strongly
    rail_cost = cost.copy()
    rail_cost += water_mask.astype(np.float32) * 20.0
    path = _dijkstra(rail_cost, start, end)
    pix = _path_to_pixels(path)
    return _smooth_path(pix, window=9)


# ---------------------------------------------------------------------------
# 4. Street grid generation
# ---------------------------------------------------------------------------

def _primary_arterial_angle(arterials: list[list[tuple[float, float]]]) -> float:
    """Return dominant orientation of the first arterial in degrees."""
    if not arterials or len(arterials[0]) < 2:
        return 0.0
    p0 = arterials[0][0]
    p1 = arterials[0][-1]
    return math.degrees(math.atan2(p1[1] - p0[1], p1[0] - p0[0]))


def _generate_grid(center_px: tuple[float, float],
                   angle_deg: float,
                   grid_regularity: float,
                   era: str,
                   density: str,
                   rng: random.Random) -> list[dict]:
    """
    Generate a list of street-segment dicts covering the map.
    Streets are parallel/perpendicular to `angle_deg`, with random jitter
    proportional to (1 - grid_regularity).

    Returns list of road dicts: {type, points, width}.
    """
    # Spacing between parallel streets (pixels) depends on density
    base_spacing = {"low": 100.0, "medium": 70.0, "high": 48.0, "very_high": 32.0}.get(density, 70.0)

    # Era modifiers – older towns have wider variation, modern towns are tighter
    era_jitter_scale = {
        "ancient": 1.4, "medieval": 1.3, "colonial": 1.1,
        "industrial": 0.9, "modern": 0.7, "futuristic": 0.6
    }.get(era, 1.0)

    jitter_magnitude = (1.0 - grid_regularity) * base_spacing * 0.6 * era_jitter_scale

    angle_rad = math.radians(angle_deg)
    perp_rad  = angle_rad + math.pi / 2.0

    # Direction unit vectors
    ax, ay = math.cos(angle_rad), math.sin(angle_rad)
    px, py = math.cos(perp_rad),  math.sin(perp_rad)

    roads: list[dict] = []
    half = MAP_SIZE / 2
    extent = MAP_SIZE * 0.75  # street lines extend this far from centre

    def _clamp_pt(x: float, y: float) -> tuple[float, float]:
        return (max(0.0, min(MAP_SIZE, x)), max(0.0, min(MAP_SIZE, y)))

    def _add_road(p0: tuple[float, float], p1: tuple[float, float],
                  road_type: str, width: float) -> None:
        roads.append({
            "type": road_type,
            "points": _qpts([p0, p1]),
            "width": _q(width),
        })

    # Parallel street lines along arterial direction (spaced perpendicular)
    offsets: list[float] = []
    o = 0.0
    while o < half * 1.5:
        offsets.extend([o, -o] if o > 0 else [0.0])
        spacing = base_spacing + rng.gauss(0, jitter_magnitude * 0.3)
        spacing = max(20.0, spacing)
        o += spacing

    for off in offsets:
        # Jitter each street's offset slightly
        actual_off = off + rng.gauss(0, jitter_magnitude * 0.5)
        # Base point along the perpendicular direction
        bx = center_px[0] + px * actual_off
        by = center_px[1] + py * actual_off

        # Jitter the street angle slightly for irregular grids
        angle_noise = rng.gauss(0, (1.0 - grid_regularity) * 8.0)
        noise_rad   = math.radians(angle_noise)
        nx = ax * math.cos(noise_rad) - ay * math.sin(noise_rad)
        ny = ax * math.sin(noise_rad) + ay * math.cos(noise_rad)

        p0 = _clamp_pt(bx - nx * extent, by - ny * extent)
        p1 = _clamp_pt(bx + nx * extent, by + ny * extent)

        # Is this a "collector" (every 3 blocks) or local?
        is_collector = (abs(off) % (base_spacing * 3) < base_spacing * 0.5)
        road_type = "collector" if is_collector else "local"
        width = 8.0 if is_collector else 5.0
        _add_road(p0, p1, road_type, width)

    # Cross-streets perpendicular to arterial direction
    offsets2: list[float] = []
    o = 0.0
    while o < half * 1.5:
        offsets2.extend([o, -o] if o > 0 else [0.0])
        spacing = base_spacing + rng.gauss(0, jitter_magnitude * 0.3)
        spacing = max(20.0, spacing)
        o += spacing

    for off in offsets2:
        actual_off = off + rng.gauss(0, jitter_magnitude * 0.5)
        bx = center_px[0] + ax * actual_off
        by = center_px[1] + ay * actual_off

        angle_noise = rng.gauss(0, (1.0 - grid_regularity) * 8.0)
        noise_rad   = math.radians(angle_noise)
        nx = px * math.cos(noise_rad) - py * math.sin(noise_rad)
        ny = px * math.sin(noise_rad) + py * math.cos(noise_rad)

        p0 = _clamp_pt(bx - nx * extent, by - ny * extent)
        p1 = _clamp_pt(bx + nx * extent, by + ny * extent)

        is_collector = (abs(off) % (base_spacing * 3) < base_spacing * 0.5)
        road_type = "collector" if is_collector else "local"
        width = 8.0 if is_collector else 5.0
        _add_road(p0, p1, road_type, width)

    return roads


# ---------------------------------------------------------------------------
# 5. District / zone allocation
# ---------------------------------------------------------------------------

def _pixel_to_grid(px: float, py: float) -> tuple[int, int]:
    r = int(py / SCALE)
    c = int(px / SCALE)
    r = max(0, min(GRID_SIZE - 1, r))
    c = max(0, min(GRID_SIZE - 1, c))
    return r, c


def _grid_to_pixel_center(r: int, c: int) -> tuple[float, float]:
    return ((c + 0.5) * SCALE, (r + 0.5) * SCALE)


def _make_cell_rect(r: int, c: int, padding: float = 2.0) -> list[tuple[float, float]]:
    x0 = _q(c * SCALE + padding)
    y0 = _q(r * SCALE + padding)
    x1 = _q((c + 1) * SCALE - padding)
    y1 = _q((r + 1) * SCALE - padding)
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


class _ZoneMap:
    """Lightweight 128×128 zone assignment grid."""

    UNASSIGNED = 0
    WATER      = 1
    PARK       = 2
    INDUSTRIAL = 3
    COMMERCIAL = 4
    RESIDENTIAL = 5
    CIVIC       = 6
    MIXED       = 7

    CODE_TO_STR = {
        0: ZONE_RESIDENTIAL,  # fallback
        1: "water",
        2: ZONE_PARK,
        3: ZONE_INDUSTRIAL,
        4: ZONE_COMMERCIAL,
        5: ZONE_RESIDENTIAL,
        6: ZONE_CIVIC,
        7: ZONE_MIXED,
    }

    def __init__(self, water_mask: np.ndarray) -> None:
        self._grid = np.zeros((GRID_SIZE, GRID_SIZE), dtype=np.uint8)
        self._grid[water_mask > 0] = self.WATER

    def assign(self, r: int, c: int, zone: int) -> None:
        if self._grid[r, c] != self.WATER:
            self._grid[r, c] = zone

    def get(self, r: int, c: int) -> int:
        return int(self._grid[r, c])

    def zone_str(self, r: int, c: int) -> str:
        return self.CODE_TO_STR.get(self.get(r, c), ZONE_RESIDENTIAL)

    def cells_of(self, zone: int) -> list[tuple[int, int]]:
        rs, cs = np.where(self._grid == zone)
        return list(zip(rs.tolist(), cs.tolist()))


def _distance_to_path(r: int, c: int,
                      path_cells: list[tuple[int, int]]) -> float:
    """Euclidean distance from grid cell to nearest path cell."""
    if not path_cells:
        return float("inf")
    min_d = float("inf")
    for pr, pc in path_cells:
        d = math.hypot(r - pr, c - pc)
        if d < min_d:
            min_d = d
    return min_d


def _allocate_zones(zone_map: _ZoneMap,
                    center_rc: tuple[int, int],
                    rail_path: list[tuple[int, int]] | None,
                    arterial_paths: list[list[tuple[int, int]]],
                    green_space: float,
                    industry_type: str,
                    density: str,
                    rng: random.Random) -> None:
    """
    Fill the zone_map using distance-based heuristics.
    Order of placement:
      1. Industrial (near rail / edge)
      2. Commercial (along arterials, near centre)
      3. Parks (green_space fraction of non-water, non-industrial)
      4. Civic (small clusters near centre)
      5. Residential (remainder)
    """
    rows, cols = GRID_SIZE, GRID_SIZE
    cr, cc = center_rc

    # Flatten arterial path cells
    all_arterial_cells: list[tuple[int, int]] = []
    for ap in arterial_paths:
        all_arterial_cells.extend(ap)

    # Pre-compute distances for every unassigned cell
    # (vectorised approximation using centre-distance)
    yy, xx = np.mgrid[0:rows, 0:cols]
    dist_center = np.sqrt((yy - cr) ** 2 + (xx - cc) ** 2).astype(np.float32)
    max_d = dist_center.max() or 1.0

    # 1. Industrial belt near rail or map edge
    need_industrial = industry_type in ("manufacturing", "agriculture", "mixed", "light")
    if need_industrial and rail_path:
        rail_arr = np.zeros((rows, cols), dtype=np.float32)
        for pr, pc in rail_path:
            rail_arr[pr, pc] = 1.0
        # Gaussian blur approximation: iterate over rail cells and tag nearby cells
        for pr, pc in rail_path:
            for dr in range(-4, 5):
                for dc in range(-4, 5):
                    nr, nc = pr + dr, pc + dc
                    if 0 <= nr < rows and 0 <= nc < cols:
                        if zone_map.get(nr, nc) == _ZoneMap.UNASSIGNED:
                            prob = 0.7 * math.exp(-(dr * dr + dc * dc) / 8.0)
                            if rng.random() < prob:
                                zone_map.assign(nr, nc, _ZoneMap.INDUSTRIAL)
    elif need_industrial:
        # Place industrial on the edge quadrant farthest from centre
        edge_rows = list(range(0, rows // 6)) + list(range(5 * rows // 6, rows))
        for er in edge_rows:
            for c in range(cols):
                if zone_map.get(er, c) == _ZoneMap.UNASSIGNED and rng.random() < 0.6:
                    zone_map.assign(er, c, _ZoneMap.INDUSTRIAL)

    # 2. Commercial along arterials (within ~8 cells)
    if all_arterial_cells:
        for r in range(rows):
            for c in range(cols):
                if zone_map.get(r, c) != _ZoneMap.UNASSIGNED:
                    continue
                d_art = _distance_to_path(r, c, all_arterial_cells)
                # Also weight by proximity to centre
                d_cen = dist_center[r, c] / max_d
                if d_art < 6 and d_cen < 0.55 and rng.random() < 0.65:
                    zone_map.assign(r, c, _ZoneMap.COMMERCIAL)
                elif d_art < 3 and rng.random() < 0.4:
                    zone_map.assign(r, c, _ZoneMap.COMMERCIAL)

    # 2b. Civic cluster near centre
    civic_radius = 8
    for r in range(cr - civic_radius, cr + civic_radius):
        for c in range(cc - civic_radius, cc + civic_radius):
            if 0 <= r < rows and 0 <= c < cols:
                if zone_map.get(r, c) == _ZoneMap.UNASSIGNED and rng.random() < 0.25:
                    zone_map.assign(r, c, _ZoneMap.CIVIC)

    # 3. Parks – green_space fraction of remaining unassigned land
    unassigned = [(r, c) for r in range(rows) for c in range(cols)
                  if zone_map.get(r, c) == _ZoneMap.UNASSIGNED]
    n_parks = int(len(unassigned) * green_space)
    # Cluster parks near water edges and existing park neighbours
    rng.shuffle(unassigned)
    park_cells: set[tuple[int, int]] = set()
    for rc in unassigned:
        if len(park_cells) >= n_parks:
            break
        # Prefer cells adjacent to water or existing parks
        neighbours = [(rc[0] + dr, rc[1] + dc)
                      for dr, dc in ((-1, 0), (1, 0), (0, -1), (0, 1))]
        near_water_or_park = any(
            0 <= nr < rows and 0 <= nc < cols and
            zone_map.get(nr, nc) in (_ZoneMap.WATER, _ZoneMap.PARK)
            for nr, nc in neighbours
        )
        prob = 0.6 if near_water_or_park else 0.3
        if rng.random() < prob:
            zone_map.assign(rc[0], rc[1], _ZoneMap.PARK)
            park_cells.add(rc)

    # 4. Residential – fill remaining
    for r in range(rows):
        for c in range(cols):
            if zone_map.get(r, c) == _ZoneMap.UNASSIGNED:
                zone_map.assign(r, c, _ZoneMap.RESIDENTIAL)


def _extract_districts(zone_map: _ZoneMap,
                       district_names: list[str] | None,
                       rng: random.Random) -> list[dict]:
    """
    Group contiguous same-zone cells into districts using flood-fill,
    returning a list of district dicts with convex-hull-approximated polygons.
    """
    rows, cols = GRID_SIZE, GRID_SIZE
    visited = np.zeros((rows, cols), dtype=bool)
    districts: list[dict] = []

    generic_names = {
        ZONE_RESIDENTIAL: ["Elm Quarter", "Oak District", "Maple Heights",
                           "Birch Row", "Cedar Commons", "Pine Grove"],
        ZONE_COMMERCIAL:  ["Market District", "Commerce Row", "Trade Quarter",
                           "Merchant Square", "Exchange Lane"],
        ZONE_INDUSTRIAL:  ["Foundry District", "Mill Row", "Iron Quarter",
                           "Dockside Works", "Rail Yards"],
        ZONE_PARK:        ["Green Park", "Riverside Park", "Central Gardens",
                           "Memorial Park", "Lakeshore Reserve"],
        ZONE_CIVIC:       ["City Centre", "Town Hall District", "Civic Quarter"],
        ZONE_MIXED:       ["Mixed-Use Quarter", "Junction District", "Canal Row"],
        "water":          ["Waterway", "River", "Lake"],
    }
    # Rotate through names as we assign
    name_counters: dict[str, int] = collections.defaultdict(int)
    if district_names:
        # Pre-populate residential names from spec
        generic_names[ZONE_RESIDENTIAL] = (district_names +
                                           generic_names[ZONE_RESIDENTIAL])

    zone_int_to_str = {
        _ZoneMap.WATER:      "water",
        _ZoneMap.PARK:       ZONE_PARK,
        _ZoneMap.INDUSTRIAL: ZONE_INDUSTRIAL,
        _ZoneMap.COMMERCIAL: ZONE_COMMERCIAL,
        _ZoneMap.RESIDENTIAL:ZONE_RESIDENTIAL,
        _ZoneMap.CIVIC:      ZONE_CIVIC,
        _ZoneMap.MIXED:      ZONE_MIXED,
        _ZoneMap.UNASSIGNED: ZONE_RESIDENTIAL,
    }

    for sr in range(rows):
        for sc in range(cols):
            if visited[sr, sc]:
                continue
            zone_int = zone_map.get(sr, sc)
            zone_str = zone_int_to_str.get(zone_int, ZONE_RESIDENTIAL)
            if zone_str == "water":
                visited[sr, sc] = True
                continue

            # BFS flood fill
            queue = collections.deque([(sr, sc)])
            cells: list[tuple[int, int]] = []
            while queue:
                r, c = queue.popleft()
                if visited[r, c]:
                    continue
                if zone_map.get(r, c) != zone_int:
                    continue
                visited[r, c] = True
                cells.append((r, c))
                for dr, dc in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                    nr, nc = r + dr, c + dc
                    if 0 <= nr < rows and 0 <= nc < cols and not visited[nr, nc]:
                        queue.append((nr, nc))

            if len(cells) < 2:
                continue

            # Build a bounding polygon from pixel coords
            px_coords = [_grid_to_pixel_center(r, c) for r, c in cells]
            poly = _convex_hull(px_coords)

            # Name assignment
            pool = generic_names.get(zone_str, ["District"])
            idx = name_counters[zone_str] % len(pool)
            name_counters[zone_str] += 1

            districts.append({
                "name": pool[idx],
                "zone": zone_str,
                "polygon": _qpts(poly),
            })

    return districts


# ---------------------------------------------------------------------------
# Convex hull (gift wrapping) – pure stdlib
# ---------------------------------------------------------------------------

def _cross(O: tuple[float, float],
           A: tuple[float, float],
           B: tuple[float, float]) -> float:
    return (A[0] - O[0]) * (B[1] - O[1]) - (A[1] - O[1]) * (B[0] - O[0])


def _convex_hull(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Return convex hull of `pts` (gift-wrapping / Jarvis march shortcut)."""
    unique = list({(round(x, 1), round(y, 1)) for x, y in pts})
    if len(unique) < 3:
        return unique or [(0.0, 0.0)]
    unique.sort()
    lower: list[tuple[float, float]] = []
    for p in unique:
        while len(lower) >= 2 and _cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    upper: list[tuple[float, float]] = []
    for p in reversed(unique):
        while len(upper) >= 2 and _cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


# ---------------------------------------------------------------------------
# 6 & 7. Building placement (OBB splitting)
# ---------------------------------------------------------------------------

class _OBB:
    """
    Oriented Bounding Box.  All angles in degrees, coords in pixel space.
    """
    __slots__ = ("cx", "cy", "w", "h", "angle")

    def __init__(self, cx: float, cy: float, w: float, h: float,
                 angle: float = 0.0) -> None:
        self.cx    = cx
        self.cy    = cy
        self.w     = w
        self.h     = h
        self.angle = angle  # degrees

    def area(self) -> float:
        return self.w * self.h

    def corners(self) -> list[tuple[float, float]]:
        a = math.radians(self.angle)
        cos_a, sin_a = math.cos(a), math.sin(a)
        hw, hh = self.w / 2.0, self.h / 2.0
        offsets = [(-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh)]
        return [(self.cx + dx * cos_a - dy * sin_a,
                 self.cy + dx * sin_a + dy * cos_a)
                for dx, dy in offsets]

    def split(self, ratio: float = 0.5,
              gap: float = 4.0) -> tuple["_OBB", "_OBB"]:
        """Split the OBB along its long axis."""
        if self.w >= self.h:
            # Split along width
            w1 = self.w * ratio - gap / 2.0
            w2 = self.w * (1.0 - ratio) - gap / 2.0
            a  = math.radians(self.angle)
            dx = math.cos(a) * (w1 + gap / 2.0 - self.w / 2.0 + w1 / 2.0)
            dy = math.sin(a) * (w1 + gap / 2.0 - self.w / 2.0 + w1 / 2.0)
            # Simpler offset: half each piece
            off = (self.w / 2.0 - w1 / 2.0 - gap / 2.0)
            dx1 = -math.cos(a) * off
            dy1 = -math.sin(a) * off
            dx2 =  math.cos(a) * (self.w / 2.0 - w2 / 2.0 - gap / 2.0)
            dy2 =  math.sin(a) * (self.w / 2.0 - w2 / 2.0 - gap / 2.0)
            b1  = _OBB(self.cx + dx1, self.cy + dy1, max(1.0, w1), self.h, self.angle)
            b2  = _OBB(self.cx + dx2, self.cy + dy2, max(1.0, w2), self.h, self.angle)
        else:
            # Split along height
            h1 = self.h * ratio - gap / 2.0
            h2 = self.h * (1.0 - ratio) - gap / 2.0
            a  = math.radians(self.angle)
            off1 = (self.h / 2.0 - h1 / 2.0 - gap / 2.0)
            off2 = (self.h / 2.0 - h2 / 2.0 - gap / 2.0)
            dx1 =  math.sin(a) * off1
            dy1 = -math.cos(a) * off1
            dx2 = -math.sin(a) * off2
            dy2 =  math.cos(a) * off2
            b1  = _OBB(self.cx + dx1, self.cy + dy1, self.w, max(1.0, h1), self.angle)
            b2  = _OBB(self.cx + dx2, self.cy + dy2, self.w, max(1.0, h2), self.angle)
        return b1, b2

    def within_map(self, margin: float = 8.0) -> bool:
        for x, y in self.corners():
            if x < margin or x > MAP_SIZE - margin:
                return False
            if y < margin or y > MAP_SIZE - margin:
                return False
        return True


def _zone_for_building(bld: dict) -> str:
    """Map building zone_type string from manifest to zone key."""
    return bld.get("zone_type", ZONE_RESIDENTIAL)


def _building_size(bld: dict, density: str, rng: random.Random) -> tuple[float, float]:
    """
    Return (width, height) in pixels for a building from the manifest.
    Uses lot_width/lot_depth if present, otherwise derives from zone defaults.
    """
    density_scale = {"low": 1.6, "medium": 1.0, "high": 0.75, "very_high": 0.55}.get(density, 1.0)
    zone = bld.get("zone_type", ZONE_RESIDENTIAL)

    base_sizes = {
        ZONE_RESIDENTIAL: (14.0, 12.0),
        ZONE_COMMERCIAL:  (20.0, 18.0),
        ZONE_INDUSTRIAL:  (40.0, 30.0),
        ZONE_CIVIC:       (28.0, 22.0),
        ZONE_PARK:        (16.0, 16.0),
        ZONE_MIXED:       (18.0, 15.0),
    }
    bw, bh = base_sizes.get(zone, (14.0, 12.0))
    # Jitter ±20%
    bw = bld.get("lot_width",  bw * density_scale) * (0.9 + rng.random() * 0.2)
    bh = bld.get("lot_depth",  bh * density_scale) * (0.9 + rng.random() * 0.2)
    return max(4.0, bw), max(4.0, bh)


def _place_buildings(manifest: dict,
                     zone_map: _ZoneMap,
                     arterial_paths: list[list[tuple[int, int]]],
                     rail_path: list[tuple[int, int]] | None,
                     grid_angle: float,
                     density: str,
                     rng: random.Random,
                     params: dict) -> list[dict]:
    """
    Place all buildings from the manifest into the zone map using OBB
    splitting of zone blocks.  Returns list of placed building dicts.
    """
    placed: list[dict] = []

    # Group buildings by zone type from manifest
    zone_queues: dict[str, list[dict]] = collections.defaultdict(list)
    for bld in manifest.get("buildings", []):
        zone_queues[_zone_for_building(bld)].append(bld)

    # Shuffle within each zone queue
    for q in zone_queues.values():
        rng.shuffle(q)

    # Build a set of candidate OBB "plots" for each zone type.
    # Plots come from groups of contiguous zone cells.
    # We iterate zone cells and pack buildings into them.

    zone_int_map = {
        ZONE_RESIDENTIAL: _ZoneMap.RESIDENTIAL,
        ZONE_COMMERCIAL:  _ZoneMap.COMMERCIAL,
        ZONE_INDUSTRIAL:  _ZoneMap.INDUSTRIAL,
        ZONE_CIVIC:       _ZoneMap.CIVIC,
        ZONE_PARK:        _ZoneMap.PARK,
        ZONE_MIXED:       _ZoneMap.MIXED,
    }

    # Arterial cell set for frontage bias
    art_cell_set: set[tuple[int, int]] = set()
    for ap in arterial_paths:
        art_cell_set.update(ap)

    # Group zone cells into ~block-sized clusters
    # We use a simple scan-line grouping: collect cells by zone, then
    # partition them into rectangular blocks of approx block_size cells.
    block_size = {
        "low": 6, "medium": 4, "high": 3, "very_high": 2
    }.get(density, 4)

    def _cells_to_blocks(cells: list[tuple[int, int]],
                         bs: int) -> list[list[tuple[int, int]]]:
        """Partition a list of cells into groups of bs×bs cells."""
        if not cells:
            return []
        # Sort by (r//bs, c//bs) block key
        keyed = sorted(cells, key=lambda rc: (rc[0] // bs, rc[1] // bs))
        blocks: list[list[tuple[int, int]]] = []
        cur_key = None
        cur_block: list[tuple[int, int]] = []
        for rc in keyed:
            key = (rc[0] // bs, rc[1] // bs)
            if key != cur_key:
                if cur_block:
                    blocks.append(cur_block)
                cur_key = key
                cur_block = []
            cur_block.append(rc)
        if cur_block:
            blocks.append(cur_block)
        return blocks

    def _block_to_obb(block: list[tuple[int, int]],
                      angle: float) -> _OBB:
        """Create a rotated OBB that fits the block of cells."""
        xs = [(c + 0.5) * SCALE for _, c in block]
        ys = [(r + 0.5) * SCALE for r, _ in block]
        cx = sum(xs) / len(xs)
        cy = sum(ys) / len(ys)
        # Width/height from extent of block in pixel space
        bw = (max(c for _, c in block) - min(c for _, c in block) + 1) * SCALE
        bh = (max(r for r, _ in block) - min(r for r, _ in block) + 1) * SCALE
        return _OBB(cx, cy, bw, bh, angle)

    def _split_until_fits(obb: _OBB, bw: float, bh: float,
                          rng: random.Random,
                          max_depth: int = 8) -> list[_OBB]:
        """
        Recursively split an OBB until sub-boxes are close to (bw, bh).
        Returns leaf OBBs.
        """
        min_w = bw * 0.6
        min_h = bh * 0.6
        # If the obb already fits roughly one building, return it
        if obb.w <= bw * 1.8 and obb.h <= bh * 1.8:
            return [obb]
        if max_depth == 0:
            return [obb]
        ratio = 0.4 + rng.random() * 0.2  # 0.4..0.6
        b1, b2 = obb.split(ratio=ratio, gap=5.0)
        result = []
        for b in (b1, b2):
            if b.w >= min_w and b.h >= min_h:
                result.extend(_split_until_fits(b, bw, bh, rng, max_depth - 1))
        return result if result else [obb]

    # Process each zone
    for zone_str, int_code in zone_int_map.items():
        queue = zone_queues.get(zone_str, [])
        if not queue:
            continue

        cells = zone_map.cells_of(int_code)
        if not cells:
            continue

        blocks = _cells_to_blocks(cells, block_size)
        rng.shuffle(blocks)

        # Sort blocks with road frontage bias (blocks near arterials first)
        blocks.sort(key=lambda bl: -sum(
            1 for rc in bl if rc in art_cell_set
        ))

        building_idx = 0
        for block in blocks:
            if building_idx >= len(queue):
                break
            if len(block) < 1:
                continue

            bld = queue[building_idx]
            bw, bh = _building_size(bld, density, rng)
            block_obb = _block_to_obb(block, grid_angle)

            if not block_obb.within_map(margin=12.0):
                continue

            # Split the block OBB to get per-building slots
            slots = _split_until_fits(block_obb, bw, bh, rng)

            for slot in slots:
                if building_idx >= len(queue):
                    break
                bld = queue[building_idx]
                bw, bh = _building_size(bld, density, rng)

                if not slot.within_map(margin=8.0):
                    building_idx += 1
                    continue

                # Apply road frontage: rotate slightly to align with street
                angle_jitter = rng.gauss(0, 2.0)
                final_angle = grid_angle + angle_jitter

                placed.append({
                    "id":     bld["id"],
                    "x":      _q(slot.cx),
                    "y":      _q(slot.cy),
                    "width":  _q(min(bw, slot.w * 0.85)),
                    "height": _q(min(bh, slot.h * 0.85)),
                    "angle":  _q(final_angle % 360.0),
                    "zone":   zone_str,
                })
                building_idx += 1

    return placed


# ---------------------------------------------------------------------------
# 8. Industrial large-footprint first pass
# ---------------------------------------------------------------------------

def _place_industrial_large(manifest: dict,
                             zone_map: _ZoneMap,
                             rail_path: list[tuple[int, int]] | None,
                             density: str,
                             rng: random.Random) -> tuple[list[dict], set[int]]:
    """
    Place oversized industrial buildings near rail or map edge first,
    returning (placed_list, set_of_placed_ids).
    """
    placed: list[dict] = []
    placed_ids: set[int] = set()

    industrial_blds = [
        b for b in manifest.get("buildings", [])
        if _zone_for_building(b) == ZONE_INDUSTRIAL
    ]
    if not industrial_blds:
        return placed, placed_ids

    # Candidate anchor cells: near rail if available, else near edges
    if rail_path:
        anchors = rail_path[::4]  # sample rail path
    else:
        anchors = [(r, c)
                   for r in range(GRID_SIZE)
                   for c in range(GRID_SIZE)
                   if (r < 12 or r > GRID_SIZE - 12) and
                   zone_map.get(r, c) == _ZoneMap.INDUSTRIAL]
        rng.shuffle(anchors)
        anchors = anchors[:len(industrial_blds)]

    for i, bld in enumerate(industrial_blds):
        if i >= len(anchors):
            break
        ar, ac = anchors[i % len(anchors)]
        cx = _q((ac + 0.5) * SCALE + rng.uniform(-SCALE, SCALE))
        cy = _q((ar + 0.5) * SCALE + rng.uniform(-SCALE, SCALE))
        cx = max(20.0, min(MAP_SIZE - 20.0, cx))
        cy = max(20.0, min(MAP_SIZE - 20.0, cy))

        scale_f = {"low": 1.6, "medium": 1.1, "high": 0.85}.get(density, 1.0)
        placed.append({
            "id":     bld["id"],
            "x":      cx,
            "y":      cy,
            "width":  _q(40.0 * scale_f + rng.uniform(-5, 10)),
            "height": _q(28.0 * scale_f + rng.uniform(-4, 8)),
            "angle":  _q(rng.uniform(0, 180)),
            "zone":   ZONE_INDUSTRIAL,
        })
        placed_ids.add(bld["id"])

    return placed, placed_ids


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def generate_urban(terrain: dict,
                   manifest: dict,
                   params: dict,
                   seed: int = 0) -> dict:
    """
    Character-driven road network and spatial zoning engine.

    Parameters
    ----------
    terrain  : dict returned by terrain.py – must contain:
               'heightfield'  ndarray (128,128) float
               'water_mask'   ndarray (128,128) bool/uint8
               'river_splines' list of [(x,y),...] in pixel coords (optional)
    manifest : dict returned by compiler.py – must contain:
               'buildings' list of building dicts with 'id', 'zone_type',
               optionally 'lot_width', 'lot_depth'
    params   : generation parameters dict (may include):
               grid_regularity, era, density, green_space, industry_type,
               district_names (list[str] from AI interpreter)
    seed     : int random seed

    Returns
    -------
    dict with keys:
      'roads'           : list of road dicts {type, points, width}
      'districts'       : list of district dicts {name, zone, polygon}
      'placed_buildings': list of building placement dicts
                          {id, x, y, width, height, angle, zone}
    """
    rng = random.Random(seed)
    np.random.seed(seed)

    # ------------------------------------------------------------------
    # Unpack inputs
    # ------------------------------------------------------------------
    heightfield: np.ndarray = np.asarray(terrain["heightfield"], dtype=np.float32)
    water_mask:  np.ndarray = np.asarray(terrain["water_mask"],  dtype=np.uint8)
    river_splines: list = terrain.get("river_splines", [])

    # Params with sensible defaults
    grid_regularity: float = float(params.get("grid_regularity", 0.7))
    era:             str   = str(params.get("era", "modern")).lower()
    density:         str   = str(params.get("density", "medium")).lower()
    green_space:     float = float(params.get("green_space", 0.12))
    industry_type:   str   = str(params.get("industry_type", "light")).lower()
    district_names: list[str] = params.get("district_names", []) or []

    # Number of arterials: more for bigger/denser towns
    n_art_map = {"low": 2, "medium": 3, "high": 4, "very_high": 4}
    n_arterials = n_art_map.get(density, 3)

    # ------------------------------------------------------------------
    # Step 1: Slope cost-map
    # ------------------------------------------------------------------
    cost = _build_cost_map(heightfield, water_mask)

    # ------------------------------------------------------------------
    # Step 2: Town centre
    # ------------------------------------------------------------------
    center_rc = _town_center(heightfield, water_mask)
    center_px = _grid_to_pixel_center(*center_rc)

    # ------------------------------------------------------------------
    # Step 3: Route arterials
    # ------------------------------------------------------------------
    arterial_paths_rc: list[list[tuple[int, int]]] = []
    _art_px_paths = _route_arterials(cost, center_rc, n_arterials, rng)
    # Keep the raw grid-cell versions for zone allocation proximity checks
    # (re-derive from pixel paths)
    for pix_path in _art_px_paths:
        rc_path = [_pixel_to_grid(px, py) for px, py in pix_path]
        arterial_paths_rc.append(rc_path)

    # Build road list for arterials
    roads: list[dict] = []
    for pix_path in _art_px_paths:
        roads.append({
            "type":   "arterial",
            "points": _qpts(pix_path),
            "width":  _q(14.0),
        })

    # ------------------------------------------------------------------
    # Step 4: Rail line (optional)
    # ------------------------------------------------------------------
    rail_path_rc: list[tuple[int, int]] | None = None
    if industry_type in ("manufacturing", "agriculture", "mixed"):
        rail_pix = _route_rail(cost, water_mask, rng)
        rail_path_rc = [_pixel_to_grid(px, py) for px, py in rail_pix]
        roads.append({
            "type":   "rail",
            "points": _qpts(rail_pix),
            "width":  _q(6.0),
        })

    # ------------------------------------------------------------------
    # Step 5: Street grid
    # ------------------------------------------------------------------
    primary_angle = _primary_arterial_angle(_art_px_paths)
    grid_roads = _generate_grid(
        center_px, primary_angle,
        grid_regularity, era, density, rng
    )
    roads.extend(grid_roads)

    # Add river splines as decorative waterway roads
    for spline in river_splines:
        if len(spline) >= 2:
            roads.append({
                "type":   "waterway",
                "points": _qpts(spline),
                "width":  _q(10.0),
            })

    # ------------------------------------------------------------------
    # Step 6: Zone allocation
    # ------------------------------------------------------------------
    zone_map = _ZoneMap(water_mask)
    _allocate_zones(
        zone_map, center_rc,
        rail_path_rc, arterial_paths_rc,
        green_space, industry_type, density, rng
    )

    # ------------------------------------------------------------------
    # Step 7: Districts
    # ------------------------------------------------------------------
    districts = _extract_districts(zone_map, district_names or None, rng)

    # ------------------------------------------------------------------
    # Step 8a: Large industrial footprints first
    # ------------------------------------------------------------------
    industrial_placed, industrial_ids = _place_industrial_large(
        manifest, zone_map, rail_path_rc, density, rng
    )

    # Remove already-placed industrial buildings from manifest view
    filtered_manifest = {
        **manifest,
        "buildings": [b for b in manifest.get("buildings", [])
                      if b["id"] not in industrial_ids],
    }

    # ------------------------------------------------------------------
    # Step 8b: OBB subdivision and placement for all remaining buildings
    # ------------------------------------------------------------------
    regular_placed = _place_buildings(
        filtered_manifest, zone_map,
        arterial_paths_rc, rail_path_rc,
        primary_angle, density, rng, params
    )

    # Merge and deduplicate (industrial first)
    all_placed_ids: set[int] = {b["id"] for b in industrial_placed}
    final_placed: list[dict] = list(industrial_placed)
    for b in regular_placed:
        if b["id"] not in all_placed_ids:
            final_placed.append(b)
            all_placed_ids.add(b["id"])

    # Ensure quantisation on all placed building coords
    for b in final_placed:
        b["x"]      = _q(b["x"])
        b["y"]      = _q(b["y"])
        b["width"]  = _q(b["width"])
        b["height"] = _q(b["height"])
        b["angle"]  = _q(b["angle"])

    return {
        "roads":            roads,
        "districts":        districts,
        "placed_buildings": final_placed,
    }


# ---------------------------------------------------------------------------
# Self-test (python urban.py)
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import json

    print("Running urban.py self-test …")

    # Minimal synthetic terrain
    rng_t = np.random.default_rng(42)
    hf = rng_t.random((128, 128)).astype(np.float32)
    wm = (hf < 0.08).astype(np.uint8)

    terrain_in: dict[str, Any] = {
        "heightfield":   hf,
        "water_mask":    wm,
        "river_splines": [
            [(100.0, 400.0), (200.0, 450.0), (350.0, 480.0), (500.0, 500.0)]
        ],
    }

    # Minimal synthetic manifest
    buildings_in = []
    zone_cycle = [ZONE_RESIDENTIAL, ZONE_COMMERCIAL, ZONE_INDUSTRIAL,
                  ZONE_CIVIC, ZONE_MIXED]
    for i in range(1, 201):
        buildings_in.append({
            "id":        i,
            "zone_type": zone_cycle[i % len(zone_cycle)],
        })

    manifest_in: dict[str, Any] = {"buildings": buildings_in}

    params_in: dict[str, Any] = {
        "grid_regularity": 0.65,
        "era":             "industrial",
        "density":         "medium",
        "green_space":     0.15,
        "industry_type":   "manufacturing",
        "district_names":  ["Northgate", "Southside", "East Meadows"],
    }

    result = generate_urban(terrain_in, manifest_in, params_in, seed=42)

    print(f"  Roads:            {len(result['roads'])}")
    print(f"  Districts:        {len(result['districts'])}")
    print(f"  Placed buildings: {len(result['placed_buildings'])}")

    # Verify structure
    assert all("type" in r and "points" in r and "width" in r
               for r in result["roads"]), "Road dict missing keys"
    assert all("name" in d and "zone" in d and "polygon" in d
               for d in result["districts"]), "District dict missing keys"
    assert all("id" in b and "x" in b and "y" in b and "width" in b
               and "height" in b and "angle" in b and "zone" in b
               for b in result["placed_buildings"]), "Building dict missing keys"

    # Verify quantisation (all coords to 1 dp)
    for b in result["placed_buildings"]:
        for key in ("x", "y", "width", "height", "angle"):
            v = b[key]
            assert round(v, 1) == v, f"Building {b['id']} {key}={v} not quantised"

    # Verify coords in range
    for b in result["placed_buildings"]:
        assert 0.0 <= b["x"] <= MAP_SIZE, f"x={b['x']} out of range"
        assert 0.0 <= b["y"] <= MAP_SIZE, f"y={b['y']} out of range"

    # Spot-check a road type
    road_types = {r["type"] for r in result["roads"]}
    assert "arterial" in road_types, "No arterial roads found"
    assert "rail" in road_types,     "No rail road found (industry=manufacturing)"

    print("  All assertions passed ✓")

    # Pretty-print a sample
    sample = {
        "roads_sample":     result["roads"][:2],
        "districts_sample": result["districts"][:2],
        "buildings_sample": result["placed_buildings"][:3],
    }
    print(json.dumps(sample, indent=2))
    print("Self-test complete.")
