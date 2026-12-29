# Town Map Generator — Web Companion Setup

This directory contains the server-side companion for the procedural town generator.
The HTML output files work **entirely offline** (open in any browser), but the PHP endpoint
enables live metadata saves from the in-map editor UI.

---

## 1. Prerequisites

Install the required packages on Debian/Ubuntu:

```bash
sudo apt install nginx-light php-fpm php-pgsql
```

> [!NOTE]
> `nginx-light` is a minimal nginx build sufficient for serving static HTML and proxying to PHP-FPM.
> Replace with `nginx` if you need additional modules (e.g. GeoIP, auth_basic).

---

## 2. Database Setup

Apply the schema to your PostgreSQL instance:

```bash
psql -U postgres -d towns -f schema.sql
```

> [!IMPORTANT]
> The `structures` table uses a `jsonb` column for `metadata` and a `uuid` column for `town_id`.
> If your schema includes geometry columns (e.g. for building footprints), **PostGIS** must be
> installed first:
>
> ```sql
> CREATE EXTENSION postgis;
> ```
>
> PostGIS packages: `sudo apt install postgresql-<version>-postgis-3`

---

## 3. Environment Variables

The PHP endpoint reads credentials from environment variables — never hard-code them.

| Variable       | Example value                              | Description              |
|----------------|--------------------------------------------|--------------------------|
| `TOWN_DB_DSN`  | `pgsql:host=localhost;dbname=towns`        | PDO DSN string           |
| `TOWN_DB_USER` | `towns_app`                                | PostgreSQL username       |
| `TOWN_DB_PASS` | `s3cr3t`                                   | PostgreSQL password       |

Set them in the PHP-FPM pool configuration so they are available to the web process:

```ini
; /etc/php/*/fpm/pool.d/www.conf  — add inside the [www] section:
env[TOWN_DB_DSN]  = pgsql:host=localhost;dbname=towns
env[TOWN_DB_USER] = towns_app
env[TOWN_DB_PASS] = s3cr3t
```

Reload PHP-FPM after editing:

```bash
sudo systemctl reload php8-fpm   # adjust version suffix as needed
```

---

## 4. nginx Configuration

Copy the snippet from [`nginx-town.conf.example`](./nginx-town.conf.example) into your
existing `server {}` block, then validate and reload:

```bash
# Edit your site config
sudo nano /etc/nginx/sites-available/your-site

# Test for syntax errors
sudo nginx -t

# Apply without downtime
sudo systemctl reload nginx
```

> [!TIP]
> The PHP-FPM socket path in the config defaults to `/run/php/php8-fpm.sock`.
> Run `ls /run/php/` to find the exact filename on your system (e.g. `php8.2-fpm.sock`)
> and update `fastcgi_pass` accordingly.

---

## 5. Generating a Map

Run the CLI to generate a town and push building metadata to the database:

```bash
python cli.py generate \
  --prompt "A coastal fishing village with a market square" \
  --db-url postgresql://towns_app:s3cr3t@localhost/towns \
  --api-endpoint /api/save_structure.php \
  --output /var/www/html/town_map.html
```

The output HTML file is self-contained and can be served statically by nginx at
`http://your-host/town_map.html`.

---

## 6. Offline Use

> [!NOTE]
> **No server required.** Every generated `.html` file is fully self-contained — all
> map data, styles, and UI logic are embedded. Simply open the file in any browser.

When offline (or without the PHP endpoint configured), the in-map editor still works:

- **Export Edits** — downloads your unsaved changes as a JSON file.
- **Export SQL** — downloads an `.sql` file of `UPDATE` statements you can replay
  against the database manually later.

These buttons appear in the editor sidebar whenever the endpoint is unreachable.
