<?php
// towns.php — List or delete towns owned by the authenticated user.
//
// GET    /api/towns.php          -> list user's towns
// DELETE /api/towns.php?id=<uuid> -> delete a town owned by the user

declare(strict_types=1);

require_once __DIR__ . '/_bootstrap.php';

$user   = require_auth();
$method = $_SERVER['REQUEST_METHOD'] ?? 'GET';
$pdo    = get_pdo();

if ($method === 'GET') {
    $stmt = $pdo->prepare('
        SELECT id, name, prompt, population, era, industry_type, seed, file_size, created_at
          FROM user_towns
         WHERE user_id = $1
         ORDER BY created_at DESC
    ');
    $stmt->execute([$user['id']]);
    $towns = $stmt->fetchAll();

    foreach ($towns as &$t) {
        $tid = (string) $t['id'];
        $t['view_url']     = '/api/download.php?id=' . urlencode($tid) . '&mode=view';
        $t['download_url'] = '/api/download.php?id=' . urlencode($tid) . '&mode=download';
    }

    json_response(200, ['ok' => true, 'towns' => $towns]);
}

if ($method === 'DELETE') {
    $townId = (string) ($_GET['id'] ?? '');
    if (!is_valid_uuid($townId)) {
        json_response(400, ['ok' => false, 'error' => 'Valid town id is required.']);
    }

    $sel = $pdo->prepare('SELECT file_path FROM user_towns WHERE id = $1::uuid AND user_id = $2');
    $sel->execute([$townId, $user['id']]);
    $row = $sel->fetch();
    if (!$row) {
        json_response(404, ['ok' => false, 'error' => 'Town not found.']);
    }

    $del = $pdo->prepare('DELETE FROM user_towns WHERE id = $1::uuid AND user_id = $2');
    $del->execute([$townId, $user['id']]);

    $fullPath = realpath(MAPGEN_STORAGE_DIR . '/' . $row['file_path']);
    $baseDir  = realpath(MAPGEN_STORAGE_DIR);
    if ($fullPath && $baseDir && str_starts_with($fullPath, $baseDir . '/') && is_file($fullPath)) {
        unlink($fullPath);
    }

    json_response(200, ['ok' => true]);
}

json_response(405, ['ok' => false, 'error' => 'Method not allowed.']);
