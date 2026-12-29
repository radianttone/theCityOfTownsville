# SAVE_STRUCTURE.PHP(1) — Town Map Generator API & Relocation Manual

## NAME

**save_structure.php** — HTTP POST endpoint for updating a single building's metadata in the Town Map Generator PostgreSQL database

---

## SYNOPSIS

```http
POST /api/save_structure.php HTTP/1.1
Content-Type: application/json

{
  "town_id": "550e8400-e29b-41d4-a716-446655440000",
  "building_id": 42,
  "metadata": {
    "name": "Harbor Bakery",
    "occupancy": 6,
    "jobs": 4,
    "notes": "Fresh sourdough every morning",
    "tags": {
      "subtype": "bakery",
      "era": "colonial"
    }
  }
}
```

---

## DESCRIPTION

`web/api/save_structure.php` is **not** a town-generation endpoint. It is a persistence endpoint used by the interactive in-map inspector drawer inside a generated `town_map.html` file (when served over `http://` or `https://` and generated with `--api-endpoint /api/save_structure.php`).

When a user clicks a building in the generated map, edits its metadata, and clicks **Save to DB**, the browser sends a `POST` request with a JSON payload to `save_structure.php`. The script validates the payload, connects to PostgreSQL via PDO using environment variables, and executes a parameterized `UPDATE` on the `structures` table (`schema.sql`).

For **generating new towns** via the web, see the multi-user PHP endpoints in [`web/api/`](./api/) (`generate.php`, `auth.php`, `towns.php`, `download.php`), [`web/index.html`](./index.html), and [`web/downloads.html`](./downloads.html).

---

## REQUEST SPECIFICATION

### Method & Headers

| Item | Requirement |
|------|-------------|
| **HTTP Method** | `POST` (any other method returns `405 Method Not Allowed`) |
| **Content-Type** | `application/json` |
| **Body** | Raw JSON object |

### JSON Payload Fields

| Field | Type | Required | Validation Rule | Description |
|-------|------|----------|-----------------|-------------|
| `town_id` | `string` | Yes | Must match UUID regex `^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$` (case-insensitive) | UUID of the town in the `towns` / `structures` tables |
| `building_id` | `integer` | Yes | Must be a JSON integer (`is_int($buildingId)` in PHP; strings like `"42"` are rejected) | Numeric ID of the building (`structures.building_id`) |
| `metadata` | `object` or `array` | Yes | Must be non-null JSON object or array | Arbitrary JSONB metadata stored in `structures.metadata` |

### Typical `metadata` Object (from `bundler.py`)

When sent by the generated `town_map.html` inspector (`collectEdits()`), `metadata` has this structure:

```json
{
  "name": "string",
  "occupancy": 0,
  "jobs": 0,
  "notes": "string",
  "tags": {
    "key": "value"
  }
}
```

> [!WARNING]
> **Known bug in `bundler.py` (line 1387):**
> `bundler.py` currently builds the `save_structure.php` payload with `town_id: town.town_name`, where `town.town_name` is hardcoded to `"Generated Town"` (line 154). Because `"Generated Town"` is not a valid UUID, `save_structure.php` will reject it with `400 town_id must be a valid UUID` unless `town.town_name` (or a dedicated `town_id` field) is set to the town's UUID.

---

## RESPONSE SPECIFICATION

All responses have `Content-Type: application/json`.

### Success (`200 OK`)

```json
{
  "ok": true,
  "building_id": 42
}
```

### Error Responses

| HTTP Status | JSON Body | Cause |
|-------------|-----------|-------|
| `400 Bad Request` | `{"ok": false, "error": "invalid JSON body"}` | Request body is not valid JSON or not a JSON object/array |
| `400 Bad Request` | `{"ok": false, "error": "town_id must be a valid UUID"}` | `town_id` missing or fails UUID regex |
| `400 Bad Request` | `{"ok": false, "error": "building_id must be an integer"}` | `building_id` missing or not an integer |
| `400 Bad Request` | `{"ok": false, "error": "metadata must be an array or object"}` | `metadata` missing or scalar |
| `404 Not Found` | `{"ok": false, "error": "building not found"}` | No row in `structures` matched `(town_id, building_id)` |
| `405 Method Not Allowed` | `{"ok": false, "error": "method not allowed"}` | Request used `GET`, `PUT`, `DELETE`, etc. |
| `500 Internal Server Error` | `{"ok": false, "error": "server configuration error"}` | `TOWN_DB_DSN` or `TOWN_DB_USER` environment variable is unset |
| `500 Internal Server Error` | `{"ok": false, "error": "db error"}` | PostgreSQL PDO exception (real message logged server-side via `error_log`) |

---

## ENVIRONMENT VARIABLES (`save_structure.php`)

Set these in your PHP-FPM pool config (e.g. `/etc/php/*/fpm/pool.d/www.conf`):

| Variable | Required | Example | Description |
|----------|----------|---------|-------------|
| `TOWN_DB_DSN` | Yes | `pgsql:host=localhost;dbname=towns` | PDO PostgreSQL DSN |
| `TOWN_DB_USER` | Yes | `towns_app` | PostgreSQL username |
| `TOWN_DB_PASS` | No (if trust/peer) | `s3cr3t` | PostgreSQL password |

---

## EXAMPLES

### 1. Send a building update with `curl`

First, ensure the town exists in PostgreSQL (created via `cli.py generate --db-url ... --town-id 550e8400-e29b-41d4-a716-446655440000`). Then:

```bash
curl -i -X POST https://example.com/api/save_structure.php \
  -H "Content-Type: application/json" \
  -d '{
    "town_id": "550e8400-e29b-41d4-a716-446655440000",
    "building_id": 1,
    "metadata": {
      "name": "Old Stone Mill",
      "occupancy": 0,
      "jobs": 12,
      "notes": "Waterwheel restored in 1892",
      "tags": {
        "historic": "true",
        "material": "granite"
      }
    }
  }'
```

### 2. Send an update from browser JavaScript

```javascript
const response = await fetch('/api/save_structure.php', {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({
    town_id: '550e8400-e29b-41d4-a716-446655440000',
    building_id: 1,
    metadata: {
      name: 'Old Stone Mill',
      occupancy: 0,
      jobs: 12,
      notes: 'Waterwheel restored in 1892',
      tags: { historic: 'true' }
    }
  })
});
const result = await response.json();
```

---

## MOVING PYTHON FILES TO AN ARBITRARY FOLDER OUTSIDE WEBROOT

If you move the Python generator files (`cli.py`, `prompt_ai.py`, `terrain.py`, `compiler.py`, `urban.py`, `enrich.py`, `bundler.py`, `db.py`, `schema.sql`) into an arbitrary directory outside the webroot (for example `/opt/mapgen/`), here are all locations to keep in mind:

1. **`db.py` (line 57):**
   ```python
   schema_path = pathlib.Path(__file__).with_name("schema.sql")
   ```
   `schema.sql` **must** be moved into the same folder as `db.py` (e.g. `/opt/mapgen/schema.sql`), or line 57 of `db.py` must be updated to point to `schema.sql`'s new location.

2. **`cli.py` (lines 61–66, 122, 145, 179–180, 195, 263, 301):**
   `cli.py` imports `prompt_ai`, `terrain`, `compiler`, `urban`, `bundler`, `enrich`, and `db` as top-level sibling modules.
   - When invoked directly as `python3 /opt/mapgen/cli.py ...`, Python automatically adds `/opt/mapgen` to `sys.path[0]`, so all sibling imports work with **zero changes**.
   - If another script imports `cli` or any module from outside `/opt/mapgen`, set `PYTHONPATH=/opt/mapgen` or `sys.path.insert(0, "/opt/mapgen")`.

3. **`tests.py` (lines 26 and 389):**
   Uses `os.path.dirname(os.path.abspath(__file__))` for both `sys.path` and `schema.sql`, so keeping `tests.py` alongside the Python modules works automatically.

4. **`web/api/_bootstrap.php` (multi-user PHP backend):**
   Uses PHP-FPM environment variables so the Python generator and generated HTML files can live outside the webroot:
   ```ini
   ; /etc/php/*/fpm/pool.d/www.conf
   env[MAPGEN_DIR]         = /opt/mapgen
   env[MAPGEN_PYTHON]      = /usr/bin/python3
   env[MAPGEN_STORAGE_DIR] = /var/lib/mapgen/towns
   env[TOWN_DB_DSN]        = pgsql:host=localhost;dbname=towns
   env[TOWN_DB_USER]       = towns_app
   env[TOWN_DB_PASS]       = s3cr3t
   ```

5. **`web/nginx-town.conf.example` & `web/README.md`:**
   Update `/var/www/html` and `alias /var/www/html/web/` if your webroot differs, and update `cli.py` invocations in docs/cron/scripts to `/opt/mapgen/cli.py`.

---

## MULTI-USER PHP WEB ENDPOINTS (`web/api/`)

All multi-user web endpoints use PostgreSQL (`TOWN_DB_DSN` / `TOWN_DB_USER` / `TOWN_DB_PASS`) and PHP sessions:

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| `POST` | `/api/auth.php?action=register` | No | Create account (`{username, password}`), starts session |
| `POST` | `/api/auth.php?action=login` | No | Log in (`{username, password}`), starts session |
| `POST` | `/api/auth.php?action=logout` | Yes | Destroy session |
| `GET` | `/api/auth.php` | Yes | Return `{ok, user: {id, username}}` |
| `POST` | `/api/generate.php` | Yes | Run `MAPGEN_DIR/cli.py generate`, store town under user, return `view_url` & `download_url` |
| `GET` | `/api/towns.php` | Yes | List towns owned by the authenticated user |
| `DELETE` | `/api/towns.php?id=<uuid>` | Yes | Delete a town owned by the authenticated user |
| `GET` | `/api/download.php?id=<uuid>&mode=view` | Yes | Serve the user's generated HTML inline in the browser |
| `GET` | `/api/download.php?id=<uuid>&mode=download` | Yes | Download the user's generated HTML as an attachment |

---

## SEE ALSO

- [`cli.py`](../cli.py) — Command-line interface (`generate`, `enrich`, `sync-edits`, `export-sql`)
- [`schema.sql`](../schema.sql) — PostgreSQL + PostGIS database schema
- [`web/README.md`](./README.md) — nginx-light + PHP-FPM setup guide
- [`web/api/_bootstrap.php`](./api/_bootstrap.php) — Shared PHP configuration and session/DB helpers
