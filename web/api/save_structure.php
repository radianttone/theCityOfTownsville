<?php
// save_structure.php — Authenticated POST endpoint: update a building's metadata
// in the town PostgreSQL/PostGIS database for a town owned by the logged-in user.

declare(strict_types=1);

require_once __DIR__ . '/_bootstrap.php';

if (($_SERVER['REQUEST_METHOD'] ?? '') !== 'POST') {
    json_response(405, ['ok' => false, 'error' => 'Method not allowed.']);
}

$user = require_auth();
$body = read_json_body();

$townId     = $body['town_id']     ?? null;
$buildingId = $body['building_id'] ?? null;
$metadata   = $body['metadata']    ?? null;

if (!is_string($townId) || !is_valid_uuid($townId)) {
    json_response(400, ['ok' => false, 'error' => 'town_id must be a valid UUID.']);
}

if (!is_int($buildingId)) {
    json_response(400, ['ok' => false, 'error' => 'building_id must be an integer.']);
}

if (!is_array($metadata) && !is_object($metadata)) {
    json_response(400, ['ok' => false, 'error' => 'metadata must be an array or object.']);
}

$pdo = get_pdo();

try {
    // Verify the authenticated user owns this town before updating structures.
    $ownStmt = $pdo->prepare('
        SELECT 1
          FROM user_towns
         WHERE id = $1::uuid
           AND user_id = $2
         LIMIT 1
    ');
    $ownStmt->execute([$townId, $user['id']]);
    if ($ownStmt->fetchColumn() === false) {
        json_response(404, ['ok' => false, 'error' => 'Town not found.']);
    }

    $stmt = $pdo->prepare('
        UPDATE structures
           SET metadata   = $1::jsonb,
               updated_at = now()
         WHERE town_id     = $2::uuid
           AND building_id = $3
    ');
    $stmt->execute([
        json_encode($metadata, JSON_UNESCAPED_SLASHES),
        $townId,
        $buildingId,
    ]);

    if ($stmt->rowCount() === 0) {
        json_response(404, ['ok' => false, 'error' => 'Building not found.']);
    }

    json_response(200, ['ok' => true, 'building_id' => $buildingId]);
} catch (PDOException $e) {
    error_log('save_structure PDOException: ' . $e->getMessage());
    json_response(500, ['ok' => false, 'error' => 'Database error.']);
}
