"""
compiler.py — Demographic-to-Asset Compiler
============================================
Converts population, home_ratio, small_biz_ratio, and town-character params
into a deterministic building footprint manifest.

Public API
----------
    compile_assets(population, home_ratio, small_biz_ratio, params, seed=0) -> dict

The returned manifest has shape::

    {
        "buildings": [
            {
                "id":      int,       # deterministic, starts at 1
                "zone":    str,       # 'residential_sf' | 'residential_apt' |
                                      # 'commercial_small' | 'commercial_large' |
                                      # 'industrial' | 'civic' | 'park' | 'rail_yard'
                "width":   float,     # metres
                "height":  float,     # metres (footprint depth, not elevation)
                "floors":  int,
                "subtype": str,       # descriptive tag
            },
            ...
        ],
        "counts": {                   # diagnostic summary
            "residential_sf":    int,
            "residential_apt":   int,
            "commercial_small":  int,
            "commercial_large":  int,
            "industrial":        int,
            "civic":             int,
            "park":              int,
            "rail_yard":         int,
        },
        "params_used": dict,          # echoes resolved parameters
    }
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np

# ---------------------------------------------------------------------------
# Era and industry multiplier tables
# ---------------------------------------------------------------------------

# ERA_MODS: (density_scale, floor_boost, sf_bias, apt_bias, industrial_bias, civic_bias)
#   density_scale  – scales raw lot counts derived from population
#   floor_boost    – added to base floor counts for multi-storey types
#   sf_bias        – relative weight of single-family vs. apartment within residential
#   apt_bias       – relative weight of apartments (complement of sf_bias)
#   industrial_bias – multiplier on industrial lot count
#   civic_bias     – multiplier on civic lot count
ERA_MODS: dict[str, dict[str, float]] = {
    "medieval": {
        "density_scale":    0.60,
        "floor_boost":      0.0,
        "sf_bias":          0.90,
        "apt_bias":         0.10,
        "industrial_bias":  0.50,
        "civic_bias":       1.40,   # lots of churches / market squares
        "footprint_scale":  0.65,   # buildings are smaller / more organic
        "park_bias":        0.60,
    },
    "colonial": {
        "density_scale":    0.75,
        "floor_boost":      0.0,
        "sf_bias":          0.80,
        "apt_bias":         0.20,
        "industrial_bias":  0.70,
        "civic_bias":       1.20,
        "footprint_scale":  0.80,
        "park_bias":        0.80,
    },
    "industrial": {
        "density_scale":    1.00,
        "floor_boost":      1.0,
        "sf_bias":          0.60,
        "apt_bias":         0.40,
        "industrial_bias":  2.00,
        "civic_bias":       0.90,
        "footprint_scale":  1.10,
        "park_bias":        0.70,
    },
    "modern": {
        "density_scale":    1.10,
        "floor_boost":      2.0,
        "sf_bias":          0.55,
        "apt_bias":         0.45,
        "industrial_bias":  1.10,
        "civic_bias":       1.00,
        "footprint_scale":  1.00,
        "park_bias":        1.10,
    },
    "contemporary": {
        "density_scale":    1.20,
        "floor_boost":      3.0,
        "sf_bias":          0.45,
        "apt_bias":         0.55,
        "industrial_bias":  0.80,
        "civic_bias":       1.00,
        "footprint_scale":  1.00,
        "park_bias":        1.30,
    },
}

INDUSTRY_MODS: dict[str, dict[str, float]] = {
    "agriculture": {
        "industrial_bias": 1.20,
        "commercial_bias": 0.70,
        "rail_yard_bias":  0.80,
        "density_scale":   0.80,
    },
    "manufacturing": {
        "industrial_bias": 1.80,
        "commercial_bias": 0.90,
        "rail_yard_bias":  1.60,
        "density_scale":   1.10,
    },
    "tech": {
        "industrial_bias": 0.60,
        "commercial_bias": 1.40,
        "rail_yard_bias":  0.50,
        "density_scale":   1.20,
    },
    "mixed": {
        "industrial_bias": 1.00,
        "commercial_bias": 1.00,
        "rail_yard_bias":  1.00,
        "density_scale":   1.00,
    },
    "tourism": {
        "industrial_bias": 0.40,
        "commercial_bias": 1.60,
        "rail_yard_bias":  0.60,
        "density_scale":   0.90,
    },
}

# ---------------------------------------------------------------------------
# Footprint size tables (min_w, max_w, min_h, max_h) in metres
# ---------------------------------------------------------------------------

SIZE_RANGES: dict[str, tuple[float, float, float, float]] = {
    # zone/subtype             min_w  max_w  min_h  max_h
    "bungalow":               (  8.0,  14.0,   7.0,  12.0),
    "cottage":                (  6.0,  11.0,   6.0,  10.0),
    "row_house":              (  5.0,   8.0,  10.0,  15.0),
    "townhouse":              (  5.0,   7.0,  12.0,  18.0),
    "apartment_low":          ( 18.0,  30.0,  12.0,  22.0),
    "apartment_mid":          ( 20.0,  40.0,  14.0,  28.0),
    "apartment_high":         ( 24.0,  55.0,  18.0,  40.0),
    "shop":                   (  6.0,  16.0,   6.0,  14.0),
    "market_stall":           (  3.0,   8.0,   3.0,   6.0),
    "retail_strip":           ( 12.0,  30.0,   8.0,  16.0),
    "office":                 ( 20.0,  50.0,  16.0,  40.0),
    "superstore":             ( 40.0,  80.0,  30.0,  60.0),
    "warehouse":              ( 30.0,  70.0,  20.0,  50.0),
    "factory":                ( 40.0, 100.0,  30.0,  70.0),
    "farm_building":          ( 20.0,  60.0,  15.0,  40.0),
    "power_plant":            ( 60.0, 120.0,  50.0,  90.0),
    "rail_depot":             ( 50.0, 100.0,  30.0,  60.0),
    "park":                   ( 30.0, 120.0,  30.0, 120.0),
    "school":                 ( 30.0,  60.0,  20.0,  45.0),
    "church":                 ( 10.0,  25.0,  14.0,  35.0),
    "city_hall":              ( 25.0,  60.0,  20.0,  50.0),
    "fire_station":           ( 15.0,  30.0,  12.0,  22.0),
    "hospital":               ( 40.0,  80.0,  30.0,  60.0),
    "library":                ( 15.0,  35.0,  12.0,  25.0),
}

# ---------------------------------------------------------------------------
# Subtype selection per zone × era
# ---------------------------------------------------------------------------

SF_SUBTYPES_BY_ERA: dict[str, list[tuple[str, float]]] = {
    # (subtype, relative_weight)
    "medieval":     [("cottage", 0.60), ("bungalow", 0.30), ("row_house", 0.10)],
    "colonial":     [("bungalow", 0.50), ("cottage", 0.25), ("row_house", 0.25)],
    "industrial":   [("row_house", 0.55), ("bungalow", 0.30), ("townhouse", 0.15)],
    "modern":       [("bungalow", 0.50), ("townhouse", 0.30), ("row_house", 0.20)],
    "contemporary": [("townhouse", 0.45), ("bungalow", 0.35), ("row_house", 0.20)],
}

APT_SUBTYPES_BY_ERA: dict[str, list[tuple[str, float]]] = {
    "medieval":     [("apartment_low", 1.0)],
    "colonial":     [("apartment_low", 0.80), ("apartment_mid", 0.20)],
    "industrial":   [("apartment_low", 0.60), ("apartment_mid", 0.35), ("apartment_high", 0.05)],
    "modern":       [("apartment_mid", 0.50), ("apartment_low", 0.30), ("apartment_high", 0.20)],
    "contemporary": [("apartment_mid", 0.40), ("apartment_high", 0.40), ("apartment_low", 0.20)],
}

COMM_SMALL_SUBTYPES_BY_ERA: dict[str, list[tuple[str, float]]] = {
    "medieval":     [("market_stall", 0.50), ("shop", 0.50)],
    "colonial":     [("shop", 0.70), ("market_stall", 0.30)],
    "industrial":   [("shop", 0.60), ("retail_strip", 0.40)],
    "modern":       [("retail_strip", 0.50), ("shop", 0.50)],
    "contemporary": [("shop", 0.50), ("retail_strip", 0.50)],
}

COMM_LARGE_SUBTYPES_BY_ERA: dict[str, list[tuple[str, float]]] = {
    "medieval":     [("shop", 0.70), ("office", 0.30)],
    "colonial":     [("office", 0.50), ("superstore", 0.20), ("shop", 0.30)],
    "industrial":   [("office", 0.50), ("superstore", 0.30), ("retail_strip", 0.20)],
    "modern":       [("office", 0.55), ("superstore", 0.35), ("retail_strip", 0.10)],
    "contemporary": [("office", 0.60), ("superstore", 0.30), ("retail_strip", 0.10)],
}

INDUSTRIAL_SUBTYPES_BY_INDUSTRY: dict[str, list[tuple[str, float]]] = {
    "agriculture":   [("farm_building", 0.70), ("warehouse", 0.30)],
    "manufacturing": [("factory", 0.55), ("warehouse", 0.35), ("power_plant", 0.10)],
    "tech":          [("office", 0.60), ("warehouse", 0.30), ("factory", 0.10)],
    "mixed":         [("factory", 0.35), ("warehouse", 0.40), ("office", 0.25)],
    "tourism":       [("warehouse", 0.50), ("office", 0.30), ("farm_building", 0.20)],
}

# Civic subtype pool with weights — independent of era/industry
CIVIC_SUBTYPES: list[tuple[str, float]] = [
    ("school",       0.30),
    ("church",       0.25),
    ("city_hall",    0.10),
    ("fire_station", 0.15),
    ("hospital",     0.10),
    ("library",      0.10),
]

# ---------------------------------------------------------------------------
# Floor count tables: (base_floors_min, base_floors_max) per subtype
# ---------------------------------------------------------------------------

BASE_FLOORS: dict[str, tuple[int, int]] = {
    "bungalow":       (1, 1),
    "cottage":        (1, 2),
    "row_house":      (2, 3),
    "townhouse":      (2, 4),
    "apartment_low":  (3, 5),
    "apartment_mid":  (5, 10),
    "apartment_high": (10, 25),
    "shop":           (1, 2),
    "market_stall":   (1, 1),
    "retail_strip":   (1, 2),
    "office":         (3, 12),
    "superstore":     (1, 2),
    "warehouse":      (1, 2),
    "factory":        (1, 3),
    "farm_building":  (1, 2),
    "power_plant":    (1, 4),
    "rail_depot":     (1, 2),
    "park":           (1, 1),
    "school":         (2, 4),
    "church":         (1, 2),
    "city_hall":      (2, 5),
    "fire_station":   (1, 2),
    "hospital":       (3, 8),
    "library":        (1, 3),
}

# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _resolve_params(params: dict[str, Any]) -> dict[str, Any]:
    """Return a dict of fully resolved (and default-filled) town-character params."""
    defaults: dict[str, Any] = {
        "density":        0.5,
        "era":            "modern",
        "industry_type":  "mixed",
        "green_space":    0.15,
        "grid_regularity": 0.5,
    }
    resolved = {**defaults, **{k: v for k, v in params.items() if v is not None}}

    # Normalise era
    era = str(resolved.get("era", "modern")).lower()
    if era not in ERA_MODS:
        era = "modern"
    resolved["era"] = era

    # Normalise industry_type
    industry = str(resolved.get("industry_type", "mixed")).lower()
    if industry not in INDUSTRY_MODS:
        industry = "mixed"
    resolved["industry_type"] = industry

    # Clamp density
    resolved["density"] = float(np.clip(resolved["density"], 0.0, 1.0))

    return resolved


def _weighted_choice(rng: np.random.Generator, options: list[tuple[str, float]]) -> str:
    """Pick one item from (name, weight) pairs using the given Generator."""
    names, weights = zip(*options)
    weights_arr = np.array(weights, dtype=float)
    weights_arr /= weights_arr.sum()
    idx = rng.choice(len(names), p=weights_arr)
    return names[idx]


def _footprint(rng: np.random.Generator, subtype: str, footprint_scale: float) -> tuple[float, float]:
    """Return (width, height) in metres for a given subtype, scaled."""
    min_w, max_w, min_h, max_h = SIZE_RANGES.get(subtype, (10.0, 20.0, 10.0, 20.0))
    w = rng.uniform(min_w, max_w) * footprint_scale
    h = rng.uniform(min_h, max_h) * footprint_scale
    return round(w, 1), round(h, 1)


def _floors(rng: np.random.Generator, subtype: str, floor_boost: float) -> int:
    """Return floor count, applying era floor_boost to multi-storey types."""
    lo, hi = BASE_FLOORS.get(subtype, (1, 2))
    base = rng.integers(lo, hi + 1)
    # Only apply floor boost for apt/office/high-rise types
    boosted_types = {
        "apartment_low", "apartment_mid", "apartment_high",
        "office", "hospital", "city_hall",
    }
    if subtype in boosted_types:
        extra = int(rng.poisson(max(0.0, floor_boost)))
        return max(1, base + extra)
    return int(base)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def compile_assets(
    population: int,
    home_ratio: float,
    small_biz_ratio: float,
    params: dict[str, Any],
    seed: int = 0,
) -> dict[str, Any]:
    """
    Compile a deterministic building footprint manifest from demographic inputs.

    Parameters
    ----------
    population:      Approximate town population.
    home_ratio:      0.0–1.0; proportion of residential lots that are
                     single-family homes (vs. apartments).
    small_biz_ratio: 0.0–1.0; proportion of commercial lots that are
                     small businesses (vs. large commercial/office).
    params:          Town-character dict (density, era, industry_type, …).
    seed:            RNG seed for full reproducibility.

    Returns
    -------
    dict with keys 'buildings', 'counts', 'params_used'.
    """
    # -- Clamp ratios ---------------------------------------------------
    home_ratio      = float(np.clip(home_ratio,      0.0, 1.0))
    small_biz_ratio = float(np.clip(small_biz_ratio, 0.0, 1.0))

    # -- Resolve params -------------------------------------------------
    rp = _resolve_params(params)
    era          = rp["era"]
    industry     = rp["industry_type"]
    density      = rp["density"]
    green_space  = float(rp.get("green_space", 0.15))

    em = ERA_MODS[era]
    im = INDUSTRY_MODS[industry]

    # -- Combined density scale ----------------------------------------
    # density param (0–1) → scale 0.4 at 0.0, 1.0 at 0.5, 2.0 at 1.0 (log-ish)
    density_param_scale = 0.4 + 1.6 * (density ** 0.8)
    combined_density = em["density_scale"] * im["density_scale"] * density_param_scale

    # -- Raw lot counts from population --------------------------------
    # Empirical ratios loosely based on US/European census data:
    #   ~2.3 persons per household for residential
    #   ~1 commercial lot per 25 residents
    #   ~1 industrial lot per 80 residents
    #   ~1 civic lot per 150 residents
    #   parks separately driven by green_space
    persons_per_household = 2.3
    n_residential_raw = int(math.ceil(population / persons_per_household * combined_density * 0.80))
    n_commercial_raw  = int(math.ceil(population / 25.0  * combined_density * im["commercial_bias"] * em.get("footprint_scale", 1.0)))
    n_industrial_raw  = int(math.ceil(population / 80.0  * combined_density * im["industrial_bias"] * em["industrial_bias"]))
    n_civic_raw       = int(math.ceil(population / 150.0 * combined_density * em["civic_bias"]))
    n_park_raw        = max(1, int(math.ceil(n_civic_raw * green_space * 15.0 * em["park_bias"])))

    # Rail yards: only for manufacturing/agriculture; scale with rail_yard_bias
    n_rail_raw = 0
    if im["rail_yard_bias"] > 0.9:
        n_rail_raw = max(1, int(math.ceil(n_industrial_raw * (im["rail_yard_bias"] - 0.9) * 0.3)))

    # Reasonable floor/ceiling guards to prevent absurdly large manifests
    n_residential = int(np.clip(n_residential_raw, 1, 60_000))
    n_commercial  = int(np.clip(n_commercial_raw,  1, 15_000))
    n_industrial  = int(np.clip(n_industrial_raw,  1,  5_000))
    n_civic       = int(np.clip(n_civic_raw,        1,  2_000))
    n_park        = int(np.clip(n_park_raw,          1,  1_000))
    n_rail        = int(np.clip(n_rail_raw,          0,    500))

    # Split residential
    n_sf  = int(round(n_residential * home_ratio))
    n_apt = n_residential - n_sf

    # Split commercial
    n_comm_small = int(round(n_commercial * small_biz_ratio))
    n_comm_large = n_commercial - n_comm_small

    # -- RNG setup -------------------------------------------------------
    # We use a seeded Generator; each building gets its own reproducible
    # subsequence by advancing the rng sequentially so that inserting a new
    # category doesn't shift IDs in existing categories.
    rng = np.random.default_rng(seed)

    # -- Build manifest --------------------------------------------------
    buildings: list[dict[str, Any]] = []
    building_id = 1

    fp_scale = em["footprint_scale"]
    fl_boost  = em["floor_boost"]

    sf_opts   = SF_SUBTYPES_BY_ERA[era]
    apt_opts  = APT_SUBTYPES_BY_ERA[era]
    cs_opts   = COMM_SMALL_SUBTYPES_BY_ERA[era]
    cl_opts   = COMM_LARGE_SUBTYPES_BY_ERA[era]
    ind_opts  = INDUSTRIAL_SUBTYPES_BY_INDUSTRY[industry]

    def _make(zone: str, subtype: str) -> dict[str, Any]:
        nonlocal building_id
        w, h = _footprint(rng, subtype, fp_scale)
        f    = _floors(rng, subtype, fl_boost)
        entry = {
            "id":      building_id,
            "zone":    zone,
            "width":   w,
            "height":  h,
            "floors":  f,
            "subtype": subtype,
        }
        building_id += 1
        return entry

    # Residential — single-family
    for _ in range(n_sf):
        st = _weighted_choice(rng, sf_opts)
        buildings.append(_make("residential_sf", st))

    # Residential — apartments
    for _ in range(n_apt):
        st = _weighted_choice(rng, apt_opts)
        buildings.append(_make("residential_apt", st))

    # Commercial — small
    for _ in range(n_comm_small):
        st = _weighted_choice(rng, cs_opts)
        buildings.append(_make("commercial_small", st))

    # Commercial — large
    for _ in range(n_comm_large):
        st = _weighted_choice(rng, cl_opts)
        buildings.append(_make("commercial_large", st))

    # Industrial
    for _ in range(n_industrial):
        st = _weighted_choice(rng, ind_opts)
        buildings.append(_make("industrial", st))

    # Civic
    for _ in range(n_civic):
        # Always ensure at least one city_hall first
        if building_id == n_sf + n_apt + n_comm_small + n_comm_large + n_industrial + 1:
            # first civic → city_hall
            buildings.append(_make("civic", "city_hall"))
        else:
            st = _weighted_choice(rng, CIVIC_SUBTYPES)
            buildings.append(_make("civic", st))

    # Parks
    for _ in range(n_park):
        buildings.append(_make("park", "park"))

    # Rail yards
    for _ in range(n_rail):
        buildings.append(_make("rail_yard", "rail_depot"))

    # -- Counts summary --------------------------------------------------
    counts: dict[str, int] = {
        "residential_sf":   n_sf,
        "residential_apt":  n_apt,
        "commercial_small": n_comm_small,
        "commercial_large": n_comm_large,
        "industrial":       n_industrial,
        "civic":            n_civic,
        "park":             n_park,
        "rail_yard":        n_rail,
    }

    return {
        "buildings":   buildings,
        "counts":      counts,
        "params_used": {
            "population":      population,
            "home_ratio":      home_ratio,
            "small_biz_ratio": small_biz_ratio,
            "density":         density,
            "era":             era,
            "industry_type":   industry,
            "green_space":     green_space,
            "seed":            seed,
        },
    }


# ---------------------------------------------------------------------------
# Quick smoke-test / CLI helper
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import json
    import argparse

    parser = argparse.ArgumentParser(description="Demographic-to-asset compiler smoke test")
    parser.add_argument("--population",     type=int,   default=10_000)
    parser.add_argument("--home-ratio",     type=float, default=0.6)
    parser.add_argument("--small-biz-ratio",type=float, default=0.5)
    parser.add_argument("--density",        type=float, default=0.5)
    parser.add_argument("--era",            type=str,   default="modern")
    parser.add_argument("--industry-type",  type=str,   default="mixed")
    parser.add_argument("--green-space",    type=float, default=0.15)
    parser.add_argument("--seed",           type=int,   default=42)
    parser.add_argument("--show-buildings", action="store_true",
                        help="Print first 10 buildings in the manifest")
    args = parser.parse_args()

    manifest = compile_assets(
        population=args.population,
        home_ratio=args.home_ratio,
        small_biz_ratio=args.small_biz_ratio,
        params={
            "density":        args.density,
            "era":            args.era,
            "industry_type":  args.industry_type,
            "green_space":    args.green_space,
        },
        seed=args.seed,
    )

    print("=== Asset Manifest Summary ===")
    print(json.dumps(manifest["counts"], indent=2))
    print(f"\nTotal buildings: {len(manifest['buildings'])}")
    print(f"Params used:     {json.dumps(manifest['params_used'])}")

    if args.show_buildings:
        print("\n--- First 10 buildings ---")
        for b in manifest["buildings"][:10]:
            print(json.dumps(b))
