"""
enrich.py — Optional Structure Metadata Enricher
=================================================
Procedural town generator — Stage 2 enrichment pass.

Populates per-building metadata:
  • Street address  (nearest road segment + deterministic house number)
  • Business / residential name  (embedded word-list procedural generator)
  • Occupancy / jobs counts  (from footprint area, floors estimate, zone)
  • Tags  (subtype, era, flavour)

Optionally calls the Gemini API to generate more creative names for a
random sample of buildings when ``gemini_key`` is supplied (graceful
fallback to procedural on any failure).

Public API
----------
enrich_structures(placed_buildings, roads, manifest, params,
                  seed=0, gemini_key=None) -> list[dict]

apply_enrichment(placed_buildings, enrichment) -> list[dict]
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import random
import urllib.error
import urllib.request
from typing import Any

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

GEMINI_API_URL = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    "gemini-1.5-flash:generateContent"
)

# How many buildings to send to Gemini in a single batch (keep prompt small)
GEMINI_BATCH_SIZE = 20

# ---------------------------------------------------------------------------
# Embedded word lists  (no external files needed)
# ---------------------------------------------------------------------------

_ADJECTIVES = [
    "Oak", "Maple", "River", "Cedar", "Pine", "Stone", "Iron", "Silver",
    "Golden", "Willow", "Birch", "Elm", "Ash", "Coral", "Amber", "Ivy",
    "Sage", "Mist", "Harbor", "Sunrise", "Sunset", "Crescent", "Hollow",
    "Summit", "Ridge", "Valley", "Meadow", "Prairie", "Highland", "Lakeside",
    "Bayside", "Hillside", "Creekside", "Northgate", "Westgate", "Eastfield",
    "Southbrook", "Central", "Royal", "Grand", "Old", "New", "Upper", "Lower",
]

_RESIDENTIAL_SUFFIXES = [
    "Apartments", "Residences", "Manor", "Court", "Place", "Terrace",
    "Commons", "Gardens", "Villas", "Heights", "Estates", "Flats",
    "Lodge", "Retreat", "Homestead", "Quarters",
]

_COMMERCIAL_TYPES: dict[str, list[str]] = {
    "bakery":       ["Bakery", "Bread Co.", "Pastry Shop", "Bake House"],
    "cafe":         ["Café", "Coffee House", "Roastery", "Espresso Bar"],
    "restaurant":   ["Grill", "Diner", "Bistro", "Kitchen", "Eatery", "Table"],
    "bar":          ["Tavern", "Pub", "Ale House", "Lounge", "Bar & Grill"],
    "grocery":      ["Market", "Grocer", "Food Store", "Fresh Market"],
    "pharmacy":     ["Pharmacy", "Drug Store", "Apothecary"],
    "hardware":     ["Hardware", "Supply Co.", "Tools & More"],
    "clothing":     ["Boutique", "Apparel", "Fashion", "Outfitters"],
    "bookstore":    ["Books", "Book Shop", "Library Books", "Reading Room"],
    "auto":         ["Auto", "Motors", "Garage", "Tire & Auto"],
    "bank":         ["Bank", "Savings", "Financial", "Credit Union"],
    "hotel":        ["Hotel", "Inn", "Suites", "Lodge", "Motel"],
    "office":       ["Associates", "Consulting", "Solutions", "Partners", "Group"],
    "clinic":       ["Clinic", "Medical Center", "Health Center", "Care"],
    "gym":          ["Fitness", "Gym", "Athletic Club", "Sports Center"],
    "salon":        ["Salon", "Hair Studio", "Beauty Bar", "Spa"],
    "default":      ["Shop", "Store", "Center", "Plaza", "Mart", "Depot"],
}

_INDUSTRIAL_NAMES = [
    "Works", "Mill", "Plant", "Foundry", "Yard", "Factory", "Forge",
    "Depot", "Warehouse", "Terminal", "Logistics", "Processing",
    "Distribution", "Manufacturing", "Industries",
]

_CIVIC_NAMES: dict[str, str] = {
    "city_hall":        "City Hall",
    "fire_station":     "Fire Station",
    "police":           "Police Department",
    "library":          "Public Library",
    "post_office":      "Post Office",
    "school":           "Elementary School",
    "high_school":      "High School",
    "university":       "University",
    "hospital":         "General Hospital",
    "park_building":    "Park Pavilion",
    "community_center": "Community Center",
    "town_hall":        "Town Hall",
}

_STREET_TYPES = [
    "Street", "Avenue", "Road", "Drive", "Lane", "Way", "Boulevard",
    "Court", "Place", "Circle", "Trail", "Path",
]

_GENERIC_STREET_NAMES = [
    "Main", "First", "Second", "Third", "Park", "Oak", "Maple", "Pine",
    "Cedar", "Elm", "Washington", "Lincoln", "Jefferson", "Madison",
    "Market", "Church", "School", "River", "Lake", "Hill", "Valley",
    "Spring", "Summer", "Winter", "Autumn", "Mill", "Bridge", "Union",
    "Central", "Commerce", "Industry", "Harbor",
]

# Zone type → (floors_low, floors_high, sqm_per_person_residential,
#               sqm_per_person_commercial, job_density)
_ZONE_PROFILE: dict[str, tuple[int, int, float, float, float]] = {
    "residential":  (1, 3,  35.0, 0.0,  0.00),
    "apartment":    (3, 12, 25.0, 0.0,  0.00),
    "commercial":   (1, 4,   0.0, 20.0, 0.05),
    "retail":       (1, 2,   0.0, 15.0, 0.08),
    "office":       (2, 8,   0.0, 18.0, 0.07),
    "industrial":   (1, 3,   0.0,  0.0, 0.03),
    "civic":        (1, 5,   0.0,  0.0, 0.04),
    "mixed":        (2, 6,  28.0, 20.0, 0.04),
    "park":         (1, 1,   0.0,  0.0, 0.00),
    "default":      (1, 2,  30.0, 20.0, 0.03),
}


# ---------------------------------------------------------------------------
# Utility helpers
# ---------------------------------------------------------------------------

def _rng(seed: int) -> random.Random:
    """Return a seeded Random instance."""
    return random.Random(seed)


def _det_seed(*parts) -> int:
    """Deterministic integer seed from arbitrary parts."""
    h = hashlib.md5("|".join(str(p) for p in parts).encode()).digest()
    return int.from_bytes(h[:4], "little")


def _pick(rng: random.Random, lst: list) -> Any:
    return lst[rng.randrange(len(lst))]


# ---------------------------------------------------------------------------
# 1. Street-address derivation
# ---------------------------------------------------------------------------

def _point_to_segment_distance(
    px: float, py: float,
    ax: float, ay: float,
    bx: float, by: float,
) -> tuple[float, float, float]:
    """
    Return (distance, t, perp_dist) where t∈[0,1] is the parameter along
    the segment AB closest to P, and distance is the Euclidean distance from
    P to that closest point.
    """
    dx, dy = bx - ax, by - ay
    seg_len_sq = dx * dx + dy * dy
    if seg_len_sq < 1e-9:
        dist = math.hypot(px - ax, py - ay)
        return dist, 0.0, dist
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg_len_sq))
    cx = ax + t * dx
    cy = ay + t * dy
    dist = math.hypot(px - cx, py - cy)
    return dist, t, dist


def _find_nearest_road(
    bx: float, by: float, roads: list[dict]
) -> tuple[dict | None, float]:
    """
    Find the road segment dict nearest to building centre (bx, by).
    Returns (road_dict, distance).  road_dict is None when roads is empty.
    """
    best_road: dict | None = None
    best_dist: float = math.inf

    for road in roads:
        pts = road.get("points", [])
        if len(pts) < 2:
            continue
        for i in range(len(pts) - 1):
            ax, ay = pts[i][0], pts[i][1]
            bx2, by2 = pts[i + 1][0], pts[i + 1][1]
            dist, _, _ = _point_to_segment_distance(bx, by, ax, ay, bx2, by2)
            if dist < best_dist:
                best_dist = dist
                best_road = road

    return best_road, best_dist


def _house_number(building_id: int, seed: int) -> int:
    """Deterministic odd/even house number in a realistic range."""
    rng = _rng(_det_seed(building_id, seed, "hnum"))
    base = rng.randint(1, 999) * 2  # even
    # Roads typically alternate odd/even sides; use id parity for side
    return base + (building_id % 2)


def _road_name(road: dict | None, params: dict, rng: random.Random) -> str:
    """
    Derive a human-readable road name.  Priority:
    1. road['name'] if set
    2. district_names from params
    3. generic name from embedded word list
    """
    if road and road.get("name"):
        return road["name"]

    district_names: list[str] = (
        params.get("district_names") or params.get("named_features", []) or []
    )
    if district_names:
        base = _pick(rng, district_names).split()[0]  # first word only
    else:
        base = _pick(rng, _GENERIC_STREET_NAMES)

    suffix = _pick(rng, _STREET_TYPES)
    return f"{base} {suffix}"


def _build_address(building: dict, roads: list[dict], params: dict, seed: int) -> str:
    bx = building.get("x", 0.0)
    by = building.get("y", 0.0)
    bid = building.get("id", 0)

    road, _dist = _find_nearest_road(bx, by, roads)
    num = _house_number(bid, seed)
    rng = _rng(_det_seed(bid, seed, "addr"))
    name = _road_name(road, params, rng)
    return f"{num} {name}"


# ---------------------------------------------------------------------------
# 2. Building name generator
# ---------------------------------------------------------------------------

def _infer_subtype(building: dict, manifest: dict) -> str:
    """
    Return a fine-grained subtype string.  Priority:
    building['subtype'] > building['zone_type'] > manifest lookup > 'default'
    """
    subtype = building.get("subtype") or ""
    if subtype:
        return subtype.lower()

    zone = (building.get("zone_type") or "").lower()
    # Try to look up from manifest if it has per-id info
    bid = building.get("id")
    if bid is not None and manifest:
        mentry = manifest.get(str(bid)) or manifest.get(bid)
        if mentry and isinstance(mentry, dict):
            subtype = (mentry.get("subtype") or mentry.get("zone_type") or "").lower()
            if subtype:
                return subtype

    return zone or "default"


def _procedural_name(building: dict, manifest: dict, params: dict, seed: int) -> str:
    bid = building.get("id", 0)
    subtype = _infer_subtype(building, manifest)
    zone = (building.get("zone_type") or "default").lower()
    rng = _rng(_det_seed(bid, seed, "name"))

    # --- Civic ---
    for key, name in _CIVIC_NAMES.items():
        if key in subtype or key in zone:
            return name

    # --- Park ---
    if "park" in zone or "park" in subtype:
        adj = _pick(rng, _ADJECTIVES)
        return f"{adj} Park"

    # --- Industrial ---
    if "industrial" in zone or "industrial" in subtype:
        adj = _pick(rng, _ADJECTIVES)
        suffix = _pick(rng, _INDUSTRIAL_NAMES)
        return f"{adj} {suffix}"

    # --- Residential ---
    if zone in ("residential", "apartment") or "residential" in subtype or "apartment" in subtype:
        adj = _pick(rng, _ADJECTIVES)
        suffix = _pick(rng, _RESIDENTIAL_SUFFIXES)
        return f"{adj} {suffix}"

    # --- Commercial / office / retail / mixed ---
    # Determine commercial subtype from subtype string
    biz_category = "default"
    for cat in _COMMERCIAL_TYPES:
        if cat in subtype:
            biz_category = cat
            break

    adj = _pick(rng, _ADJECTIVES)
    suffix = _pick(rng, _COMMERCIAL_TYPES[biz_category])

    # Sometimes prefix with street name fragment for flavour
    if rng.random() < 0.35:
        # Build a mini street name as prefix
        street_rng = _rng(_det_seed(bid, seed, "streetpfx"))
        base = _pick(street_rng, _GENERIC_STREET_NAMES)
        return f"{base} {suffix}"

    return f"{adj} {suffix}"


# ---------------------------------------------------------------------------
# 3. Occupancy / jobs
# ---------------------------------------------------------------------------

def _floor_estimate(building: dict, zone: str, params: dict, seed: int) -> int:
    """Deterministic floor count based on zone profile + small random variance."""
    profile = _ZONE_PROFILE.get(zone, _ZONE_PROFILE["default"])
    fl_lo, fl_hi = profile[0], profile[1]
    rng = _rng(_det_seed(building.get("id", 0), seed, "floors"))
    return rng.randint(fl_lo, fl_hi)


def _occupancy_and_jobs(building: dict, manifest: dict, params: dict, seed: int) -> tuple[int, int]:
    """
    Return (occupancy, jobs).
    occupancy: residential headcount
    jobs: employment headcount
    """
    zone = (building.get("zone_type") or "default").lower()
    profile = _ZONE_PROFILE.get(zone, _ZONE_PROFILE["default"])
    _, _, sqm_res, sqm_com, job_density = profile

    w = float(building.get("width", 10.0))
    h = float(building.get("height", 10.0))
    floors = _floor_estimate(building, zone, params, seed)
    area = w * h * floors  # gross floor area m²

    occupancy = 0
    if sqm_res > 0:
        occupancy = max(1, int(area / sqm_res))

    jobs = 0
    if sqm_com > 0:
        jobs = max(1, int(area / sqm_com))
    elif job_density > 0:
        jobs = max(1, int(area * job_density))

    return occupancy, jobs


# ---------------------------------------------------------------------------
# 4. Tags
# ---------------------------------------------------------------------------

def _build_tags(building: dict, manifest: dict, params: dict) -> dict:
    subtype = _infer_subtype(building, manifest)
    era = (
        building.get("era")
        or params.get("era")
        or params.get("inferred_era")
        or "contemporary"
    )
    zone = (building.get("zone_type") or "default").lower()

    tags: dict[str, Any] = {
        "subtype": subtype,
        "era": era,
        "zone": zone,
    }

    # Extra flavour from manifest entry
    bid = building.get("id")
    if bid is not None and manifest:
        mentry = manifest.get(str(bid)) or manifest.get(bid)
        if mentry and isinstance(mentry, dict):
            for k in ("style", "material", "condition", "landmark"):
                if k in mentry:
                    tags[k] = mentry[k]

    return tags


# ---------------------------------------------------------------------------
# 5. Gemini creative name batch (optional)
# ---------------------------------------------------------------------------

def _gemini_creative_names(
    batch: list[dict],
    gemini_key: str,
    params: dict,
    seed: int,
) -> dict[int, str]:
    """
    Call Gemini to produce creative building names for ``batch``.
    Returns a dict mapping building_id -> creative name string.
    Falls back to empty dict on any error.
    """
    town_name = params.get("town_name", "the town")

    # Build a compact description per building
    items = []
    for b in batch:
        items.append({
            "id": b["id"],
            "zone_type": b.get("zone_type", "default"),
            "subtype": b.get("subtype", ""),
            "address": b.get("_tmp_address", ""),
        })

    schema = {
        "type": "ARRAY",
        "items": {
            "type": "OBJECT",
            "properties": {
                "id":   {"type": "INTEGER"},
                "name": {"type": "STRING"},
            },
            "required": ["id", "name"],
        },
    }

    prompt_text = (
        f"You are a creative cartographer naming buildings in {town_name}.\n"
        f"For each building in the JSON list below, generate a short, evocative, "
        f"realistic name (2–5 words) appropriate for the zone type and subtype.\n"
        f"Return ONLY valid JSON matching the provided schema.\n\n"
        f"Buildings:\n{json.dumps(items, separators=(',', ':'))}"
    )

    payload = {
        "contents": [{"parts": [{"text": prompt_text}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseSchema": schema,
            "temperature": 0.9,
            "maxOutputTokens": 1024,
        },
    }

    url = f"{GEMINI_API_URL}?key={gemini_key}"
    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read().decode())
        # Navigate Gemini response envelope
        text = (
            body.get("candidates", [{}])[0]
            .get("content", {})
            .get("parts", [{}])[0]
            .get("text", "[]")
        )
        result_list = json.loads(text)
        return {int(entry["id"]): str(entry["name"]) for entry in result_list}
    except (urllib.error.URLError, urllib.error.HTTPError, json.JSONDecodeError,
            KeyError, IndexError, TypeError, ValueError):
        return {}


# ---------------------------------------------------------------------------
# 6. Core enrichment logic
# ---------------------------------------------------------------------------

def _enrich_one(
    building: dict,
    roads: list[dict],
    manifest: dict,
    params: dict,
    seed: int,
) -> dict:
    """Compute enrichment for a single building; returns enrichment dict."""
    bid = building.get("id", 0)
    address = _build_address(building, roads, params, seed)
    name = _procedural_name(building, manifest, params, seed)
    occupancy, jobs = _occupancy_and_jobs(building, manifest, params, seed)
    tags = _build_tags(building, manifest, params)

    return {
        "id": bid,
        "name": name,
        "address": address,
        "occupancy": occupancy,
        "jobs": jobs,
        "tags": tags,
    }


def enrich_structures(
    placed_buildings: list[dict],
    roads: list[dict],
    manifest: dict,
    params: dict,
    seed: int = 0,
    gemini_key: str | None = None,
) -> list[dict]:
    """
    Stage 2 enrichment pass.

    Parameters
    ----------
    placed_buildings : list[dict]
        Output of the procedural layout step.  Each dict must contain at
        minimum ``id``, ``x``, ``y``, ``width``, ``height``, ``zone_type``.
    roads : list[dict]
        Road-segment dicts.  Each must have a ``points`` key with a list of
        ``[x, y]`` coordinate pairs.  Optional ``name`` key used for addresses.
    manifest : dict
        Building manifest from compiler.py (may be empty ``{}``).
    params : dict
        Parameter dict produced by prompt_ai.py / CLI merge.  Keys used:
        ``district_names``, ``named_features``, ``town_name``, ``era``,
        ``inferred_era``, ``inferred_density``, etc.
    seed : int
        Global generation seed for determinism.
    gemini_key : str | None
        Gemini API key string.  If ``None``, the env var ``GEMINI_API_KEY``
        is checked.  If neither is available, Gemini enrichment is skipped.

    Returns
    -------
    list[dict]
        One enrichment dict per input building:
        ``{'id', 'name', 'address', 'occupancy', 'jobs', 'tags'}``.
    """
    # Resolve Gemini key (arg takes priority over env)
    resolved_key: str | None = gemini_key or os.environ.get("GEMINI_API_KEY")

    # --- Procedural pass (all buildings) ---
    enrichment: list[dict] = []
    for building in placed_buildings:
        e = _enrich_one(building, roads, manifest, params, seed)
        # Store temp address so Gemini prompt can reference it
        building["_tmp_address"] = e["address"]
        enrichment.append(e)

    # --- Optional Gemini creative rename pass ---
    if resolved_key and placed_buildings:
        # Sample up to GEMINI_BATCH_SIZE buildings that benefit from creativity
        # (skip parks, civic, industrial — they already have canonical names)
        candidates = [
            (i, b) for i, b in enumerate(placed_buildings)
            if (b.get("zone_type") or "default").lower()
            not in ("park", "civic", "industrial")
        ]

        rng = _rng(_det_seed(seed, "gemini_sample"))
        rng.shuffle(candidates)
        sample = candidates[:GEMINI_BATCH_SIZE]

        if sample:
            # Annotate sample buildings with temp address for context
            sample_bldgs = [placed_buildings[i] for i, _ in sample]
            for b, e in zip(sample_bldgs, [enrichment[i] for i, _ in sample]):
                b["_tmp_address"] = e["address"]

            creative = _gemini_creative_names(sample_bldgs, resolved_key, params, seed)

            # Merge creative names into enrichment list
            if creative:
                enr_by_id = {e["id"]: e for e in enrichment}
                for bid, cname in creative.items():
                    if bid in enr_by_id and cname:
                        enr_by_id[bid]["name"] = cname
                        enr_by_id[bid]["tags"]["name_source"] = "gemini"

    # Clean up temporary key
    for b in placed_buildings:
        b.pop("_tmp_address", None)

    return enrichment


# ---------------------------------------------------------------------------
# 7. apply_enrichment — merge pass
# ---------------------------------------------------------------------------

def apply_enrichment(
    placed_buildings: list[dict],
    enrichment: list[dict],
) -> list[dict]:
    """
    Merge enrichment dicts back into placed_buildings in-place.

    Parameters
    ----------
    placed_buildings : list[dict]
        Original building list (mutated in-place).
    enrichment : list[dict]
        Output of :func:`enrich_structures`.

    Returns
    -------
    list[dict]
        The same ``placed_buildings`` list, each dict now carrying the
        additional keys: ``name``, ``address``, ``occupancy``, ``jobs``,
        ``tags``.
    """
    # Build lookup for O(1) merges
    enr_by_id: dict[int, dict] = {e["id"]: e for e in enrichment}

    for building in placed_buildings:
        bid = building.get("id")
        if bid is None:
            continue
        e = enr_by_id.get(bid)
        if e is None:
            continue
        building["name"] = e["name"]
        building["address"] = e["address"]
        building["occupancy"] = e["occupancy"]
        building["jobs"] = e["jobs"]
        # Merge tags: preserve any pre-existing keys, enrich adds new ones
        existing_tags: dict = building.get("tags") or {}
        merged_tags = {**e["tags"], **existing_tags}
        building["tags"] = merged_tags

    return placed_buildings


# ---------------------------------------------------------------------------
# CLI convenience (also importable)
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> None:
    """
    Minimal standalone CLI for quick testing:
        python enrich.py --input buildings.json --roads roads.json
                         --params params.json --seed 42 --output enriched.json
    """
    import argparse
    import sys

    parser = argparse.ArgumentParser(
        description="Stage 2: Enrich building metadata"
    )
    parser.add_argument("--input",   required=True, help="JSON file: list of placed buildings")
    parser.add_argument("--roads",   default=None,  help="JSON file: list of road dicts")
    parser.add_argument("--params",  default=None,  help="JSON file: generation params dict")
    parser.add_argument("--manifest",default=None,  help="JSON file: building manifest dict")
    parser.add_argument("--seed",    type=int, default=0)
    parser.add_argument("--output",  default="-",   help="Output JSON file (- for stdout)")
    parser.add_argument("--gemini-key", default=None, dest="gemini_key")
    args = parser.parse_args(argv)

    with open(args.input) as fh:
        placed = json.load(fh)
    roads: list[dict] = []
    if args.roads:
        with open(args.roads) as fh:
            roads = json.load(fh)
    params: dict = {}
    if args.params:
        with open(args.params) as fh:
            params = json.load(fh)
    manifest: dict = {}
    if args.manifest:
        with open(args.manifest) as fh:
            manifest = json.load(fh)

    enrichment = enrich_structures(
        placed, roads, manifest, params,
        seed=args.seed, gemini_key=args.gemini_key
    )
    merged = apply_enrichment(placed, enrichment)

    out_text = json.dumps(merged, indent=2)
    if args.output == "-":
        sys.stdout.write(out_text + "\n")
    else:
        with open(args.output, "w") as fh:
            fh.write(out_text)
        print(f"Wrote {len(merged)} enriched buildings → {args.output}")


if __name__ == "__main__":
    main()
