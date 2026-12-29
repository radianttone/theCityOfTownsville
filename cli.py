"""
cli.py — Main CLI entrypoint for the procedural town generator.

Subcommands:
  generate    Generate a new town (default if no subcommand given)
  enrich      Run Stage 2 enrichment on an existing town
  sync-edits  Push a JSON edits file to the database
  export-sql  Emit SQL UPDATE statements from an edits file (no DB needed)
"""

import argparse
import os
import sys
import time
import uuid

import config


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _eprint(*args, **kwargs):
    """Print to stderr."""
    print(*args, file=sys.stderr, **kwargs)


def _stage(label: str) -> float:
    """Print a stage header to stderr and return the current time."""
    _eprint(f"\n[{time.strftime('%H:%M:%S')}] ▶  {label}")
    return time.time()


def _done(t0: float, label: str = ""):
    elapsed = time.time() - t0
    suffix = f"  ({label})" if label else ""
    _eprint(f"            ✔  done in {elapsed:.2f}s{suffix}")


def _build_overrides(args: argparse.Namespace) -> dict:
    """Collect only the explicitly supplied optional flags into an overrides dict."""
    mapping = {
        "era": "era",
        "grid_regularity": "grid_regularity",
        "density": "density",
        "green_space": "green_space",
        "industry_type": "industry_type",
    }
    overrides: dict = {}
    for attr, key in mapping.items():
        val = getattr(args, attr, None)
        if val is not None:
            overrides[key] = val
    return overrides


# ---------------------------------------------------------------------------
# Subcommand: generate
# ---------------------------------------------------------------------------

def cmd_generate(args: argparse.Namespace) -> int:
    import random
    import prompt_ai
    import terrain as terrain_mod
    import compiler
    import urban as urban_mod
    import bundler

    seed = args.seed if args.seed is not None else random.randint(0, 2**31 - 1)
    town_id = args.town_id or str(uuid.uuid4())
    town_name = (args.name or "").strip()
    output_path = args.output

    if not town_name:
        _eprint("ERROR: --name must be a non-empty, distinct town name.")
        return 1

    _eprint(f"Town ID  : {town_id}")
    _eprint(f"Town Name: {town_name}")
    _eprint(f"Seed     : {seed}")
    _eprint(f"Output   : {output_path}")

    # ── Stage 1: Interpret prompt ────────────────────────────────────────────
    t0 = _stage("Interpreting prompt …")
    overrides = _build_overrides(args)
    try:
        params = prompt_ai.interpret_prompt(args.prompt or "", overrides)
    except Exception as exc:
        _eprint(f"ERROR during prompt interpretation: {exc}")
        return 1
    _done(t0)

    # ── Stage 2: Generate terrain ────────────────────────────────────────────
    t0 = _stage("Generating terrain …")
    try:
        terrain = terrain_mod.generate_terrain(params, seed)
    except Exception as exc:
        _eprint(f"ERROR during terrain generation: {exc}")
        return 1
    _done(t0)

    # ── Stage 3: Compile assets ──────────────────────────────────────────────
    t0 = _stage("Compiling asset manifest …")
    try:
        manifest = compiler.compile_assets(
            args.population,
            args.home_ratio,
            args.small_biz_ratio,
            params,
            seed,
        )
    except Exception as exc:
        _eprint(f"ERROR during asset compilation: {exc}")
        return 1
    _done(t0)

    # ── Stage 4: Generate urban layout ──────────────────────────────────────
    t0 = _stage("Generating urban layout …")
    try:
        urban = urban_mod.generate_urban(terrain, manifest, params, seed)
    except Exception as exc:
        _eprint(f"ERROR during urban generation: {exc}")
        return 1
    _done(t0)

    # ── Stage 5 (optional): Enrichment ──────────────────────────────────────
    enrichment: list = []
    if args.enrich:
        import enrich as enrich_mod
        gemini_key = os.environ.get("GEMINI_API_KEY", "")
        t0 = _stage("Enriching structures (Stage 2) …")
        try:
            raw_enrichment = enrich_mod.enrich_structures(
                urban.get("placed_buildings", []),
                urban.get("roads", []),
                manifest,
                params,
                seed,
                gemini_key,
            )
            enrichment = enrich_mod.apply_enrichment(
                urban.get("placed_buildings", []),
                raw_enrichment,
            )
        except Exception as exc:
            _eprint(f"ERROR during enrichment: {exc}")
            return 1
        _done(t0)

    # ── Stage 6 (optional): Persist to DB ───────────────────────────────────
    db_url = config.get_db_url(args.db_url) if (args.db_url or args.use_db) else None
    if args.use_db and not db_url:
        _eprint("ERROR: --use-db was specified, but no DB config was found in db.conf or environment.")
        return 1
    if db_url:
        import db as db_mod
        t0 = _stage("Saving town to database …")
        try:
            conn = db_mod.connect(db_url)
            db_mod.ensure_schema(conn)
            if db_mod.town_name_exists(conn, town_name):
                _eprint(f"ERROR: A town named {town_name!r} already exists. Please choose a distinct name.")
                return 1
            db_mod.save_town(conn, town_id, town_name, seed, params, terrain, urban)
        except Exception as exc:
            _eprint(f"ERROR persisting to database: {exc}")
            return 1
        _done(t0)

    # ── Stage 7: Bundle output ───────────────────────────────────────────────
    t0 = _stage("Bundling output …")
    try:
        bundler.bundle(
            terrain, urban, manifest, enrichment, args.api_endpoint, output_path,
            town_id=town_id,
            town_name=town_name,
        )
    except Exception as exc:
        _eprint(f"ERROR during bundling: {exc}")
        return 1
    _done(t0)

    # ── Final report ────────────────────────────────────────────────────────
    try:
        size = os.path.getsize(output_path)
    except OSError:
        size = 0
    print(f"Generated: {output_path} ({size} bytes)")
    return 0


# ---------------------------------------------------------------------------
# Subcommand: enrich
# ---------------------------------------------------------------------------

def cmd_enrich(args: argparse.Namespace) -> int:
    import enrich as enrich_mod
    import bundler

    town_id = args.town_id
    seed = args.seed
    output_path = args.output

    _eprint(f"Town ID  : {town_id}")
    _eprint(f"Seed     : {seed}")
    _eprint(f"Output   : {output_path}")

    # ── Load existing town data ──────────────────────────────────────────────
    t0 = _stage("Loading existing town data …")
    terrain = urban = manifest = params = None

    if args.db_url:
        import db as db_mod
        try:
            conn = db_mod.connect(args.db_url)
            db_mod.ensure_schema(conn)
            town = db_mod.load_town(conn, town_id)
            terrain = town.get("terrain")
            urban = town.get("urban")
            manifest = town.get("manifest")
            params = town.get("params")
        except Exception as exc:
            _eprint(f"ERROR loading town from database: {exc}")
            return 1

    elif args.input_html:
        import json
        import re
        try:
            with open(args.input_html, "r", encoding="utf-8") as fh:
                html = fh.read()
            match = re.search(
                r'<script[^>]+id=["\']town-data["\'][^>]*>(.*?)</script>',
                html,
                re.DOTALL,
            )
            if not match:
                _eprint("ERROR: Could not find <script id=\"town-data\"> block in HTML file.")
                return 1
            town = json.loads(match.group(1))
            terrain = town.get("terrain")
            urban = town.get("urban")
            manifest = town.get("manifest")
            params = town.get("params", {})
        except (OSError, json.JSONDecodeError) as exc:
            _eprint(f"ERROR reading input HTML: {exc}")
            return 1
    else:
        _eprint("ERROR: Either --db-url or --input-html must be provided for the enrich subcommand.")
        return 1

    if terrain is None or urban is None:
        _eprint("ERROR: Loaded town data is incomplete (missing terrain or urban).")
        return 1

    _done(t0)

    # ── Run enrichment ───────────────────────────────────────────────────────
    gemini_key = os.environ.get("GEMINI_API_KEY", "")
    t0 = _stage("Enriching structures …")
    try:
        raw_enrichment = enrich_mod.enrich_structures(
            urban.get("placed_buildings", []),
            urban.get("roads", []),
            manifest,
            params,
            seed,
            gemini_key,
        )
        enrichment = enrich_mod.apply_enrichment(
            urban.get("placed_buildings", []),
            raw_enrichment,
        )
    except Exception as exc:
        _eprint(f"ERROR during enrichment: {exc}")
        return 1
    _done(t0)

    # ── Persist enrichment to DB (if available) ──────────────────────────────
    if args.db_url:
        import db as db_mod
        t0 = _stage("Persisting enrichment metadata to database …")
        try:
            for building in enrichment:
                db_mod.update_structure_metadata(
                    conn,  # noqa: F821  — defined above in the db_url branch
                    town_id,
                    building.get("building_id"),
                    building.get("metadata", {}),
                )
        except Exception as exc:
            _eprint(f"WARNING: Could not persist enrichment to database: {exc}")
            # Non-fatal — continue to bundle
        _done(t0)

    # ── Re-bundle ────────────────────────────────────────────────────────────
    t0 = _stage("Bundling enriched output …")
    try:
        bundler.bundle(
            terrain, urban, manifest, enrichment, None, output_path,
            town_id=town_id,
            town_name=(town.get("name") or (params or {}).get("town_name") or f"Town {town_id[:8]}"),
        )
    except Exception as exc:
        _eprint(f"ERROR during bundling: {exc}")
        return 1
    _done(t0)

    try:
        size = os.path.getsize(output_path)
    except OSError:
        size = 0
    print(f"Generated: {output_path} ({size} bytes)")
    return 0


# ---------------------------------------------------------------------------
# Subcommand: sync-edits
# ---------------------------------------------------------------------------

def cmd_sync_edits(args: argparse.Namespace) -> int:
    import json
    import db as db_mod

    # Load edits file
    t0 = _stage(f"Loading edits from {args.edits} …")
    try:
        with open(args.edits, "r", encoding="utf-8") as fh:
            edits = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        _eprint(f"ERROR reading edits file: {exc}")
        return 1
    _done(t0, f"{len(edits)} edit(s)")

    # Connect and sync
    t0 = _stage("Connecting to database …")
    try:
        conn = db_mod.connect(args.db_url)
        db_mod.ensure_schema(conn)
    except Exception as exc:
        _eprint(f"ERROR connecting to database: {exc}")
        return 1
    _done(t0)

    t0 = _stage("Syncing edits …")
    try:
        db_mod.sync_edits(conn, args.town_id, edits)
    except Exception as exc:
        _eprint(f"ERROR syncing edits: {exc}")
        return 1
    _done(t0)

    print(f"Synced {len(edits)} edit(s) for town {args.town_id}.")
    return 0


# ---------------------------------------------------------------------------
# Subcommand: export-sql
# ---------------------------------------------------------------------------

def cmd_export_sql(args: argparse.Namespace) -> int:
    import json

    # Load edits file
    t0 = _stage(f"Loading edits from {args.edits} …")
    try:
        with open(args.edits, "r", encoding="utf-8") as fh:
            edits = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        _eprint(f"ERROR reading edits file: {exc}")
        return 1
    _done(t0, f"{len(edits)} edit(s)")

    # Build SQL
    t0 = _stage(f"Writing SQL to {args.output} …")
    lines = []
    for edit in edits:
        building_id = edit.get("building_id")
        metadata = edit.get("metadata", {})
        if building_id is None:
            _eprint(f"WARNING: Skipping edit with missing building_id: {edit}")
            continue
        # Escape single quotes inside the JSON value
        metadata_json = json.dumps(metadata, ensure_ascii=False).replace("'", "''")
        lines.append(
            f"UPDATE structures "
            f"SET metadata = '{metadata_json}', updated_at = now() "
            f"WHERE town_id = '{args.town_id}' AND building_id = {building_id};"
        )

    sql_output = "\n".join(lines) + ("\n" if lines else "")

    try:
        with open(args.output, "w", encoding="utf-8") as fh:
            fh.write(sql_output)
    except OSError as exc:
        _eprint(f"ERROR writing SQL file: {exc}")
        return 1
    _done(t0)

    print(f"Exported {len(lines)} SQL statement(s) to {args.output}.")
    return 0


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mapgen",
        description="Procedural town generator CLI.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )

    subparsers = parser.add_subparsers(dest="subcommand")

    # ── generate ──────────────────────────────────────────────────────────────
    gen = subparsers.add_parser(
        "generate",
        help="Generate a new procedural town.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    gen.add_argument("--name", type=str, required=True, help="Distinct name for this town generation.")
    gen.add_argument("--prompt", type=str, default=None, help="Natural-language description of the town.")
    gen.add_argument("--population", type=int, default=10_000, help="Target population.")
    gen.add_argument("--home-ratio", type=float, default=0.6, dest="home_ratio", help="Fraction of buildings that are residences (0–1).")
    gen.add_argument("--small-biz-ratio", type=float, default=0.4, dest="small_biz_ratio", help="Fraction of non-residential buildings that are small businesses (0–1).")
    gen.add_argument("--era", type=str, default=None, choices=["medieval", "colonial", "industrial", "modern", "contemporary"], help="Architectural era.")
    gen.add_argument("--grid-regularity", type=float, default=None, dest="grid_regularity", metavar="[0-1]", help="How grid-like the street layout is.")
    gen.add_argument("--density", type=float, default=None, metavar="[0-1]", help="Building density.")
    gen.add_argument("--green-space", type=float, default=None, dest="green_space", metavar="[0-1]", help="Fraction of area devoted to parks/green space.")
    gen.add_argument("--industry-type", type=str, default=None, dest="industry_type", choices=["agriculture", "manufacturing", "tech", "mixed", "tourism"], help="Dominant industry.")
    gen.add_argument("--seed", type=int, default=None, help="RNG seed (random if omitted).")
    gen.add_argument("--output", type=str, default=config.DEFAULT_OUTPUT, help="Output HTML path.")
    gen.add_argument("--db-url", type=str, default=None, dest="db_url", help="Database connection URL.")
    gen.add_argument("--use-db", action="store_true", default=False, dest="use_db", help="Persist town to PostgreSQL using db.conf / env vars (keeps credentials off argv).")
    gen.add_argument("--api-endpoint", type=str, default=config.API_ENDPOINT, dest="api_endpoint", help="API endpoint embedded in the bundle.")
    gen.add_argument("--enrich", action="store_true", default=False, help="Run Stage 2 AI enrichment after generation.")
    gen.add_argument("--town-id", type=str, default=None, dest="town_id", help="Override the auto-generated town UUID.")

    # ── enrich ────────────────────────────────────────────────────────────────
    enr = subparsers.add_parser(
        "enrich",
        help="Run Stage 2 enrichment on an existing town.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    enr.add_argument("--town-id", type=str, required=True, dest="town_id", help="UUID of the town to enrich.")
    enr.add_argument("--db-url", type=str, default=None, dest="db_url", help="Database connection URL (source of truth).")
    enr.add_argument("--input-html", type=str, default=None, dest="input_html", help="Path to existing town_map.html to load data from.")
    enr.add_argument("--output", type=str, default="town_map.html", help="Output HTML path.")
    enr.add_argument("--seed", type=int, default=0, help="RNG seed for enrichment.")

    # ── sync-edits ────────────────────────────────────────────────────────────
    sync = subparsers.add_parser(
        "sync-edits",
        help="Push a JSON edits file to the database.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    sync.add_argument("--db-url", type=str, required=True, dest="db_url", help="Database connection URL.")
    sync.add_argument("--edits", type=str, required=True, help="Path to JSON edits file (list of {building_id, metadata}).")
    sync.add_argument("--town-id", type=str, required=True, dest="town_id", help="UUID of the town the edits belong to.")

    # ── export-sql ────────────────────────────────────────────────────────────
    sql = subparsers.add_parser(
        "export-sql",
        help="Emit SQL UPDATE statements from an edits file (no DB connection needed).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    sql.add_argument("--edits", type=str, required=True, help="Path to JSON edits file (list of {building_id, metadata}).")
    sql.add_argument("--town-id", type=str, required=True, dest="town_id", help="UUID of the town the edits belong to.")
    sql.add_argument("--output", type=str, default="edits.sql", help="Output SQL file path.")

    return parser


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    parser = _build_parser()
    args = parser.parse_args()

    # Default to `generate` when no subcommand is given
    if args.subcommand is None:
        args.subcommand = "generate"
        # Re-parse so generate's defaults are applied when invoked bare
        args = parser.parse_args(["generate"] + sys.argv[1:])

    dispatch = {
        "generate": cmd_generate,
        "enrich": cmd_enrich,
        "sync-edits": cmd_sync_edits,
        "export-sql": cmd_export_sql,
    }

    handler = dispatch.get(args.subcommand)
    if handler is None:
        parser.print_help()
        sys.exit(1)

    try:
        exit_code = handler(args)
    except KeyboardInterrupt:
        _eprint("\nInterrupted.")
        sys.exit(130)
    except Exception as exc:
        _eprint(f"\nUnhandled error: {exc}")
        raise

    sys.exit(exit_code)


if __name__ == "__main__":
    main()
