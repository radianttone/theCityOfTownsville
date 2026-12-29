<?php
// generate.php — Authenticated POST endpoint to generate a town via cli.py.
// Invokes MAPGEN_DIR/cli.py (which can live anywhere outside webroot) and stores
// the generated HTML under MAPGEN_STORAGE_DIR/<user_id>/<town_id>.html.

declare(strict_types=1);

require_once __DIR__ . '/_bootstrap.php';

if (($_SERVER['REQUEST_METHOD'] ?? '') !== 'POST') {
    json_response(405, ['ok' => false, 'error' => 'Method not allowed.']);
}

$user = require_auth();
$body = read_json_body();

$cliPath = MAPGEN_DIR . '/cli.py';
if (!is_file($cliPath)) {
    error_log("generate.php: cli.py not found at {$cliPath}");
    json_response(500, ['ok' => false, 'error' => 'Generator CLI not found. Check MAPGEN_DIR.']);
}

// ── Validate inputs ──────────────────────────────────────────────────────────
$validEras       = ['medieval', 'colonial', 'industrial', 'modern', 'contemporary'];
$validIndustries = ['agriculture', 'manufacturing', 'tech', 'mixed', 'tourism'];

$name   = mb_substr(trim((string) ($body['name'] ?? '')), 0, 80);
$prompt = mb_substr(trim((string) ($body['prompt'] ?? '')), 0, 500);

$population = filter_var($body['population'] ?? 2500, FILTER_VALIDATE_INT, [
    'options' => ['min_range' => 50, 'max_range' => 250000],
]);
if ($population === false) {
    json_response(400, ['ok' => false, 'error' => 'population must be an integer between 50 and 250000.']);
}

$homeRatio = filter_var($body['home_ratio'] ?? 0.6, FILTER_VALIDATE_FLOAT);
if ($homeRatio === false || $homeRatio < 0.05 || $homeRatio > 0.95) {
    json_response(400, ['ok' => false, 'error' => 'home_ratio must be between 0.05 and 0.95.']);
}

$smallBizRatio = filter_var($body['small_biz_ratio'] ?? 0.4, FILTER_VALIDATE_FLOAT);
if ($smallBizRatio === false || $smallBizRatio < 0.05 || $smallBizRatio > 0.95) {
    json_response(400, ['ok' => false, 'error' => 'small_biz_ratio must be between 0.05 and 0.95.']);
}

$era = $body['era'] ?? null;
if ($era === '') $era = null;
if ($era !== null && !in_array($era, $validEras, true)) {
    json_response(400, ['ok' => false, 'error' => 'Invalid era value.']);
}

$industryType = $body['industry_type'] ?? null;
if ($industryType === '') $industryType = null;
if ($industryType !== null && !in_array($industryType, $validIndustries, true)) {
    json_response(400, ['ok' => false, 'error' => 'Invalid industry_type value.']);
}

$optFloat = static function (string $key) use ($body): ?float {
    if (!isset($body[$key]) || $body[$key] === '' || $body[$key] === null) {
        return null;
    }
    $val = filter_var($body[$key], FILTER_VALIDATE_FLOAT);
    if ($val === false || $val < 0.0 || $val > 1.0) {
        json_response(400, ['ok' => false, 'error' => "{$key} must be between 0 and 1."]);
    }
    return (float) $val;
};

$gridRegularity = $optFloat('grid_regularity');
$density        = $optFloat('density');
$greenSpace     = $optFloat('green_space');

$rawSeed = $body['seed'] ?? null;
if ($rawSeed === null || $rawSeed === '') {
    $seed = random_int(0, 2147483647);
} else {
    $seed = filter_var($rawSeed, FILTER_VALIDATE_INT, [
        'options' => ['min_range' => 0, 'max_range' => 2147483647],
    ]);
    if ($seed === false) {
        json_response(400, ['ok' => false, 'error' => 'seed must be an integer between 0 and 2147483647.']);
    }
}

$enrich = !empty($body['enrich']);

// ── Prepare output path ──────────────────────────────────────────────────────
if ($name === '') {
    json_response(400, ['ok' => false, 'error' => 'A distinct town name is required.']);
}

$pdo = get_pdo();
$dupStmt = $pdo->prepare('SELECT 1 FROM user_towns WHERE LOWER(name) = LOWER($1) LIMIT 1');
$dupStmt->execute([$name]);
if ($dupStmt->fetchColumn() !== false) {
    json_response(409, ['ok' => false, 'error' => 'A town with that name already exists. Please choose a distinct name.']);
}

$townId = uuidv4();

$userDir = MAPGEN_STORAGE_DIR . '/' . $user['id'];
if (!is_dir($userDir) && !mkdir($userDir, 0750, true) && !is_dir($userDir)) {
    json_response(500, ['ok' => false, 'error' => 'Could not create user storage directory.']);
}

$relPath = $user['id'] . '/' . $townId . '.html';
$outFile = MAPGEN_STORAGE_DIR . '/' . $relPath;

// ── Build CLI command ────────────────────────────────────────────────────────
$args = [
    MAPGEN_PYTHON,
    $cliPath,
    'generate',
    '--town-id', $townId,
    '--name', $name,
    '--population', (string) $population,
    '--home-ratio', (string) $homeRatio,
    '--small-biz-ratio', (string) $smallBizRatio,
    '--seed', (string) $seed,
    '--output', $outFile,
    '--use-db',
];

if ($prompt !== '')         array_push($args, '--prompt', $prompt);
if ($era !== null)          array_push($args, '--era', $era);
if ($industryType !== null) array_push($args, '--industry-type', $industryType);
if ($gridRegularity !== null) array_push($args, '--grid-regularity', (string) $gridRegularity);
if ($density !== null)        array_push($args, '--density', (string) $density);
if ($greenSpace !== null)     array_push($args, '--green-space', (string) $greenSpace);
if ($enrich)                  $args[] = '--enrich';
if (MAPGEN_API_ENDPOINT !== '') array_push($args, '--api-endpoint', MAPGEN_API_ENDPOINT);

$cmd = implode(' ', array_map('escapeshellarg', $args));

$descriptors = [
    0 => ['pipe', 'r'],
    1 => ['pipe', 'w'],
    2 => ['pipe', 'w'],
];
$env = $_ENV;
$env['PYTHONPATH'] = MAPGEN_DIR . (isset($env['PYTHONPATH']) ? ':' . $env['PYTHONPATH'] : '');
$env['MAPGEN_DIR'] = MAPGEN_DIR;
$env['MAPGEN_DB_CONFIG'] = MAPGEN_DB_CONFIG;

$proc = proc_open($cmd, $descriptors, $pipes, MAPGEN_DIR, $env);
if (!is_resource($proc)) {
    json_response(500, ['ok' => false, 'error' => 'Failed to start generator process.']);
}
fclose($pipes[0]);
$stdout = stream_get_contents($pipes[1]);
$stderr = stream_get_contents($pipes[2]);
fclose($pipes[1]);
fclose($pipes[2]);
$exitCode = proc_close($proc);

if ($exitCode !== 0 || !is_file($outFile)) {
    error_log("generate.php failed (exit={$exitCode}): {$stderr}");
    json_response(500, ['ok' => false, 'error' => 'Town generation failed.']);
}

$fileSize = (int) filesize($outFile);

// ── Save ownership record in PostgreSQL ──────────────────────────────────────
$ins = $pdo->prepare('
    INSERT INTO user_towns
        (id, user_id, name, prompt, population, era, industry_type, seed, file_path, file_size)
    VALUES
        ($1::uuid, $2, $3, $4, $5, $6, $7, $8, $9, $10)
    RETURNING id, name, prompt, population, era, industry_type, seed, file_size, created_at
');
$ins->execute([
    $townId,
    $user['id'],
    $name,
    $prompt,
    $population,
    $era,
    $industryType,
    $seed,
    $relPath,
    $fileSize,
]);
$row = $ins->fetch();
$row['view_url']     = '/api/download.php?id=' . urlencode($townId) . '&mode=view';
$row['download_url'] = '/api/download.php?id=' . urlencode($townId) . '&mode=download';

json_response(201, ['ok' => true, 'town' => $row]);
