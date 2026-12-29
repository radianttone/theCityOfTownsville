"""
tests.py — Comprehensive unit test suite for the procedural town generator.

Run with:
    python tests.py
    python -m pytest tests.py
"""

from __future__ import annotations

import io
import json
import os
import re
import sys
import tempfile
import unittest
import unittest.mock as mock
from copy import deepcopy
from html.parser import HTMLParser

# ---------------------------------------------------------------------------
# Project imports
# ---------------------------------------------------------------------------

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from prompt_ai import interpret_prompt, DEFAULT_PARAMS
from terrain import generate_terrain
from compiler import compile_assets
from urban import generate_urban
from enrich import enrich_structures, apply_enrichment
import db
import bundler

import numpy as np

# ---------------------------------------------------------------------------
# Shared fixture helpers
# ---------------------------------------------------------------------------

_SMALL_PARAMS = {
    "landform_type": "hilly",
    "relief_intensity": 0.5,
    "ridge_orientation_deg": 45,
    "water_features": [],
    "named_features": [],
    "inferred_era": "modern",
    "inferred_grid_regularity": 0.6,
    "inferred_density": 0.5,
    "inferred_green_space": 0.3,
    "inferred_industry_type": "mixed",
    "town_name": "Test Town",
    "district_names": [],
    # compiler-compatible aliases
    "density": 0.5,
    "era": "modern",
    "industry_type": "mixed",
    "green_space": 0.15,
    "grid_regularity": 0.6,
}


def _make_terrain(seed: int = 0) -> dict:
    return generate_terrain(_SMALL_PARAMS, seed=seed)


def _make_manifest(population: int = 1000, seed: int = 0) -> dict:
    return compile_assets(population, 0.6, 0.4, _SMALL_PARAMS, seed=seed)


def _make_urban(terrain: dict, manifest: dict, seed: int = 0) -> dict:
    return generate_urban(terrain, manifest, _SMALL_PARAMS, seed=seed)


# ---------------------------------------------------------------------------
# TestPromptAI
# ---------------------------------------------------------------------------

_MOCK_AI_RESPONSE = {
    "landform_type": "coastal",
    "relief_intensity": 0.65,
    "ridge_orientation_deg": 90,
    "water_features": ["river", "bay"],
    "named_features": ["Silver Creek", "Redstone Ridge"],
    "inferred_era": "colonial",
    "inferred_grid_regularity": 0.4,
    "inferred_density": 0.6,
    "inferred_green_space": 0.2,
    "inferred_industry_type": "maritime",
    "town_name": "Port Halcyon",
    "district_names": ["Harbour Quarter", "Old Market"],
}

_GEMINI_ENVELOPE = {
    "candidates": [
        {
            "content": {
                "parts": [{"text": json.dumps(_MOCK_AI_RESPONSE)}]
            }
        }
    ]
}

_REQUIRED_KEYS = list(DEFAULT_PARAMS.keys())


def _make_mock_urlopen(response_dict: dict):
    """Return a mock urlopen context manager that returns JSON bytes."""
    raw = json.dumps(response_dict).encode("utf-8")
    mock_resp = mock.MagicMock()
    mock_resp.read.return_value = raw
    mock_resp.__enter__ = lambda s: mock_resp
    mock_resp.__exit__ = mock.MagicMock(return_value=False)
    return mock.MagicMock(return_value=mock_resp)


class TestPromptAI(unittest.TestCase):
    """Tests for prompt_ai.interpret_prompt and DEFAULT_PARAMS."""

    def test_interpret_prompt_mocked_success(self):
        """Mock urlopen → valid JSON.  All required keys must be present."""
        with mock.patch("urllib.request.urlopen", _make_mock_urlopen(_GEMINI_ENVELOPE)):
            with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "fake-key"}):
                result = interpret_prompt("coastal fishing village")

        self.assertIsInstance(result, dict)
        for key in _REQUIRED_KEYS:
            self.assertIn(key, result, f"Missing required key: {key}")

    def test_interpret_prompt_fallback_on_error(self):
        """When urlopen raises, interpret_prompt must silently return defaults."""
        def _raise(*args, **kwargs):
            raise ConnectionError("simulated network failure")

        with mock.patch("urllib.request.urlopen", side_effect=_raise):
            with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "fake-key"}):
                result = interpret_prompt("any prompt that triggers network")

        self.assertIsInstance(result, dict)
        for key in _REQUIRED_KEYS:
            self.assertIn(key, result, f"Missing key after fallback: {key}")

    def test_overrides_replace_ai_values(self):
        """Explicit overrides must win over AI-inferred values."""
        with mock.patch("urllib.request.urlopen", _make_mock_urlopen(_GEMINI_ENVELOPE)):
            with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "fake-key"}):
                result = interpret_prompt(
                    "coastal fishing village",
                    overrides={"town_name": "Override City", "inferred_era": "medieval"},
                )

        self.assertEqual(result["town_name"], "Override City")
        self.assertEqual(result["inferred_era"], "medieval")

    def test_no_api_key(self):
        """Without a GEMINI_API_KEY, interpret_prompt must still return a valid dict."""
        env_without_key = {k: v for k, v in os.environ.items() if k != "GEMINI_API_KEY"}
        with mock.patch.dict(os.environ, env_without_key, clear=True):
            result = interpret_prompt("some prompt")

        self.assertIsInstance(result, dict)
        for key in _REQUIRED_KEYS:
            self.assertIn(key, result, f"Missing key when no API key: {key}")


# ---------------------------------------------------------------------------
# TestTerrain
# ---------------------------------------------------------------------------

class TestTerrain(unittest.TestCase):
    """Tests for terrain.generate_terrain."""

    @classmethod
    def setUpClass(cls):
        cls.result = _make_terrain(seed=0)

    def test_return_keys(self):
        required = {"heightfield", "river_splines", "water_mask",
                    "named_feature_positions", "sea_level"}
        self.assertEqual(required, required & set(self.result.keys()))

    def test_heightfield_shape_and_dtype(self):
        hf = self.result["heightfield"]
        self.assertEqual(hf.shape, (128, 128))
        self.assertIn(hf.dtype, (np.float32, np.float64))
        self.assertGreaterEqual(float(hf.min()), 0.0)
        self.assertLessEqual(float(hf.max()), 1.0)

    def test_deterministic_with_seed(self):
        result_a = _make_terrain(seed=42)
        result_b = _make_terrain(seed=42)
        self.assertTrue(np.array_equal(result_a["heightfield"],
                                       result_b["heightfield"]))

    def test_different_seed_different_result(self):
        result_a = _make_terrain(seed=1)
        result_b = _make_terrain(seed=2)
        self.assertFalse(np.array_equal(result_a["heightfield"],
                                        result_b["heightfield"]))

    def test_coastal_landform_has_water(self):
        coastal_params = {**_SMALL_PARAMS,
                          "landform_type": "coastal",
                          "water_features": ["coast"]}
        result = generate_terrain(coastal_params, seed=0)
        water_mask = result["water_mask"]
        self.assertTrue(water_mask.any(),
                        "Coastal terrain should have at least some water cells")


# ---------------------------------------------------------------------------
# TestCompiler
# ---------------------------------------------------------------------------

class TestCompiler(unittest.TestCase):
    """Tests for compiler.compile_assets."""

    @classmethod
    def setUpClass(cls):
        cls.manifest = _make_manifest(population=5000, seed=0)

    def test_basic_manifest(self):
        self.assertIn("buildings", self.manifest)
        buildings = self.manifest["buildings"]
        self.assertIsInstance(buildings, list)
        self.assertGreater(len(buildings), 0)
        for b in buildings:
            self.assertIn("id", b)
            self.assertIn("zone", b)
            self.assertIn("width", b)
            self.assertIn("height", b)

    def test_all_ids_unique(self):
        ids = [b["id"] for b in self.manifest["buildings"]]
        self.assertEqual(len(ids), len(set(ids)),
                         "All building IDs must be unique")
        for bid in ids:
            self.assertIsInstance(bid, int)

    def test_zone_distribution_respects_home_ratio(self):
        """home_ratio=0.8 should yield more residential_sf than commercial."""
        manifest = compile_assets(5000, 0.8, 0.4, _SMALL_PARAMS, seed=0)
        counts = manifest["counts"]
        residential_total = counts["residential_sf"] + counts["residential_apt"]
        commercial_total = counts["commercial_small"] + counts["commercial_large"]
        self.assertGreater(residential_total, commercial_total,
                           "High home_ratio should produce more residential than commercial")

    def test_deterministic(self):
        m1 = compile_assets(5000, 0.6, 0.4, _SMALL_PARAMS, seed=99)
        m2 = compile_assets(5000, 0.6, 0.4, _SMALL_PARAMS, seed=99)
        ids1 = [b["id"] for b in m1["buildings"]]
        ids2 = [b["id"] for b in m2["buildings"]]
        self.assertEqual(ids1, ids2)
        zones1 = [b["zone"] for b in m1["buildings"]]
        zones2 = [b["zone"] for b in m2["buildings"]]
        self.assertEqual(zones1, zones2)


# ---------------------------------------------------------------------------
# TestUrban
# ---------------------------------------------------------------------------

class TestUrban(unittest.TestCase):
    """Tests for urban.generate_urban."""

    @classmethod
    def setUpClass(cls):
        cls.terrain = _make_terrain(seed=42)
        cls.manifest = _make_manifest(population=1000, seed=42)
        cls.urban = _make_urban(cls.terrain, cls.manifest, seed=42)

    def test_basic_urban_keys(self):
        self.assertIn("roads", self.urban)
        self.assertIn("districts", self.urban)
        self.assertIn("placed_buildings", self.urban)

    def test_placed_building_coords(self):
        placed = self.urban["placed_buildings"]
        self.assertGreater(len(placed), 0, "Should have placed at least one building")
        for b in placed:
            for key in ("x", "y", "width", "height", "angle"):
                self.assertIn(key, b, f"Building missing key: {key}")
            self.assertGreaterEqual(b["x"], 0)
            self.assertLessEqual(b["x"], 1024)
            self.assertGreaterEqual(b["y"], 0)
            self.assertLessEqual(b["y"], 1024)

    def test_roads_non_empty(self):
        roads = self.urban["roads"]
        self.assertGreater(len(roads), 0, "Should generate at least one road")
        for road in roads:
            self.assertIn("type", road)
            self.assertIn("points", road)
            self.assertIsInstance(road["points"], list)
            self.assertGreater(len(road["points"]), 0)


# ---------------------------------------------------------------------------
# TestEnrich
# ---------------------------------------------------------------------------

_SYNTHETIC_BUILDINGS = [
    {"id": 1, "x": 100.0, "y": 200.0, "width": 15.0, "height": 12.0,
     "zone_type": "residential", "subtype": "bungalow"},
    {"id": 2, "x": 400.0, "y": 300.0, "width": 20.0, "height": 18.0,
     "zone_type": "commercial", "subtype": "shop"},
    {"id": 3, "x": 700.0, "y": 500.0, "width": 40.0, "height": 30.0,
     "zone_type": "industrial", "subtype": "warehouse"},
]

_SYNTHETIC_ROADS = [
    {"type": "arterial",
     "points": [[0.0, 200.0], [1024.0, 200.0]],
     "width": 14.0,
     "name": "Main Street"},
    {"type": "collector",
     "points": [[400.0, 0.0], [400.0, 1024.0]],
     "width": 8.0},
]


class TestEnrich(unittest.TestCase):
    """Tests for enrich.enrich_structures and apply_enrichment."""

    @classmethod
    def setUpClass(cls):
        cls.buildings = deepcopy(_SYNTHETIC_BUILDINGS)
        cls.enrichment = enrich_structures(
            cls.buildings,
            _SYNTHETIC_ROADS,
            {},
            _SMALL_PARAMS,
            seed=0,
            gemini_key=None,
        )

    def test_enrich_basic_keys(self):
        self.assertEqual(len(self.enrichment), len(_SYNTHETIC_BUILDINGS))
        required = {"name", "address", "occupancy", "jobs", "tags"}
        for e in self.enrichment:
            for key in required:
                self.assertIn(key, e, f"Enrichment missing key: {key}")

    def test_apply_enrichment(self):
        buildings = deepcopy(_SYNTHETIC_BUILDINGS)
        # run enrich_structures separately so we have fresh data
        enrichment = enrich_structures(
            buildings, _SYNTHETIC_ROADS, {}, _SMALL_PARAMS, seed=0, gemini_key=None
        )
        result = apply_enrichment(buildings, enrichment)
        for b in result:
            self.assertIn("name", b,
                          f"Building {b.get('id')} missing 'name' after apply_enrichment")

    def test_no_gemini_key_still_works(self):
        """gemini_key=None should produce procedural enrichment without error."""
        buildings = deepcopy(_SYNTHETIC_BUILDINGS)
        enrichment = enrich_structures(
            buildings, _SYNTHETIC_ROADS, {}, _SMALL_PARAMS, seed=1, gemini_key=None
        )
        self.assertEqual(len(enrichment), len(buildings))
        for e in enrichment:
            self.assertIsInstance(e.get("name"), str)
            self.assertGreater(len(e.get("name", "")), 0)


# ---------------------------------------------------------------------------
# TestDB
# ---------------------------------------------------------------------------

def _make_mock_connection():
    """Build a fully-mocked DB connection with cursor, execute, executemany."""
    mock_cursor = mock.MagicMock()
    mock_cursor.rowcount = 1
    mock_cursor.__enter__ = lambda s: mock_cursor
    mock_cursor.__exit__ = mock.MagicMock(return_value=False)

    mock_conn = mock.MagicMock()
    mock_conn.cursor.return_value = mock_cursor
    return mock_conn, mock_cursor


class TestDB(unittest.TestCase):
    """Tests for db module (mocked PostgreSQL)."""

    def test_schema_sql_exists(self):
        schema_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   "schema.sql")
        self.assertTrue(os.path.isfile(schema_path),
                        "schema.sql must exist alongside db.py")
        with open(schema_path, encoding="utf-8") as fh:
            content = fh.read().lower()
        self.assertIn("create", content)
        self.assertIn("postgis", content)
        self.assertIn("structures", content)

    def test_save_town_mocked(self):
        """save_town should call executemany/execute with WKT POLYGON strings."""
        mock_conn, mock_cursor = _make_mock_connection()

        terrain_data = {
            "heightfield_summary": {},
            "sea_level": 0.3,
        }
        # Minimal urban dict with two placed buildings
        urban_data = {
            "placed_buildings": [
                {"id": 1, "x": 100.0, "y": 200.0,
                 "width": 15.0, "height": 12.0, "angle": 0.0,
                 "zone_type": "residential"},
                {"id": 2, "x": 300.0, "y": 400.0,
                 "width": 20.0, "height": 18.0, "angle": 30.0,
                 "zone_type": "commercial"},
            ],
            "districts": [],
            "roads": [],
        }

        db.save_town(
            mock_conn,
            town_id="test-town-uuid-0001",
            name="Test Town",
            seed=42,
            params=_SMALL_PARAMS,
            terrain=terrain_data,
            urban=urban_data,
        )

        # commit must be called
        mock_conn.commit.assert_called()

        # Gather all execute / executemany calls
        all_calls = (
            mock_cursor.execute.call_args_list +
            mock_cursor.executemany.call_args_list
        )
        # At least one call should reference POLYGON in its arguments
        all_sql_args = " ".join(
            str(arg)
            for call in all_calls
            for arg in call.args + (call.kwargs.get("args") or ())
        )
        self.assertIn("POLYGON", all_sql_args,
                      "WKT POLYGON strings should appear in DB execute calls")

    def test_sync_edits_mocked(self):
        """sync_edits should call execute with an UPDATE SQL statement."""
        mock_conn, mock_cursor = _make_mock_connection()

        edits = [{"building_id": 1, "metadata": {"name": "Test"}}]
        db.sync_edits(mock_conn, town_id="test-town-uuid-0001", edits=edits)

        # At least one execute call should contain UPDATE
        update_found = any(
            "UPDATE" in str(call.args[0]).upper()
            for call in mock_cursor.execute.call_args_list
        )
        self.assertTrue(update_found,
                        "sync_edits should issue an UPDATE SQL statement")
        mock_conn.commit.assert_called()


# ---------------------------------------------------------------------------
# TestBundler
# ---------------------------------------------------------------------------

class _ScriptTagCollector(HTMLParser):
    """Minimal HTML parser that collects <script> tags and their content."""

    def __init__(self):
        super().__init__()
        self.scripts: list[dict] = []
        self._in_script = False
        self._current_attrs: dict = {}
        self._buf = io.StringIO()

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "script":
            self._in_script = True
            self._current_attrs = dict(attrs)
            self._buf = io.StringIO()

    def handle_endtag(self, tag):
        if tag.lower() == "script" and self._in_script:
            self._in_script = False
            self.scripts.append({
                "attrs": self._current_attrs,
                "content": self._buf.getvalue(),
            })

    def handle_data(self, data):
        if self._in_script:
            self._buf.write(data)


class TestBundler(unittest.TestCase):
    """Tests for bundler.bundle — full pipeline integration."""

    @classmethod
    def setUpClass(cls):
        """Generate a small town and bundle it once for all bundler tests."""
        cls.terrain = generate_terrain(_SMALL_PARAMS, seed=42)
        cls.manifest = compile_assets(500, 0.6, 0.4, _SMALL_PARAMS, seed=42)
        cls.urban = generate_urban(cls.terrain, cls.manifest, _SMALL_PARAMS, seed=42)

        # Build enrichment list so building_meta is populated
        placed_copy = deepcopy(cls.urban["placed_buildings"])
        cls.enrichment = enrich_structures(
            placed_copy,
            cls.urban["roads"],
            cls.manifest,
            _SMALL_PARAMS,
            seed=42,
            gemini_key=None,
        )

        cls._tmpfile = tempfile.NamedTemporaryFile(
            suffix=".html", delete=False, mode="w", encoding="utf-8"
        )
        cls._tmpfile.close()
        cls._output_path = cls._tmpfile.name

        cls._town_id = "550e8400-e29b-41d4-a716-446655440000"
        cls._town_name = "Port Aurelia"
        bundler.bundle(
            cls.terrain,
            cls.urban,
            cls.manifest,
            enrichment=cls.enrichment,
            api_endpoint=None,
            output_path=cls._output_path,
            town_id=cls._town_id,
            town_name=cls._town_name,
        )
        with open(cls._output_path, encoding="utf-8") as fh:
            cls._html = fh.read()

    @classmethod
    def tearDownClass(cls):
        try:
            os.unlink(cls._output_path)
        except OSError:
            pass

    def test_bundle_embeds_town_id_and_name(self):
        data = self._get_town_data_json()
        self.assertEqual(data.get("town_id"), self._town_id)
        self.assertEqual(data.get("town_name"), self._town_name)
        self.assertIn("town_id: town.town_id", self._html)
        self.assertNotIn("town_id: town.town_name", self._html)

    def test_bundle_rejects_blank_town_name(self):
        with self.assertRaises(ValueError):
            bundler.bundle(
                self.terrain,
                self.urban,
                self.manifest,
                output_path=self._output_path,
                town_id=self._town_id,
                town_name="   ",
            )

    def test_bundle_creates_file(self):
        self.assertTrue(os.path.isfile(self._output_path))
        self.assertGreater(os.path.getsize(self._output_path), 10_000,
                           "Bundle HTML should be > 10 kB")

    def test_html_structure(self):
        html = self._html.lower()
        self.assertIn("<html", html)
        self.assertIn("town-data", html)
        self.assertIn("heightfield-data", html)
        # At least two of: webgl, canvas, svg
        found = sum([
            "webgl" in html,
            "canvas" in html,
            "svg" in html,
        ])
        self.assertGreaterEqual(found, 2,
                                "HTML should reference at least 2 of: WebGL, canvas, svg")

    def _get_town_data_json(self) -> dict:
        """Extract the JSON from <script type="application/json" id="town-data">."""
        # Use regex for reliability
        m = re.search(
            r'<script[^>]+id=["\']town-data["\'][^>]*>(.*?)</script>',
            self._html,
            re.DOTALL | re.IGNORECASE,
        )
        if m is None:
            # Try alternate attribute order
            m = re.search(
                r'<script[^>]+type=["\']application/json["\'][^>]+id=["\']town-data["\'][^>]*>(.*?)</script>',
                self._html,
                re.DOTALL | re.IGNORECASE,
            )
        self.assertIsNotNone(m, "Could not find <script id='town-data'> in HTML")
        return json.loads(m.group(1))

    def test_embedded_json_valid(self):
        data = self._get_town_data_json()
        self.assertIn("buildings", data,
                      "town-data JSON must contain 'buildings' key")
        self.assertIn("building_meta", data,
                      "town-data JSON must contain 'building_meta' key")

    def test_all_building_ids_in_meta(self):
        data = self._get_town_data_json()
        building_ids = {str(row[0]) for row in data["buildings"]}
        meta_ids = set(data["building_meta"].keys())
        missing = building_ids - meta_ids
        self.assertEqual(len(missing), 0,
                         f"Building IDs missing from building_meta: {missing}")

    def test_works_offline(self):
        """HTML must not reference any external CDN URLs in src/href attributes."""
        external_patterns = [
            "cdn.",
            "googleapis.com",
            "unpkg.com",
            "jsdelivr",
            "cloudflare",
            "bootstrapcdn",
            "ajax.aspnetcdn",
        ]
        # Scan for src= and href= attributes
        src_href_values = re.findall(
            r'(?:src|href)\s*=\s*["\']([^"\']+)["\']',
            self._html,
            re.IGNORECASE,
        )
        for value in src_href_values:
            for pat in external_patterns:
                self.assertNotIn(
                    pat, value.lower(),
                    f"External URL found in HTML attribute: {value!r}",
                )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    unittest.main(verbosity=2)
