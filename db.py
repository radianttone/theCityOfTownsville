"""
db.py — PostgreSQL + PostGIS Persistence Layer
===============================================
Lazy-imports psycopg2 (or psycopg v3) only inside functions so this module
can be imported cleanly in environments without a database driver installed.

Public API
----------
connect(db_url)                       -> connection
ensure_schema(conn)                   -> None
save_town(conn, town_id, name, seed,
          params, terrain, urban)     -> None
town_name_exists(conn, name)          -> bool
update_structure_metadata(conn,
    town_id, building_id, metadata)   -> None
sync_edits(conn, town_id, edits)      -> None
load_town(conn, town_id)              -> dict
"""

from __future__ import annotations

import json
import math
import os
import pathlib
from typing import Any

import config

# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _import_driver():
    """
    Try psycopg (v3) first, then psycopg2.
    Returns the module and a flag indicating which adapter flavour is in use.

    psycopg v3 uses %s-style placeholders and has a slightly different
    ``connection.autocommit`` API, but the SQL dialect is identical.
    """
    try:
        import psycopg  # type: ignore
        return psycopg, "psycopg3"
    except ImportError:
        pass
    try:
        import psycopg2  # type: ignore
        import psycopg2.extras  # type: ignore  (for execute_values / extras)
        return psycopg2, "psycopg2"
    except ImportError as exc:
        raise ImportError(
            "No PostgreSQL driver found.  Install 'psycopg[binary]' (v3) "
            "or 'psycopg2-binary' to enable database persistence."
        ) from exc


def _schema_sql() -> str:
    """Read schema.sql from config.SCHEMA_PATH (alongside db.py by default)."""
    schema_path = config.SCHEMA_PATH
    if not schema_path.exists():
        raise FileNotFoundError(
            f"schema.sql not found at {schema_path}.  "
            "Ensure it is in MAPGEN_DIR or update config.py."
        )
    return schema_path.read_text(encoding="utf-8")


def _building_wkt(
    cx: float, cy: float, width: float, height: float, angle_deg: float
) -> str:
    """
    Return a WKT Polygon string for a building footprint.

    The polygon is an axis-aligned rectangle centred at (cx, cy) with the
    given width/height, then rotated *angle_deg* degrees counter-clockwise
    around its centre.

    Uses shapely for correctness; falls back to pure-Python trig if shapely
    is unavailable.
    """
    try:
        from shapely.geometry import box as shapely_box  # type: ignore
        from shapely.affinity import rotate as shapely_rotate  # type: ignore

        half_w = width / 2.0
        half_h = height / 2.0
        rect = shapely_box(cx - half_w, cy - half_h, cx + half_w, cy + half_h)
        if angle_deg % 360.0 != 0.0:
            rect = shapely_rotate(rect, angle_deg, origin=(cx, cy), use_radians=False)
        return rect.wkt
    except ImportError:
        pass

    # Pure-Python fallback — rotated rectangle corners
    rad = math.radians(angle_deg)
    cos_a, sin_a = math.cos(rad), math.sin(rad)
    half_w = width / 2.0
    half_h = height / 2.0

    # Corners relative to centre before rotation
    corners_local = [
        (-half_w, -half_h),
        ( half_w, -half_h),
        ( half_w,  half_h),
        (-half_w,  half_h),
    ]

    def _rotate(dx: float, dy: float):
        return (
            cx + dx * cos_a - dy * sin_a,
            cy + dx * sin_a + dy * cos_a,
        )

    pts = [_rotate(dx, dy) for dx, dy in corners_local]
    pts.append(pts[0])  # close ring
    coords_str = ", ".join(f"{x:.4f} {y:.4f}" for x, y in pts)
    return f"POLYGON(({coords_str}))"


def _road_network_wkt(urban: dict) -> str | None:
    """
    Convert the urban road network to WKT MultiLineString.

    ``urban`` is expected to have a ``road_segments`` key whose value is a
    list of segment dicts, each with a ``coords`` key — a list of [x, y]
    pairs forming a polyline.  Any other structure is silently skipped.
    """
    segments = urban.get("road_segments") or urban.get("roads") or []
    if not segments:
        return None

    line_parts: list[str] = []
    for seg in segments:
        coords = seg.get("coords") or []
        if len(coords) < 2:
            continue
        pts_str = ", ".join(f"{c[0]:.1f} {c[1]:.1f}" for c in coords)
        line_parts.append(f"({pts_str})")

    if not line_parts:
        return None

    return "MULTILINESTRING(" + ", ".join(line_parts) + ")"


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def connect(db_url: str):
    """
    Open and return a database connection.

    Parameters
    ----------
    db_url:
        A libpq connection string, e.g.
        ``postgresql://user:pass@host:5432/dbname``

    Returns
    -------
    A live connection object (psycopg3 or psycopg2 Connection).
    """
    driver, flavour = _import_driver()
    conn = driver.connect(db_url)
    if flavour == "psycopg3":
        conn.autocommit = False
    return conn


def ensure_schema(conn) -> None:
    """
    Execute schema.sql against *conn*, creating tables and indexes
    if they do not already exist.  Commits the DDL transaction.
    """
    ddl = _schema_sql()
    with conn.cursor() as cur:
        cur.execute(ddl)
    conn.commit()


def town_name_exists(conn, name: str) -> bool:
    """Return True if a town with *name* (case-insensitive) already exists."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT 1 FROM towns WHERE lower(name) = lower(%s) LIMIT 1",
            (name.strip(),),
        )
        return cur.fetchone() is not None


def save_town(
    conn,
    town_id: str,
    name: str,
    seed: int,
    params: dict,
    terrain: dict,
    urban: dict,
) -> None:
    """
    Persist a fully generated town, its road network, and all structure
    footprints to the database in a single transaction.

    Parameters
    ----------
    conn:
        Live database connection (from :func:`connect`).
    town_id:
        UUID string for the town (must be unique).
    name:
        Human-readable town name.
    seed:
        RNG seed used during generation.
    params:
        Serialisable dict of generation parameters (CLI flags, AI output, …).
    terrain:
        Terrain data dict (heightfield summary, named features, …).
    urban:
        Urban data dict.  Expected keys:

        * ``road_segments`` — list of ``{coords: [[x,y],…], …}`` dicts
        * ``districts``     — district metadata dict / list
        * ``placed_buildings`` — list of building dicts with keys:
          ``id``, ``x``, ``y``, ``width``, ``height``, ``angle``,
          ``zone_type`` / ``zone_type_id``
    """
    road_wkt = _road_network_wkt(urban)
    districts = urban.get("districts", {})

    with conn.cursor() as cur:
        # ------------------------------------------------------------------
        # Upsert town row
        # ------------------------------------------------------------------
        if road_wkt:
            cur.execute(
                """
                INSERT INTO towns
                    (id, name, seed, params, terrain_data, road_network, districts)
                VALUES
                    (%s, %s, %s, %s::jsonb, %s::jsonb,
                     ST_GeomFromText(%s, 0), %s::jsonb)
                ON CONFLICT (id) DO UPDATE SET
                    name         = EXCLUDED.name,
                    seed         = EXCLUDED.seed,
                    params       = EXCLUDED.params,
                    terrain_data = EXCLUDED.terrain_data,
                    road_network = EXCLUDED.road_network,
                    districts    = EXCLUDED.districts
                """,
                (
                    town_id,
                    name,
                    seed,
                    json.dumps(params),
                    json.dumps(terrain),
                    road_wkt,
                    json.dumps(districts),
                ),
            )
        else:
            cur.execute(
                """
                INSERT INTO towns
                    (id, name, seed, params, terrain_data, districts)
                VALUES
                    (%s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb)
                ON CONFLICT (id) DO UPDATE SET
                    name         = EXCLUDED.name,
                    seed         = EXCLUDED.seed,
                    params       = EXCLUDED.params,
                    terrain_data = EXCLUDED.terrain_data,
                    districts    = EXCLUDED.districts
                """,
                (
                    town_id,
                    name,
                    seed,
                    json.dumps(params),
                    json.dumps(terrain),
                    json.dumps(districts),
                ),
            )

        # ------------------------------------------------------------------
        # Bulk-insert structures
        # ------------------------------------------------------------------
        buildings: list[dict] = urban.get("placed_buildings", [])
        if not buildings:
            conn.commit()
            return

        # Build rows for executemany
        rows: list[tuple] = []
        for b in buildings:
            bid      = int(b["id"])
            cx       = float(b.get("x", b.get("cx", 0.0)))
            cy       = float(b.get("y", b.get("cy", 0.0)))
            width    = float(b.get("width",  10.0))
            height   = float(b.get("height", 10.0))
            angle    = float(b.get("angle",   0.0))
            # Accept either zone_type (string) or zone_type_id (int mapped to str)
            zone     = str(b.get("zone_type") or b.get("zone_type_id", "unknown"))
            metadata = b.get("metadata", {}) or {}
            wkt      = _building_wkt(cx, cy, width, height, angle)

            rows.append((
                town_id,
                bid,
                zone,
                wkt,
                round(cx, 1),
                round(cy, 1),
                round(width, 1),
                round(height, 1),
                round(angle, 4),
                json.dumps(metadata),
            ))

        # Delete existing structures for this town so an ON CONFLICT clause
        # isn't needed for the bulk insert (keeps the SQL simple and fast).
        cur.execute("DELETE FROM structures WHERE town_id = %s", (town_id,))

        _executemany(
            cur,
            """
            INSERT INTO structures
                (town_id, building_id, zone_type, geom,
                 center_x, center_y, width, height, angle, metadata)
            VALUES
                (%s, %s, %s,
                 ST_GeomFromText(%s, 0),
                 %s, %s, %s, %s, %s, %s::jsonb)
            """,
            rows,
        )

    conn.commit()


def update_structure_metadata(
    conn,
    town_id: str,
    building_id: int,
    metadata: dict,
) -> None:
    """
    Merge *metadata* into the existing JSONB metadata for a single structure.

    Uses PostgreSQL's ``||`` merge operator so existing keys not present in
    *metadata* are preserved.

    Parameters
    ----------
    conn:
        Live database connection.
    town_id:
        UUID of the parent town.
    building_id:
        Integer building identifier.
    metadata:
        Dict of metadata fields to set / overwrite.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE structures
               SET metadata   = metadata || %s::jsonb,
                   updated_at = now()
             WHERE town_id    = %s
               AND building_id = %s
            """,
            (json.dumps(metadata), town_id, building_id),
        )
        if cur.rowcount == 0:
            raise ValueError(
                f"No structure found for town_id={town_id!r}, "
                f"building_id={building_id}."
            )
    conn.commit()


def sync_edits(conn, town_id: str, edits: list[dict]) -> None:
    """
    Apply a batch of offline editor diffs to the database.

    Parameters
    ----------
    conn:
        Live database connection.
    town_id:
        UUID of the parent town.
    edits:
        List of dicts, each with keys:

        * ``building_id`` (int) — target structure
        * ``metadata`` (dict)   — metadata to merge in (uses ``||`` operator)

    All edits are applied in a single transaction.  If any UPDATE finds no
    matching row it raises ``ValueError`` and rolls back.
    """
    if not edits:
        return

    with conn.cursor() as cur:
        for edit in edits:
            bid      = int(edit["building_id"])
            metadata = edit.get("metadata") or {}
            cur.execute(
                """
                UPDATE structures
                   SET metadata   = metadata || %s::jsonb,
                       updated_at = now()
                 WHERE town_id     = %s
                   AND building_id = %s
                """,
                (json.dumps(metadata), town_id, bid),
            )
            if cur.rowcount == 0:
                conn.rollback()
                raise ValueError(
                    f"sync_edits: no structure matched town_id={town_id!r}, "
                    f"building_id={bid}.  Transaction rolled back."
                )
    conn.commit()


def load_town(conn, town_id: str) -> dict:
    """
    Load a complete town record and all its structures from the database.

    Returns
    -------
    dict with keys:

    ``id``, ``name``, ``seed``, ``params``, ``terrain_data``,
    ``districts``, ``created_at``, ``road_network_wkt``,
    ``placed_buildings``

    ``placed_buildings`` is a list of dicts compatible with the
    ``urban["placed_buildings"]`` format expected by the rest of the
    pipeline:

    .. code-block:: python

        {
            "id":        <building_id>,
            "x":         <center_x>,
            "y":         <center_y>,
            "width":     <width>,
            "height":    <height>,
            "angle":     <angle>,
            "zone_type": <zone_type>,
            "metadata":  <metadata dict>,
        }
    """
    with conn.cursor() as cur:
        # --- town row ---
        cur.execute(
            """
            SELECT
                id::text,
                name,
                seed,
                params,
                terrain_data,
                ST_AsText(road_network) AS road_network_wkt,
                districts,
                created_at
            FROM towns
            WHERE id = %s::uuid
            """,
            (town_id,),
        )
        row = cur.fetchone()
        if row is None:
            raise ValueError(f"Town {town_id!r} not found in the database.")

        col_names = [desc[0] for desc in cur.description]
        town: dict[str, Any] = dict(zip(col_names, row))

        # psycopg2 returns JSONB as str; psycopg3 returns dict already
        for key in ("params", "terrain_data", "districts"):
            if isinstance(town[key], str):
                town[key] = json.loads(town[key])

        # created_at -> ISO string for JSON serialisability
        if hasattr(town.get("created_at"), "isoformat"):
            town["created_at"] = town["created_at"].isoformat()

        # --- structure rows ---
        cur.execute(
            """
            SELECT
                building_id,
                zone_type,
                center_x,
                center_y,
                width,
                height,
                angle,
                metadata,
                updated_at
            FROM structures
            WHERE town_id = %s::uuid
            ORDER BY building_id
            """,
            (town_id,),
        )
        buildings = []
        for srow in cur.fetchall():
            (bid, zone, cx, cy, w, h, ang, meta, upd) = srow
            if isinstance(meta, str):
                meta = json.loads(meta)
            buildings.append(
                {
                    "id":         int(bid),
                    "x":          float(cx),
                    "y":          float(cy),
                    "width":      float(w),
                    "height":     float(h),
                    "angle":      float(ang),
                    "zone_type":  zone,
                    "metadata":   meta or {},
                    "updated_at": upd.isoformat() if hasattr(upd, "isoformat") else str(upd),
                }
            )

    town["placed_buildings"] = buildings
    return town


# ---------------------------------------------------------------------------
# Internal utility
# ---------------------------------------------------------------------------

def _executemany(cur, sql: str, rows: list[tuple]) -> None:
    """
    Portable bulk execute that works with both psycopg2 and psycopg (v3).

    For large batches (>500 rows) with psycopg2 we use
    ``psycopg2.extras.execute_values`` for a significant speed-up.
    With psycopg v3 the driver's native ``executemany`` is fast enough.
    """
    if not rows:
        return
    try:
        # psycopg v3 — executemany is pipeline-accelerated
        cur.executemany(sql, rows)
    except AttributeError:
        # psycopg2 — fall back to extras.execute_values when available
        try:
            import psycopg2.extras  # type: ignore
            # execute_values uses %s for the entire VALUES section; we need
            # to convert the per-row template from the INSERT above.
            # Simplest portable approach: iterate (small overhead, still
            # one round-trip per row, but always correct).
            for row in rows:
                cur.execute(sql, row)
        except ImportError:
            for row in rows:
                cur.execute(sql, row)
