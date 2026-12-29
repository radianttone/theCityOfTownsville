"""
config.py — Central Path & URL Configuration for Town Map Generator
==================================================================
Python equivalent of web/api/_bootstrap.php.

Override any setting via environment variables (e.g. in PHP-FPM www.conf,
systemd unit, or shell) without editing code:

  MAPGEN_DIR           Folder outside/below webroot containing cli.py & modules
  MAPGEN_WEB_ROOT      Webroot folder itself (e.g. /var/www/html)
  MAPGEN_BASE_URL      Public base URL (e.g. https://example.com)
  MAPGEN_API_ENDPOINT  Override API endpoint URL embedded in generated maps
  MAPGEN_STORAGE_DIR   Folder outside webroot for per-user generated HTMLs
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# 1. Folder outside/below the webroot (Python modules, cli.py, schema.sql)
MAPGEN_DIR: Path = Path(
    os.getenv("MAPGEN_DIR") or Path(__file__).resolve().parent
).resolve()

# 2. The web folder itself (nginx/PHP document root)
WEB_ROOT: Path = Path(os.getenv("MAPGEN_WEB_ROOT") or "/var/www/html")

# 3. Public URL & API endpoint
BASE_URL: str = os.getenv("MAPGEN_BASE_URL", "").rstrip("/")
API_ENDPOINT: str | None = (
    os.getenv("MAPGEN_API_ENDPOINT")
    or (f"{BASE_URL}/api/save_structure.php" if BASE_URL else None)
)

# Derived & storage paths
SCHEMA_PATH: Path = MAPGEN_DIR / "schema.sql"
STORAGE_DIR: Path = Path(
    os.getenv("MAPGEN_STORAGE_DIR") or (MAPGEN_DIR / "web" / "data")
)

# Default CLI output: use WEB_ROOT/town_map.html when MAPGEN_WEB_ROOT is set,
# otherwise write to town_map.html in the current working directory.
DEFAULT_OUTPUT: str = (
    str(WEB_ROOT / "town_map.html")
    if os.getenv("MAPGEN_WEB_ROOT")
    else "town_map.html"
)

# Ensure sibling Python modules in MAPGEN_DIR are importable from any cwd
if str(MAPGEN_DIR) not in sys.path:
    sys.path.insert(0, str(MAPGEN_DIR))
