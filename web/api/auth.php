<?php
// auth.php — Multi-user account registration, login, logout, and session check.
//
// GET  /api/auth.php                -> current user ({ok, user}) or 401
// POST /api/auth.php?action=register -> {username, password}
// POST /api/auth.php?action=login    -> {username, password}
// POST /api/auth.php?action=logout   -> destroys session

declare(strict_types=1);

require_once __DIR__ . '/_bootstrap.php';

start_app_session();
$method = $_SERVER['REQUEST_METHOD'] ?? 'GET';

if ($method === 'GET') {
    $user = require_auth();
    json_response(200, ['ok' => true, 'user' => $user]);
}

if ($method !== 'POST') {
    json_response(405, ['ok' => false, 'error' => 'Method not allowed.']);
}

$action = $_GET['action'] ?? '';
if ($action === 'logout') {
    $_SESSION = [];
    if (ini_get('session.use_cookies')) {
        $p = session_get_cookie_params();
        setcookie(session_name(), '', time() - 42000, $p['path'], $p['domain'], $p['secure'], $p['httponly']);
    }
    session_destroy();
    json_response(200, ['ok' => true]);
}

$body = read_json_body();
$username = trim((string) ($body['username'] ?? ''));
$password = (string) ($body['password'] ?? '');

if ($action === 'register') {
    if (!preg_match('/^[a-zA-Z0-9_-]{3,32}$/', $username)) {
        json_response(400, ['ok' => false, 'error' => 'Username must be 3-32 characters (letters, numbers, _ or -).']);
    }
    if (strlen($password) < 6) {
        json_response(400, ['ok' => false, 'error' => 'Password must be at least 6 characters.']);
    }

    $pdo = get_pdo();
    $check = $pdo->prepare('SELECT id FROM users WHERE LOWER(username) = LOWER($1)');
    $check->execute([$username]);
    if ($check->fetch()) {
        json_response(409, ['ok' => false, 'error' => 'Username is already taken.']);
    }

    $hash = password_hash($password, PASSWORD_DEFAULT);
    $ins = $pdo->prepare('INSERT INTO users (username, password_hash) VALUES ($1, $2) RETURNING id, username');
    $ins->execute([$username, $hash]);
    $user = $ins->fetch();

    session_regenerate_id(true);
    $_SESSION['user_id']  = (int) $user['id'];
    $_SESSION['username'] = (string) $user['username'];

    json_response(201, ['ok' => true, 'user' => ['id' => (int) $user['id'], 'username' => $user['username']]]);
}

if ($action === 'login') {
    $pdo = get_pdo();
    $stmt = $pdo->prepare('SELECT id, username, password_hash FROM users WHERE LOWER(username) = LOWER($1)');
    $stmt->execute([$username]);
    $row = $stmt->fetch();

    if (!$row || !password_verify($password, $row['password_hash'])) {
        json_response(401, ['ok' => false, 'error' => 'Invalid username or password.']);
    }

    session_regenerate_id(true);
    $_SESSION['user_id']  = (int) $row['id'];
    $_SESSION['username'] = (string) $row['username'];

    json_response(200, ['ok' => true, 'user' => ['id' => (int) $row['id'], 'username' => $row['username']]]);
}

json_response(400, ['ok' => false, 'error' => 'Unknown action. Use register, login, or logout.']);
