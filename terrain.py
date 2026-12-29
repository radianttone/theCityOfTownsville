"""
terrain.py — Parametric Runtime Geography for the Procedural Town Generator
============================================================================
Generates a 128×128 float32 heightfield driven by structured geographic
parameters.  Pure numpy / stdlib — no scipy, no external dependencies.

Public API
----------
    generate_terrain(params: dict, seed: int = 0) -> dict

Return dict keys
----------------
    heightfield          : np.ndarray  shape (128, 128) float32  — normalised [0, 1]
    river_splines        : list of list of (float, float)        — (x, y) centerlines
    water_mask           : np.ndarray  shape (128, 128) bool
    named_feature_positions : dict  str -> {'x': float, 'y': float}
    sea_level            : float
"""

from __future__ import annotations

import math
import random
from typing import Any

import numpy as np

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_GRID = 128          # heightfield resolution (cells)
_OCTAVES = 7         # Perlin-like octave count
_RIVER_MAX_STEPS = 512
_RIVER_MIN_DESCENT = 0.001  # stop tracing when slope below this

# Sea-level fractions per landform type (fraction of [0,1] height range)
_SEA_LEVEL_MAP: dict[str, float] = {
    "flat":        0.30,
    "hilly":       0.25,
    "mountainous": 0.20,
    "coastal":     0.38,
    "valley":      0.28,
}

# How much of the relief amplitude each landform type uses
_RELIEF_SCALE: dict[str, float] = {
    "flat":        0.25,
    "hilly":       0.60,
    "mountainous": 1.00,
    "coastal":     0.55,
    "valley":      0.70,
}

# ---------------------------------------------------------------------------
# Low-level noise primitives (pure numpy, no scipy)
# ---------------------------------------------------------------------------

def _hash2(ix: np.ndarray, iy: np.ndarray, seed: int) -> np.ndarray:
    """
    Deterministic integer hash for 2-D grid indices → float in [-1, 1].
    Uses a simple Wang-hash style mixing.
    """
    h = np.uint32(seed)
    # vectorised over integer arrays of arbitrary shape
    ix = np.asarray(ix, dtype=np.uint32)
    iy = np.asarray(iy, dtype=np.uint32)
    h = h ^ (ix * np.uint32(1664525) + np.uint32(1013904223))
    h = h ^ (iy * np.uint32(22695477) + np.uint32(1))
    h = h ^ (h >> np.uint32(16))
    h = h * np.uint32(0x45D9F3B)
    h = h ^ (h >> np.uint32(16))
    return h.astype(np.float32) / np.float32(2**31) - 1.0


def _gradient_noise_2d(xs: np.ndarray, ys: np.ndarray, seed: int) -> np.ndarray:
    """
    Value-gradient noise on a 2-D grid of float coordinates.
    Returns values in [-1, 1].
    """
    x0 = np.floor(xs).astype(np.int32)
    y0 = np.floor(ys).astype(np.int32)
    x1 = x0 + 1
    y1 = y0 + 1

    fx = xs - x0.astype(np.float32)
    fy = ys - y0.astype(np.float32)

    # Smooth step (Ken Perlin's quintic)
    u = fx * fx * fx * (fx * (fx * 6 - 15) + 10)
    v = fy * fy * fy * (fy * (fy * 6 - 15) + 10)

    # Gradient vectors at four corners (each corner gets a 2-D unit gradient)
    def _grad(ix, iy, dx, dy):
        h = _hash2(ix, iy, seed)
        # use hash to pick angle, return dot product with (dx, dy)
        h2 = _hash2(iy, ix ^ np.uint32(0xDEADBEEF), seed + 1)
        gx = np.cos(h * math.pi)
        gy = np.sin(h2 * math.pi)
        return gx * dx + gy * dy

    n00 = _grad(x0, y0, fx,       fy)
    n10 = _grad(x1, y0, fx - 1.0, fy)
    n01 = _grad(x0, y1, fx,       fy - 1.0)
    n11 = _grad(x1, y1, fx - 1.0, fy - 1.0)

    # Bilinear interpolation using smooth weights
    nx0 = n00 + u * (n10 - n00)
    nx1 = n01 + u * (n11 - n01)
    return (nx0 + v * (nx1 - nx0)).astype(np.float32)


def _fbm(xs: np.ndarray, ys: np.ndarray,
         octaves: int, lacunarity: float, gain: float, seed: int) -> np.ndarray:
    """
    Fractional Brownian Motion built from layered gradient noise.
    Returns values roughly in [-1, 1] (actual range depends on octaves/gain).
    """
    total = np.zeros_like(xs, dtype=np.float32)
    amplitude = 1.0
    frequency = 1.0
    max_amp = 0.0
    s = seed
    for _ in range(octaves):
        total += _gradient_noise_2d(xs * frequency, ys * frequency, s) * amplitude
        max_amp += amplitude
        amplitude *= gain
        frequency *= lacunarity
        s = (s * 1664525 + 1013904223) & 0xFFFF_FFFF
    return total / max_amp


# ---------------------------------------------------------------------------
# Heightfield construction helpers
# ---------------------------------------------------------------------------

def _make_coordinate_grids(grid: int = _GRID) -> tuple[np.ndarray, np.ndarray]:
    """Return (xs, ys) coordinate arrays normalised to [0, 1] cell centres."""
    lin = (np.arange(grid, dtype=np.float32) + 0.5) / grid
    xs, ys = np.meshgrid(lin, lin)   # (row=y, col=x)
    return xs, ys


def _directional_ridge(xs: np.ndarray, ys: np.ndarray,
                       orientation_deg: float,
                       ridge_sharpness: float,
                       seed: int) -> np.ndarray:
    """
    Create a directional ridge field using sinusoidal basis noise oriented
    perpendicular to `orientation_deg`.  Returns values in [0, 1].
    """
    rad = math.radians(orientation_deg)
    # perpendicular to ridge orientation → gradient direction
    nx = math.cos(rad)
    ny = math.sin(rad)

    # project each grid cell onto the perpendicular axis
    proj = xs * nx + ys * ny  # shape (H, W)

    # layered sinusoidal ridges with FBM warping
    warp_seed = (seed * 6364136223846793005 + 1442695040888963407) & 0xFFFF_FFFF
    warp = _fbm(xs * 3, ys * 3, octaves=4, lacunarity=2.1, gain=0.45, seed=warp_seed)
    warped_proj = proj + warp * 0.15

    # Ridge profile: 1 - |sin(π * proj * freq)|^exponent
    freq = 2.0 + ridge_sharpness * 2.0
    ridge = 1.0 - np.abs(np.sin(np.pi * warped_proj * freq).astype(np.float32)) ** (1.0 / (ridge_sharpness + 0.5))
    ridge = np.clip(ridge, 0.0, 1.0)
    return ridge


def _coastal_shelf(ys: np.ndarray,
                   orientation_deg: float,
                   intensity: float) -> np.ndarray:
    """
    Gradually slope the terrain down toward the coastal edge.
    The coast edge is determined by `orientation_deg` (the cardinal direction
    the coast faces — 0° = north edge drops to sea, 90° = east, etc.).
    Returns an additive field in [-1, 0] (depresses terrain near water).
    """
    rad = math.radians(orientation_deg)
    nx = math.cos(rad)
    ny = math.sin(rad)
    xs_m, ys_m = np.meshgrid(
        (np.arange(_GRID, dtype=np.float32) + 0.5) / _GRID,
        (np.arange(_GRID, dtype=np.float32) + 0.5) / _GRID,
    )
    # Signed distance from centre toward coast direction
    dist = xs_m * nx + ys_m * ny  # -0.7 .. +0.7
    dist_norm = (dist - dist.min()) / (dist.max() - dist.min() + 1e-9)

    # Shelf: near coast (dist_norm → 1) terrain is depressed
    shelf = -(dist_norm ** 2.0) * intensity
    return shelf.astype(np.float32)


def _valley_profile(xs: np.ndarray, ys: np.ndarray,
                    orientation_deg: float,
                    seed: int) -> np.ndarray:
    """
    Shape terrain as a valley: low in the centre along the valley axis.
    """
    rad = math.radians(orientation_deg)
    # across-valley axis is perpendicular
    perp_x = -math.sin(rad)
    perp_y = math.cos(rad)
    across = xs * perp_x + ys * perp_y
    across_norm = (across - across.min()) / (across.max() - across.min() + 1e-9)
    # parabola: low at 0.5, high at edges
    valley = 4.0 * (across_norm - 0.5) ** 2
    return valley.astype(np.float32)


# ---------------------------------------------------------------------------
# River tracing
# ---------------------------------------------------------------------------

def _trace_river(hf: np.ndarray, start_r: int, start_c: int,
                 width_cells: float = 1.5) -> list[tuple[float, float]]:
    """
    Gradient-descent river tracer.  Steps downhill from (start_r, start_c),
    returns list of (col, row) pixel coordinates (x=col, y=row).
    Stops when it reaches the map edge, an existing water cell, or a local flat.
    """
    grid = hf.shape[0]
    path: list[tuple[float, float]] = [(float(start_c), float(start_r))]

    r, c = float(start_r), float(start_c)
    for _ in range(_RIVER_MAX_STEPS):
        ri, ci = int(r), int(c)
        if ri <= 0 or ri >= grid - 1 or ci <= 0 or ci >= grid - 1:
            break

        # Sample 8 neighbours for steepest descent
        best_dr, best_dc, best_dh = 0, 0, 0.0
        for dr in (-1, 0, 1):
            for dc in (-1, 0, 1):
                if dr == 0 and dc == 0:
                    continue
                nr, nc = ri + dr, ci + dc
                dh = hf[nr, nc] - hf[ri, ci]
                if dh < best_dh:
                    best_dh = dh
                    best_dr, best_dc = dr, dc

        if best_dh > -_RIVER_MIN_DESCENT:
            break  # local flat / sink

        # Normalise step length to 1 diagonal cell
        length = math.sqrt(best_dr ** 2 + best_dc ** 2)
        r += best_dr / length
        c += best_dc / length
        path.append((round(c, 1), round(r, 1)))

    return path


def _carve_river(hf: np.ndarray, spline: list[tuple[float, float]],
                 depth: float, half_width: float) -> None:
    """
    Carve a gaussian-profile trench along the river spline into hf (in-place).
    """
    grid = hf.shape[0]
    if len(spline) < 2:
        return
    for (cx, cy) in spline:
        # Bounding box of influence
        r0 = max(0, int(cy - half_width * 3))
        r1 = min(grid, int(cy + half_width * 3) + 1)
        c0 = max(0, int(cx - half_width * 3))
        c1 = min(grid, int(cx + half_width * 3) + 1)
        for r in range(r0, r1):
            for c in range(c0, c1):
                dist2 = (r - cy) ** 2 + (c - cx) ** 2
                weight = math.exp(-dist2 / (2 * half_width ** 2))
                hf[r, c] -= depth * weight


# ---------------------------------------------------------------------------
# Water body helpers
# ---------------------------------------------------------------------------

def _place_lake(hf: np.ndarray, rng: random.Random,
                sea_level: float) -> None:
    """
    Depress a roughly elliptical region below sea_level to form an inland lake.
    """
    grid = hf.shape[0]
    # Place lake in lower half of terrain
    cr = rng.randint(grid // 3, 2 * grid // 3)
    cc = rng.randint(grid // 3, 2 * grid // 3)
    ra = rng.uniform(5, 12)
    rb = rng.uniform(5, 10)
    angle = rng.uniform(0, math.pi)
    cos_a, sin_a = math.cos(angle), math.sin(angle)

    for r in range(max(0, cr - 20), min(grid, cr + 20)):
        for c in range(max(0, cc - 20), min(grid, cc + 20)):
            dr = r - cr
            dc = c - cc
            # rotate
            rd = dr * cos_a + dc * sin_a
            cd = -dr * sin_a + dc * cos_a
            if (rd / ra) ** 2 + (cd / rb) ** 2 <= 1.0:
                # depress to below sea level
                target = sea_level * 0.80
                if hf[r, c] > target:
                    hf[r, c] = target


def _apply_bay(hf: np.ndarray, coast_orientation_deg: float,
               sea_level: float, rng: random.Random) -> None:
    """
    Carve a bay indentation into the coastal side.
    """
    grid = hf.shape[0]
    rad = math.radians(coast_orientation_deg)
    # centre of bay along coast edge
    t = rng.uniform(0.3, 0.7)
    edge_c = int(t * grid)
    edge_r = int(t * grid)

    # Bay width/depth
    bay_half_w = rng.uniform(8, 18)
    bay_depth_cells = rng.uniform(10, 25)

    nx = math.cos(rad)
    ny = math.sin(rad)

    for r in range(grid):
        for c in range(grid):
            dr = r - edge_r
            dc = c - edge_c
            # signed distance along coast inward direction
            along = dr * (-ny) + dc * nx    # along coast
            inward = dr * ny + dc * nx      # into land
            if abs(along) < bay_half_w and 0 < inward < bay_depth_cells:
                decay = (1 - abs(along) / bay_half_w) * (1 - inward / bay_depth_cells)
                target = sea_level * 0.85
                if hf[r, c] > target:
                    hf[r, c] = hf[r, c] - (hf[r, c] - target) * decay


# ---------------------------------------------------------------------------
# Gaussian blur (pure numpy, no scipy)
# ---------------------------------------------------------------------------

def _gaussian_kernel_1d(sigma: float, radius: int) -> np.ndarray:
    x = np.arange(-radius, radius + 1, dtype=np.float32)
    k = np.exp(-0.5 * (x / sigma) ** 2)
    return k / k.sum()


def _convolve_1d(arr: np.ndarray, kernel: np.ndarray, axis: int) -> np.ndarray:
    """Apply a 1-D kernel along `axis` with reflect padding."""
    pad = len(kernel) // 2
    if axis == 0:
        arr_pad = np.pad(arr, ((pad, pad), (0, 0)), mode="reflect")
        out = np.zeros_like(arr)
        for i, w in enumerate(kernel):
            out += arr_pad[i: i + arr.shape[0], :] * w
    else:
        arr_pad = np.pad(arr, ((0, 0), (pad, pad)), mode="reflect")
        out = np.zeros_like(arr)
        for i, w in enumerate(kernel):
            out += arr_pad[:, i: i + arr.shape[1]] * w
    return out


def _gaussian_blur(arr: np.ndarray, sigma: float) -> np.ndarray:
    radius = max(1, int(sigma * 3))
    k = _gaussian_kernel_1d(sigma, radius)
    out = _convolve_1d(arr, k, axis=0)
    out = _convolve_1d(out, k, axis=1)
    return out


# ---------------------------------------------------------------------------
# Named feature placement
# ---------------------------------------------------------------------------

def _place_named_features(hf: np.ndarray,
                           names: list[str],
                           water_mask: np.ndarray,
                           rng: random.Random,
                           prefer_peaks: bool = True) -> dict[str, dict[str, float]]:
    """
    Place named features at locally significant terrain positions.
    Returns dict name -> {'x': float, 'y': float}
    """
    grid = hf.shape[0]
    positions: dict[str, dict[str, float]] = {}
    if not names:
        return positions

    land_mask = ~water_mask

    # Build candidate pool: peaks for mountainous, random land otherwise
    candidates: list[tuple[float, int, int]] = []
    for r in range(2, grid - 2):
        for c in range(2, grid - 2):
            if not land_mask[r, c]:
                continue
            if prefer_peaks:
                local_max = hf[r - 2:r + 3, c - 2:c + 3].max()
                if hf[r, c] >= local_max:
                    candidates.append((float(hf[r, c]), r, c))
            else:
                candidates.append((float(hf[r, c]), r, c))

    if not candidates:
        # Fallback: scatter across land
        for name in names:
            positions[name] = {
                "x": round(rng.uniform(10, grid - 10), 1),
                "y": round(rng.uniform(10, grid - 10), 1),
            }
        return positions

    # Sort by elevation descending, pick spread-out locations
    if prefer_peaks:
        candidates.sort(reverse=True)
    else:
        rng.shuffle(candidates)

    min_separation = max(8.0, grid / max(len(names), 1) * 0.5)
    chosen: list[tuple[int, int]] = []

    for _, r, c in candidates:
        if len(chosen) >= len(names):
            break
        # Check separation from already chosen
        ok = True
        for pr, pc in chosen:
            if math.sqrt((r - pr) ** 2 + (c - pc) ** 2) < min_separation:
                ok = False
                break
        if ok:
            chosen.append((r, c))

    # Pad with random land positions if not enough peaks found
    while len(chosen) < len(names):
        r = rng.randint(5, grid - 5)
        c = rng.randint(5, grid - 5)
        if land_mask[r, c]:
            chosen.append((r, c))

    for name, (r, c) in zip(names, chosen):
        positions[name] = {"x": round(float(c), 1), "y": round(float(r), 1)}

    return positions


# ---------------------------------------------------------------------------
# Main public function
# ---------------------------------------------------------------------------

def generate_terrain(params: dict[str, Any], seed: int = 0) -> dict[str, Any]:
    """
    Generate a 128×128 procedural terrain heightfield.

    Parameters
    ----------
    params : dict
        landform_type        : str  — 'flat' | 'hilly' | 'mountainous' | 'coastal' | 'valley'
        relief_intensity     : float [0, 1]
        ridge_orientation_deg: float [0, 360]
        water_features       : list of str — any subset of {'river','lake','coast','bay'}
        named_features       : list of str — names to anchor to terrain features

    seed : int
        RNG seed for full reproducibility.

    Returns
    -------
    dict with keys:
        heightfield              : np.ndarray (128, 128) float32  normalised [0, 1]
        river_splines            : list[list[tuple[float,float]]]  (x, y) pixels
        water_mask               : np.ndarray (128, 128) bool
        named_feature_positions  : dict str -> {'x': float, 'y': float}
        sea_level                : float
    """
    # --- Unpack & default parameters ----------------------------------------
    landform_type: str = str(params.get("landform_type", "hilly")).lower()
    if landform_type not in _SEA_LEVEL_MAP:
        landform_type = "hilly"

    relief_intensity: float = float(params.get("relief_intensity", 0.5))
    relief_intensity = max(0.0, min(1.0, relief_intensity))

    ridge_orientation_deg: float = float(params.get("ridge_orientation_deg", 45.0))
    water_features: list[str] = [w.lower() for w in params.get("water_features", [])]
    named_features: list[str] = list(params.get("named_features", []))

    # --- Seed both numpy and stdlib random ----------------------------------
    np_rng = np.random.default_rng(seed)
    rng = random.Random(seed)

    # Derive sub-seeds for each noise layer
    s_base   = int(np_rng.integers(0, 0xFFFF_FFFF))
    s_detail = int(np_rng.integers(0, 0xFFFF_FFFF))
    s_warp   = int(np_rng.integers(0, 0xFFFF_FFFF))

    # --- Coordinate grids ---------------------------------------------------
    lin = (np.arange(_GRID, dtype=np.float32) + 0.5) / _GRID
    xs, ys = np.meshgrid(lin, lin)  # shape (H=row=y, W=col=x)

    # --- Base FBM terrain ---------------------------------------------------
    # Scale coordinates so ~3 cycles cross the map
    base_scale = 3.0
    hf: np.ndarray = _fbm(
        xs * base_scale,
        ys * base_scale,
        octaves=_OCTAVES,
        lacunarity=2.05,
        gain=0.50,
        seed=s_base,
    )
    # hf in ~ [-1, 1]; normalise to [0, 1]
    hf = (hf + 1.0) * 0.5

    # --- Detail layer -------------------------------------------------------
    detail_scale = 7.0
    detail = _fbm(
        xs * detail_scale,
        ys * detail_scale,
        octaves=4,
        lacunarity=2.0,
        gain=0.45,
        seed=s_detail,
    )
    detail = (detail + 1.0) * 0.5
    # Blend: low relief → mostly base; high relief → 20% detail bump
    detail_weight = 0.12 + relief_intensity * 0.18
    hf = hf * (1 - detail_weight) + detail * detail_weight

    # --- Ridge overlay (sharpens directional ridges) ----------------------
    if landform_type in ("mountainous", "hilly", "valley"):
        ridge_sharpness = 0.3 + relief_intensity * 0.7
        ridge = _directional_ridge(xs, ys, ridge_orientation_deg, ridge_sharpness, s_warp)
        ridge_weight = {
            "mountainous": 0.45 * relief_intensity,
            "hilly":       0.25 * relief_intensity,
            "valley":      0.20 * relief_intensity,
        }.get(landform_type, 0.0)
        hf = hf * (1 - ridge_weight) + ridge * ridge_weight

    # --- Landform-type shaping ---------------------------------------------
    if landform_type == "flat":
        # Compress vertical range toward mid-grey, then clamp
        hf = 0.5 + (hf - 0.5) * (0.2 + relief_intensity * 0.3)

    elif landform_type == "mountainous":
        # Power-curve to push high terrain higher
        hf = np.power(np.clip(hf, 0, 1), 0.6 + (1 - relief_intensity) * 0.4)

    elif landform_type == "coastal":
        coast_orientation = ridge_orientation_deg
        shelf = _coastal_shelf(ys, coast_orientation, 0.5 + relief_intensity * 0.5)
        hf = hf + shelf
        hf = np.clip(hf, 0.0, 1.0)

    elif landform_type == "valley":
        valley = _valley_profile(xs, ys, ridge_orientation_deg, s_base)
        valley_weight = 0.3 + relief_intensity * 0.3
        hf = hf * (1 - valley_weight) + valley * valley_weight

    # --- Apply global relief intensity scale --------------------------------
    relief_scale = _RELIEF_SCALE[landform_type]
    # Map [0,1] → [base_low, base_low + relief_range]
    # We keep the mid-point fixed and scale around it
    base_low = 0.5 - relief_scale * 0.5 * relief_intensity
    hf = base_low + hf * relief_scale * relief_intensity + hf * (1.0 - relief_scale * relief_intensity)
    hf = np.clip(hf, 0.0, 1.0).astype(np.float32)

    # --- Sea level ---------------------------------------------------------
    sea_level_frac = _SEA_LEVEL_MAP[landform_type]
    sea_level = float(np.quantile(hf, sea_level_frac))

    # Adjust sea level if 'coast' or 'bay' present in water_features so
    # ~20-30 % of terrain is underwater near the edge.
    if "coast" in water_features or "bay" in water_features:
        # For coastal maps raise sea level slightly so the shelf is submerged
        sea_level = max(sea_level, float(np.quantile(hf, 0.22)))

    # --- Smooth the heightfield to remove extreme high-frequency noise ------
    hf = _gaussian_blur(hf, sigma=1.2).astype(np.float32)
    hf = np.clip(hf, 0.0, 1.0)

    # --- Water mask (initial: cells below sea level) -----------------------
    water_mask: np.ndarray = hf < sea_level

    # --- Place lake --------------------------------------------------------
    if "lake" in water_features:
        _place_lake(hf, rng, sea_level)
        water_mask = hf < sea_level   # recompute after carving

    # --- Bay ---------------------------------------------------------------
    if "bay" in water_features and landform_type == "coastal":
        _apply_bay(hf, ridge_orientation_deg, sea_level, rng)
        water_mask = hf < sea_level

    # --- River tracing & carving -------------------------------------------
    river_splines: list[list[tuple[float, float]]] = []
    if "river" in water_features:
        num_rivers = 1 if landform_type in ("flat", "coastal") else \
                     (2 if landform_type == "mountainous" else 1)

        for _ri in range(num_rivers):
            # Find a high starting cell that is on land
            # Try up to 50 random candidates and pick the highest land cell
            best_h, best_r, best_c = -1.0, _GRID // 4, _GRID // 4
            for _ in range(60):
                r = rng.randint(5, _GRID - 5)
                c = rng.randint(5, _GRID - 5)
                if not water_mask[r, c] and hf[r, c] > best_h:
                    best_h = float(hf[r, c])
                    best_r, best_c = r, c

            spline = _trace_river(hf, best_r, best_c, width_cells=1.5 + relief_intensity)
            if len(spline) >= 4:
                # Carve the channel
                depth = 0.08 + relief_intensity * 0.07
                half_w = 1.2 + relief_intensity * 0.8
                _carve_river(hf, spline, depth=depth, half_width=half_w)

                # Quantize spline to 1 dp
                spline = [(round(x, 1), round(y, 1)) for x, y in spline]
                river_splines.append(spline)

        # Recompute water mask after carving
        water_mask = hf < sea_level

    # --- Final normalisation ------------------------------------------------
    hf_min, hf_max = hf.min(), hf.max()
    if hf_max - hf_min > 1e-6:
        hf = (hf - hf_min) / (hf_max - hf_min)
    hf = hf.astype(np.float32)

    # Recompute sea level as fraction after renormalisation
    if hf_max - hf_min > 1e-6:
        sea_level = (sea_level - hf_min) / (hf_max - hf_min)
    sea_level = float(np.clip(sea_level, 0.0, 1.0))
    sea_level = round(sea_level, 3)

    # Recompute water mask on renormalised field
    water_mask = (hf < sea_level)

    # --- Named feature placement -------------------------------------------
    prefer_peaks = landform_type in ("mountainous", "hilly")
    named_feature_positions = _place_named_features(
        hf, named_features, water_mask, rng, prefer_peaks=prefer_peaks
    )

    return {
        "heightfield": hf,                              # (128,128) float32
        "river_splines": river_splines,                 # list[list[(x,y)]]
        "water_mask": water_mask,                       # (128,128) bool
        "named_feature_positions": named_feature_positions,  # dict str->{'x','y'}
        "sea_level": sea_level,                         # float
    }


# ---------------------------------------------------------------------------
# Convenience: quantize a full result dict's coordinates to 1 dp
# ---------------------------------------------------------------------------

def quantize_result(result: dict[str, Any]) -> dict[str, Any]:
    """
    Return a serialisable version of the terrain result with all float
    coordinates rounded to 1 decimal place (heightfield values rounded to 4 dp).
    The original numpy arrays in `result` are NOT mutated.
    """
    hf = result["heightfield"]
    return {
        "heightfield": np.round(hf, 4).astype(np.float32),
        "river_splines": [
            [(round(x, 1), round(y, 1)) for x, y in spline]
            for spline in result["river_splines"]
        ],
        "water_mask": result["water_mask"],
        "named_feature_positions": {
            name: {"x": round(pos["x"], 1), "y": round(pos["y"], 1)}
            for name, pos in result["named_feature_positions"].items()
        },
        "sea_level": round(result["sea_level"], 3),
    }


# ---------------------------------------------------------------------------
# Self-test / quick smoke test
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import sys
    import json

    _TEST_CASES = [
        {
            "name": "coastal_with_river_bay",
            "params": {
                "landform_type": "coastal",
                "relief_intensity": 0.65,
                "ridge_orientation_deg": 270.0,
                "water_features": ["coast", "river", "bay"],
                "named_features": ["Cape Morrow", "Salt Flats", "Pelican Bay"],
            },
            "seed": 42,
        },
        {
            "name": "mountainous_no_water",
            "params": {
                "landform_type": "mountainous",
                "relief_intensity": 0.9,
                "ridge_orientation_deg": 30.0,
                "water_features": [],
                "named_features": ["Mount Kern", "High Pass"],
            },
            "seed": 7,
        },
        {
            "name": "flat_lake",
            "params": {
                "landform_type": "flat",
                "relief_intensity": 0.2,
                "ridge_orientation_deg": 0.0,
                "water_features": ["lake"],
                "named_features": ["Mirror Lake"],
            },
            "seed": 1337,
        },
        {
            "name": "valley_river",
            "params": {
                "landform_type": "valley",
                "relief_intensity": 0.75,
                "ridge_orientation_deg": 90.0,
                "water_features": ["river"],
                "named_features": ["River Glen", "East Ridge"],
            },
            "seed": 999,
        },
        {
            "name": "hilly_defaults",
            "params": {},
            "seed": 0,
        },
    ]

    all_pass = True
    for tc in _TEST_CASES:
        try:
            result = generate_terrain(tc["params"], seed=tc["seed"])
            q = quantize_result(result)
            hf = result["heightfield"]

            assert hf.shape == (128, 128), f"Bad shape: {hf.shape}"
            assert hf.dtype == np.float32, f"Bad dtype: {hf.dtype}"
            assert 0.0 <= hf.min() and hf.max() <= 1.0, (
                f"Out of range: [{hf.min():.4f}, {hf.max():.4f}]"
            )

            sl = result["sea_level"]
            assert 0.0 <= sl <= 1.0, f"sea_level out of range: {sl}"

            wm = result["water_mask"]
            assert wm.shape == (128, 128), f"water_mask shape bad: {wm.shape}"
            assert wm.dtype == bool, f"water_mask dtype bad: {wm.dtype}"

            for name, pos in result["named_feature_positions"].items():
                assert "x" in pos and "y" in pos
                assert 0 <= pos["x"] <= 127
                assert 0 <= pos["y"] <= 127

            # Splines
            for sp in result["river_splines"]:
                assert isinstance(sp, list) and len(sp) >= 1
                for pt in sp:
                    assert len(pt) == 2

            water_pct = wm.mean() * 100
            print(
                f"  [PASS] {tc['name']:30s}  "
                f"hf=[{hf.min():.3f},{hf.max():.3f}]  "
                f"sea_level={sl:.3f}  "
                f"water={water_pct:.1f}%  "
                f"rivers={len(result['river_splines'])}  "
                f"features={list(result['named_feature_positions'].keys())}"
            )
        except Exception as exc:
            print(f"  [FAIL] {tc['name']}: {exc}", file=sys.stderr)
            all_pass = False

    if all_pass:
        print("\nAll terrain smoke tests passed.")
        sys.exit(0)
    else:
        print("\nSome tests FAILED.", file=sys.stderr)
        sys.exit(1)
