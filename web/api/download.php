<?php
// download.php — Serve or download a generated town HTML owned by the logged-in user.
//
// GET /api/download.php?id=<uuid>&mode=view|download

declare(strict_types=1);

require_once __DIR__ . '/_bootstrap.php';

if (($_SERVER['REQUEST_METHOD'] ?? '') !== 'GET') {
    json_response(405, ['ok' => false, 'error' => 'Method not allowed.']);
}

$user   = require_auth();
$townId = (string) ($_GET['id'] ?? '');
$mode   = (string) ($_GET['mode'] ?? 'download');

if (!is_valid_uuid($townId)) {
    json_response(400, ['ok' => false, 'error' => 'Invalid town id.']);
}

$pdo  = get_pdo();
$stmt = $pdo->prepare('
    SELECT name, file_path
      FROM user_towns
     WHERE id = $1::uuid
       AND user_id = $2
');
$stmt->execute([$townId, $user['id']]);
$row = $stmt->fetch();

if (!$row) {
    json_response(404, ['ok' => false, 'error' => 'Town not found.']);
}

$baseDir  = realpath(MAPGEN_STORAGE_DIR);
$fullPath = realpath(MAPGEN_STORAGE_DIR . '/' . $row['file_path']);
if (!$baseDir || !$fullPath || !str_starts_with($fullPath, $baseDir . '/') || !is_file($fullPath)) {
    json_response(404, ['ok' => false, 'error' => 'Generated file missing on disk.']);
}

$safeName = preg_replace('/[^a-zA-Z0-9._-]+/', '_', trim((string) $row['name']));
$safeName = trim($safeName, '._-') ?: 'town_map';
$filename = substr($safeName, 0, 64) . '.html';

header('Content-Type: text/html; charset=utf-8');
header('Content-Length: ' . filesize($fullPath));
header('Cache-Control: no-store');
header('X-Content-Type-Options: nosniff');
if ($mode === 'download') {
    header('Content-Disposition: attachment; filename="' . $filename . '"');
}

readfile($fullPath);
exit;
