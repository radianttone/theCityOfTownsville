"""
prompt_ai.py — Gemini Parameter Interpreter for the Procedural Town Generator

Calls the Google AI Studio / Gemini generateContent REST endpoint via
urllib.request (zero third-party dependencies) to translate a natural-language
prompt into structured geographic and urban-character parameters.

Usage:
    from prompt_ai import interpret_prompt, DEFAULT_PARAMS
    params = interpret_prompt("coastal fishing village", overrides={"inferred_era": "colonial"})

    # Quick CLI test:
    python prompt_ai.py "coastal fishing village"
"""

from __future__ import annotations

import json
import logging
import os
import sys
import urllib.error
import urllib.request
from copy import deepcopy
from typing import Any

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Gemini REST configuration
# ---------------------------------------------------------------------------

_GEMINI_API_BASE = "https://generativelanguage.googleapis.com"
_GEMINI_MODEL = "gemini-2.0-flash"
_GENERATE_CONTENT_PATH = (
    "/v1beta/models/{model}:generateContent?key={api_key}"
)
_REQUEST_TIMEOUT_SECONDS = 20

# ---------------------------------------------------------------------------
# Module-level defaults
# ---------------------------------------------------------------------------

DEFAULT_PARAMS: dict[str, Any] = {
    # Geography
    "landform_type": "plains",          # plains | coastal | hills | mountains | valley | plateau | island
    "relief_intensity": 0.3,            # 0.0 (flat) – 1.0 (extreme relief)
    "ridge_orientation_deg": 0,         # 0–360 degrees (compass bearing of primary ridge axis)
    "water_features": [],               # e.g. ["river", "lake", "bay", "ocean"]
    "named_features": [],               # e.g. ["Redstone Ridge", "Silver Creek"]
    # Town character
    "inferred_era": "modern",           # ancient | medieval | colonial | industrial | modern | futuristic
    "inferred_grid_regularity": 0.6,    # 0.0 (organic) – 1.0 (strict grid)
    "inferred_density": 0.5,            # 0.0 (sparse) – 1.0 (dense urban)
    "inferred_green_space": 0.3,        # 0.0 (none) – 1.0 (mostly parks/nature)
    "inferred_industry_type": "mixed",  # none | light | heavy | tech | maritime | agricultural | mixed
    "town_name": "Unnamed Town",
    "district_names": [],               # list of district label strings
}

# ---------------------------------------------------------------------------
# Gemini responseSchema — full structured output specification
# ---------------------------------------------------------------------------

_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "landform_type": {
            "type": "STRING",
            "description": (
                "Primary landform category. One of: plains, coastal, hills, "
                "mountains, valley, plateau, island."
            ),
            "enum": ["plains", "coastal", "hills", "mountains", "valley", "plateau", "island"],
        },
        "relief_intensity": {
            "type": "NUMBER",
            "description": (
                "Terrain relief intensity from 0.0 (completely flat) to "
                "1.0 (extreme mountains / cliffs)."
            ),
        },
        "ridge_orientation_deg": {
            "type": "INTEGER",
            "description": (
                "Compass bearing (0–360) of the primary ridge or escarpment axis. "
                "0 = north-south ridges, 90 = east-west ridges."
            ),
        },
        "water_features": {
            "type": "ARRAY",
            "description": "List of water body types present. e.g. river, lake, bay, ocean, creek, pond.",
            "items": {"type": "STRING"},
        },
        "named_features": {
            "type": "ARRAY",
            "description": (
                "Evocative proper names for geographic features, e.g. 'Silver Creek', "
                "'Redstone Ridge', 'Blackwood Forest'. 2–5 names preferred."
            ),
            "items": {"type": "STRING"},
        },
        "inferred_era": {
            "type": "STRING",
            "description": "Historical / stylistic era that best matches the prompt.",
            "enum": ["ancient", "medieval", "colonial", "industrial", "modern", "futuristic"],
        },
        "inferred_grid_regularity": {
            "type": "NUMBER",
            "description": (
                "Road grid regularity from 0.0 (fully organic, winding streets) "
                "to 1.0 (strict rectangular Manhattan grid)."
            ),
        },
        "inferred_density": {
            "type": "NUMBER",
            "description": (
                "Urban density from 0.0 (very sparse / rural) to 1.0 (dense downtown core)."
            ),
        },
        "inferred_green_space": {
            "type": "NUMBER",
            "description": (
                "Proportion of land dedicated to parks, forests, or open green space, "
                "from 0.0 (none) to 1.0 (nearly all green)."
            ),
        },
        "inferred_industry_type": {
            "type": "STRING",
            "description": "Dominant industry or economic type of the town.",
            "enum": ["none", "light", "heavy", "tech", "maritime", "agricultural", "mixed"],
        },
        "town_name": {
            "type": "STRING",
            "description": "A plausible, evocative proper name for the town.",
        },
        "district_names": {
            "type": "ARRAY",
            "description": (
                "Evocative names for 3–6 distinct districts or neighbourhoods, "
                "e.g. 'Harbour Quarter', 'Old Market', 'The Pines'."
            ),
            "items": {"type": "STRING"},
        },
    },
    "required": [
        "landform_type",
        "relief_intensity",
        "ridge_orientation_deg",
        "water_features",
        "named_features",
        "inferred_era",
        "inferred_grid_regularity",
        "inferred_density",
        "inferred_green_space",
        "inferred_industry_type",
        "town_name",
        "district_names",
    ],
}

# ---------------------------------------------------------------------------
# System instruction sent alongside the user prompt
# ---------------------------------------------------------------------------

_SYSTEM_INSTRUCTION = (
    "You are a geographic and urban-planning expert assisting a procedural map "
    "generator. Given a short natural-language description of a town or location, "
    "extract structured parameters covering terrain type, relief intensity, water "
    "features, historical era, street-grid regularity, urban density, green-space "
    "ratio, and dominant industry. Invent plausible proper names for geographic "
    "features, districts, and the town itself when not explicitly provided. "
    "Return only valid JSON that matches the requested schema — no prose, no "
    "markdown fences, no extra keys."
)

# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _clamp(value: float, lo: float, hi: float) -> float:
    """Return value clamped to [lo, hi]."""
    return max(lo, min(hi, value))


def _coerce_response(raw: dict[str, Any]) -> dict[str, Any]:
    """
    Validate / coerce a parsed Gemini JSON response into the canonical shape.
    Any key already present in DEFAULT_PARAMS but missing from raw is filled
    with its default.  Numeric bounds are enforced.
    """
    result = deepcopy(DEFAULT_PARAMS)

    # --- Geography ---
    if isinstance(raw.get("landform_type"), str):
        result["landform_type"] = raw["landform_type"].lower()

    if isinstance(raw.get("relief_intensity"), (int, float)):
        result["relief_intensity"] = _clamp(float(raw["relief_intensity"]), 0.0, 1.0)

    if isinstance(raw.get("ridge_orientation_deg"), (int, float)):
        result["ridge_orientation_deg"] = int(raw["ridge_orientation_deg"]) % 360

    if isinstance(raw.get("water_features"), list):
        result["water_features"] = [str(f) for f in raw["water_features"]]

    if isinstance(raw.get("named_features"), list):
        result["named_features"] = [str(f) for f in raw["named_features"]]

    # --- Town character ---
    if isinstance(raw.get("inferred_era"), str):
        result["inferred_era"] = raw["inferred_era"].lower()

    if isinstance(raw.get("inferred_grid_regularity"), (int, float)):
        result["inferred_grid_regularity"] = _clamp(
            float(raw["inferred_grid_regularity"]), 0.0, 1.0
        )

    if isinstance(raw.get("inferred_density"), (int, float)):
        result["inferred_density"] = _clamp(float(raw["inferred_density"]), 0.0, 1.0)

    if isinstance(raw.get("inferred_green_space"), (int, float)):
        result["inferred_green_space"] = _clamp(
            float(raw["inferred_green_space"]), 0.0, 1.0
        )

    if isinstance(raw.get("inferred_industry_type"), str):
        result["inferred_industry_type"] = raw["inferred_industry_type"].lower()

    if isinstance(raw.get("town_name"), str) and raw["town_name"].strip():
        result["town_name"] = raw["town_name"].strip()

    if isinstance(raw.get("district_names"), list):
        result["district_names"] = [str(d) for d in raw["district_names"]]

    return result


def _build_request_body(prompt_text: str) -> bytes:
    """Serialize the generateContent request payload to UTF-8 JSON bytes."""
    payload = {
        "system_instruction": {
            "parts": [{"text": _SYSTEM_INSTRUCTION}]
        },
        "contents": [
            {
                "role": "user",
                "parts": [
                    {
                        "text": (
                            f"Describe the geographic and urban-planning parameters "
                            f"for a town matching this description:\n\n{prompt_text}"
                        )
                    }
                ],
            }
        ],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseSchema": _RESPONSE_SCHEMA,
            "temperature": 0.7,
            "topP": 0.9,
            "maxOutputTokens": 1024,
        },
    }
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _call_gemini(prompt_text: str, api_key: str) -> dict[str, Any]:
    """
    Call the Gemini generateContent REST endpoint and return the parsed
    JSON object extracted from the first candidate's text part.

    Raises:
        RuntimeError: on HTTP errors, timeout, or unexpected response shape.
        json.JSONDecodeError: if the model returns malformed JSON.
    """
    url = (_GEMINI_API_BASE + _GENERATE_CONTENT_PATH).format(
        model=_GEMINI_MODEL,
        api_key=api_key,
    )
    body = _build_request_body(prompt_text)
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=_REQUEST_TIMEOUT_SECONDS) as resp:
            raw_bytes = resp.read()
    except urllib.error.HTTPError as exc:
        body_snippet = exc.read(512).decode("utf-8", errors="replace")
        raise RuntimeError(
            f"Gemini API HTTP {exc.code}: {exc.reason} — {body_snippet}"
        ) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Gemini API network error: {exc.reason}") from exc

    outer = json.loads(raw_bytes.decode("utf-8"))

    # Traverse: candidates[0].content.parts[0].text
    try:
        candidates = outer["candidates"]
        if not candidates:
            raise RuntimeError("Gemini returned an empty candidates list.")
        text_part = candidates[0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError(
            f"Unexpected Gemini response shape: {list(outer.keys())}"
        ) from exc

    # The model was asked for responseMimeType=application/json, so text_part
    # should be pure JSON.  Parse and return.
    return json.loads(text_part)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def interpret_prompt(
    prompt_text: str,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Translate *prompt_text* into a structured parameter dict via the Gemini API.

    Parameters
    ----------
    prompt_text:
        Natural-language description of the town / terrain, e.g.
        "a medieval coastal fishing village on a rocky peninsula".
    overrides:
        Optional dict whose keys overwrite any AI-inferred value.  Explicit
        CLI flags should be passed here.  ``None`` is treated as ``{}``.

    Returns
    -------
    dict
        Always returns a fully-populated dict with every key from
        ``DEFAULT_PARAMS``.  Falls back to defaults silently if the API key
        is absent, blank, or any exception occurs during the network call.
    """
    if overrides is None:
        overrides = {}

    api_key: str = os.environ.get("GEMINI_API_KEY", "").strip()

    params: dict[str, Any]

    if not api_key:
        logger.warning(
            "GEMINI_API_KEY is not set or empty — returning default parameters."
        )
        params = deepcopy(DEFAULT_PARAMS)
    elif not prompt_text or not prompt_text.strip():
        logger.info("Empty prompt supplied — returning default parameters.")
        params = deepcopy(DEFAULT_PARAMS)
    else:
        try:
            raw = _call_gemini(prompt_text.strip(), api_key)
            params = _coerce_response(raw)
            logger.info(
                "Gemini successfully inferred parameters for prompt: %r",
                prompt_text[:80],
            )
        except Exception as exc:  # pylint: disable=broad-except
            logger.warning(
                "Gemini call failed (%s: %s) — falling back to defaults.",
                type(exc).__name__,
                exc,
            )
            params = deepcopy(DEFAULT_PARAMS)

    # Apply explicit overrides on top of whatever we got.
    for key, value in overrides.items():
        if key in params:
            params[key] = value
        else:
            logger.debug("Override key %r not in DEFAULT_PARAMS — storing anyway.", key)
            params[key] = value

    return params


# ---------------------------------------------------------------------------
# __main__ — quick CLI smoke test
# ---------------------------------------------------------------------------

def _main() -> None:
    """Quick command-line test: python prompt_ai.py "coastal fishing village"."""
    import argparse

    logging.basicConfig(
        level=logging.INFO,
        format="%(levelname)s  %(name)s  %(message)s",
        stream=sys.stderr,
    )

    parser = argparse.ArgumentParser(
        description=(
            "Gemini prompt interpreter — translates a natural-language town "
            "description into structured generation parameters."
        )
    )
    parser.add_argument(
        "prompt",
        nargs="?",
        default="",
        help="Natural-language description of the town / terrain.",
    )
    parser.add_argument(
        "--override",
        metavar="KEY=VALUE",
        action="append",
        default=[],
        help=(
            "Override a specific parameter, e.g. --override inferred_era=medieval. "
            "May be supplied multiple times."
        ),
    )
    parser.add_argument(
        "--pretty",
        action="store_true",
        default=True,
        help="Pretty-print the JSON output (default: true).",
    )
    args = parser.parse_args()

    # Parse KEY=VALUE override pairs.
    overrides: dict[str, Any] = {}
    for pair in args.override:
        if "=" not in pair:
            parser.error(f"Invalid --override format (expected KEY=VALUE): {pair!r}")
        k, _, v = pair.partition("=")
        # Attempt numeric coercion so floats/ints round-trip correctly.
        try:
            overrides[k.strip()] = json.loads(v.strip())
        except json.JSONDecodeError:
            overrides[k.strip()] = v.strip()

    result = interpret_prompt(args.prompt, overrides=overrides)

    indent = 2 if args.pretty else None
    print(json.dumps(result, indent=indent, ensure_ascii=False))


if __name__ == "__main__":
    _main()
