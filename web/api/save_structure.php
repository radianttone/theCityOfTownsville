<?php
// save_structure.php — POST endpoint: update a building's metadata in the town DB.
// Part of the Town Map Generator web companion.

header('Content-Type: application/json');

// ── 1. Method guard ─────────────────────────────────────────────────────────
if ($_SERVER['REQUEST_METHOD'] !== 'POST') {
    http_response_code(405);
    echo json_encode(['ok' => false, 'error' => 'method not allowed']);
    exit;
}

// ── 2. Parse body ───────────────────────────────────────────────────────────
$raw  = file_get_contents('php://input');
$body = json_decode($raw, true);

if (!is_array($body)) {
    http_response_code(400);
    echo json_encode(['ok' => false, 'error' => 'invalid JSON body']);
    exit;
}

// ── 3. Validate fields ──────────────────────────────────────────────────────
$townId     = $body['town_id']     ?? null;
$buildingId = $body['building_id'] ?? null;
$metadata   = $body['metadata']    ?? null;

$uuidPattern = '/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i';

if ($townId === null || !preg_match($uuidPattern, (string) $townId)) {
    http_response_code(400);
    echo json_encode(['ok' => false, 'error' => 'town_id must be a valid UUID']);
    exit;
}

if ($buildingId === null || !is_int($buildingId)) {
    http_response_code(400);
    echo json_encode(['ok' => false, 'error' => 'building_id must be an integer']);
    exit;
}

if ($metadata === null || (!is_array($metadata) && !is_object($metadata))) {
    http_response_code(400);
    echo json_encode(['ok' => false, 'error' => 'metadata must be an array or object']);
    exit;
}

// ── 4. Database connection ───────────────────────────────────────────────────
$dsn  = getenv('TOWN_DB_DSN');
$user = getenv('TOWN_DB_USER');
$pass = getenv('TOWN_DB_PASS');

if (!$dsn || !$user) {
    http_response_code(500);
    error_log('save_structure: missing TOWN_DB_DSN or TOWN_DB_USER env vars');
    echo json_encode(['ok' => false, 'error' => 'server configuration error']);
    exit;
}

try {
    $pdo = new PDO($dsn, $user, $pass, [
        PDO::ATTR_ERRMODE            => PDO::ERRMODE_EXCEPTION,
        PDO::ATTR_DEFAULT_FETCH_MODE => PDO::FETCH_ASSOC,
        PDO::ATTR_EMULATE_PREPARES   => false,
    ]);

    // ── 5. Parameterized update ──────────────────────────────────────────────
    // PostgreSQL positional params ($1, $2, $3) used directly via PDO.
    $sql  = 'UPDATE structures
                SET metadata   = $1::jsonb,
                    updated_at = now()
              WHERE town_id    = $2::uuid
                AND building_id = $3';

    $stmt = $pdo->prepare($sql);
    $stmt->execute([
        json_encode($metadata),   // $1 — serialize back to JSON string for ::jsonb cast
        $townId,                  // $2 — UUID string
        $buildingId,              // $3 — integer
    ]);

    // ── 6. Row-count check ───────────────────────────────────────────────────
    if ($stmt->rowCount() === 0) {
        http_response_code(404);
        echo json_encode(['ok' => false, 'error' => 'building not found']);
        exit;
    }

    http_response_code(200);
    echo json_encode(['ok' => true, 'building_id' => $buildingId]);

} catch (PDOException $e) {
    // Log the real error server-side; never expose it to the client.
    error_log('save_structure PDOException: ' . $e->getMessage());
    http_response_code(500);
    echo json_encode(['ok' => false, 'error' => 'db error']);
}
// No closing ?> tag (PSR-2 / PHP best practice — prevents accidental whitespace output)
