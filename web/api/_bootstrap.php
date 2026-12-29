<?php
// _bootstrap.php — Shared configuration, DB, auth, and JSON helpers for Mapgen PHP API.

declare(strict_types=1);

// ── Paths (override via PHP-FPM env[...] or server environment) ──────────────
// MAPGEN_DIR: arbitrary folder outside webroot containing cli.py & Python modules.
define('MAPGEN_DIR', rtrim(getenv('MAPGEN_DIR') ?: dirname(__DIR__, 2), '/'));
define('MAPGEN_PYTHON', getenv('MAPGEN_PYTHON') ?: 'python3');
// MAPGEN_STORAGE_DIR: folder outside webroot where per-user generated HTMLs are saved.
define('MAPGEN_STORAGE_DIR', rtrim(getenv('MAPGEN_STORAGE_DIR') ?: (sys_get_temp_dir() . '/mapgen_towns'), '/'));
define('MAPGEN_API_ENDPOINT', getenv('MAPGEN_API_ENDPOINT') ?: '/api/save_structure.php');

function json_response(int $status, array $payload): never
{
    http_response_code($status);
    header('Content-Type: application/json; charset=utf-8');
    header('Cache-Control: no-store');
    echo json_encode($payload, JSON_UNESCAPED_SLASHES);
    exit;
}

function read_json_body(): array
{
    $raw = file_get_contents('php://input');
    $data = json_decode($raw ?: '', true);
    if (!is_array($data)) {
        json_response(400, ['ok' => false, 'error' => 'Invalid JSON body.']);
    }
    return $data;
}

function start_app_session(): void
{
    if (session_status() === PHP_SESSION_ACTIVE) {
        return;
    }
    $isHttps = (!empty($_SERVER['HTTPS']) && $_SERVER['HTTPS'] !== 'off');
    session_set_cookie_params([
        'lifetime' => 60 * 60 * 24 * 7,
        'path'     => '/',
        'secure'   => $isHttps,
        'httponly' => true,
        'samesite' => 'Lax',
    ]);
    session_start();
}

function require_auth(): array
{
    start_app_session();
    if (empty($_SESSION['user_id']) || empty($_SESSION['username'])) {
        json_response(401, ['ok' => false, 'error' => 'Authentication required.']);
    }
    return [
        'id'       => (int) $_SESSION['user_id'],
        'username' => (string) $_SESSION['username'],
    ];
}

function get_pdo(): PDO
{
    static $pdo = null;
    if ($pdo instanceof PDO) {
        return $pdo;
    }

    $dsn  = getenv('TOWN_DB_DSN');
    $user = getenv('TOWN_DB_USER');
    $pass = getenv('TOWN_DB_PASS') ?: '';

    if (!$dsn || !$user) {
        error_log('mapgen web: missing TOWN_DB_DSN or TOWN_DB_USER env vars');
        json_response(500, ['ok' => false, 'error' => 'Server database configuration error.']);
    }

    try {
        $pdo = new PDO($dsn, $user, $pass, [
            PDO::ATTR_ERRMODE            => PDO::ERRMODE_EXCEPTION,
            PDO::ATTR_DEFAULT_FETCH_MODE => PDO::FETCH_ASSOC,
            PDO::ATTR_EMULATE_PREPARES   => false,
        ]);
        ensure_web_tables($pdo);
        return $pdo;
    } catch (PDOException $e) {
        error_log('mapgen web PDOException: ' . $e->getMessage());
        json_response(500, ['ok' => false, 'error' => 'Database connection error.']);
    }
}

function ensure_web_tables(PDO $pdo): void
{
    $pdo->exec("
        CREATE TABLE IF NOT EXISTS users (
            id            SERIAL PRIMARY KEY,
            username      TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
        );
    ");
    $pdo->exec("
        CREATE TABLE IF NOT EXISTS user_towns (
            id            UUID PRIMARY KEY,
            user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            name          TEXT NOT NULL,
            prompt        TEXT NOT NULL DEFAULT '',
            population    INTEGER NOT NULL,
            era           TEXT,
            industry_type TEXT,
            seed          INTEGER NOT NULL,
            file_path     TEXT NOT NULL,
            file_size     INTEGER NOT NULL DEFAULT 0,
            created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
        );
    ");
    $pdo->exec("
        CREATE INDEX IF NOT EXISTS idx_user_towns_user_id
            ON user_towns (user_id, created_at DESC);
    ");
}

function uuidv4(): string
{
    $bytes = random_bytes(16);
    $bytes[6] = chr((ord($bytes[6]) & 0x0f) | 0x40);
    $bytes[8] = chr((ord($bytes[8]) & 0x3f) | 0x80);
    return vsprintf('%s%s-%s-%s-%s-%s%s%s', str_split(bin2hex($bytes), 4));
}

function is_valid_uuid(string $value): bool
{
    return (bool) preg_match(
        '/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i',
        $value
    );
}
