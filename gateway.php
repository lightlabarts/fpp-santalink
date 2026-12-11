<?php
// LAN gateway: plugin.php?plugin=fpp-santalink&page=gateway.php&nopage=1&action=<action>[&id=..][&after=N]
// Fixed action allowlist -> fixed loopback paths. Not a proxy: no caller-supplied URL, host or path.
// Callers authenticate before any body is read:
//   coordinator: X-SantaLink-Token (or Authorization Bearer without FPP Basic auth), same private token
//   operator UI:  X-SantaLink-Nonce (short-lived HMAC issued by status.php) + strict same-origin
require_once __DIR__ . '/santalink_lib.php';

header('Cache-Control: no-store');
header('X-Content-Type-Options: nosniff');

function sl_fail($code, $err) {
    http_response_code($code);
    header('Content-Type: application/json');
    echo json_encode(['error' => $err]);
    exit;
}

$cfg = sl_config($settings);
if (!$cfg) sl_fail(503, 'not_configured');

$COORDINATOR = ['status' => 'GET', 'events' => 'GET', 'submit_job' => 'POST', 'cancel_job' => 'POST', 'proof' => 'GET'];
$OPERATOR_UI = ['status' => 'GET', 'proof' => 'GET', 'purge' => 'POST'];

$method = $_SERVER['REQUEST_METHOD'] ?? 'GET';
$bearer = sl_bearer();
if ($bearer !== null) {
    if (!hash_equals($cfg['api_token'], $bearer)) sl_fail(401, 'unauthorized');
    $allowed = $COORDINATOR; $caller = 'coordinator';
} else {
    if (!sl_same_origin() || !sl_ui_nonce_ok($cfg['api_token'], $_SERVER['HTTP_X_SANTALINK_NONCE'] ?? null)) sl_fail(401, 'unauthorized');
    $allowed = $OPERATOR_UI; $caller = 'ui';
}

$action = $_GET['action'] ?? '';
if (!is_string($action) || !isset($allowed[$action])) sl_fail(404, 'unknown_action');
if ($allowed[$action] !== $method) sl_fail(405, 'method_not_allowed');

$id = null;
if ($action === 'cancel_job' || $action === 'proof') {
    $id = $_GET['id'] ?? null;
    if (!is_string($id) || !preg_match('/^[A-Za-z0-9_-]{8,100}$/D', $id)) sl_fail(400, 'invalid_id');
}

$body = null;
if ($method === 'POST') {
    $len = (string)($_SERVER['CONTENT_LENGTH'] ?? '0');
    if ($len === '') $len = '0';
    if (!ctype_digit($len) || (int)$len > SL_MAX_BODY) sl_fail(413, 'too_large');
    if ((int)$len > 0) {
        $ct = strtolower(trim(explode(';', $_SERVER['CONTENT_TYPE'] ?? '')[0]));
        if ($ct !== 'application/json') sl_fail(415, 'unsupported_media_type');
        $body = (string)file_get_contents('php://input', false, null, 0, SL_MAX_BODY + 1);
        if (strlen($body) > SL_MAX_BODY) sl_fail(413, 'too_large');
    }
}

switch ($action) {
    case 'status':
        $r = sl_loopback($cfg, 'GET', '/status'); break;
    case 'events':
        $after = $_GET['after'] ?? '0';
        if (!is_string($after) || !preg_match('/^\d{1,18}$/D', $after)) sl_fail(400, 'invalid_after');
        $r = sl_loopback($cfg, 'GET', '/events?after=' . $after); break;
    case 'submit_job':
        if ($body === null) sl_fail(400, 'empty_body');
        $r = sl_loopback($cfg, 'POST', '/jobs', $body); break;
    case 'cancel_job':
        $r = sl_loopback($cfg, 'POST', '/jobs/' . $id . '/cancel'); break;
    case 'proof':
        $r = sl_loopback($cfg, 'GET', '/proofs/' . $id . '.svg'); break;
    case 'purge':
        $r = sl_loopback($cfg, 'POST', '/purge', $body ?? '{}'); break;
    default:
        sl_fail(404, 'unknown_action');
}

[$status, $ctype, $resp] = $r;
if ($method === 'POST') sl_log($settings, $caller . ' ' . $action . ' -> ' . $status);   // no ids, tokens or payloads
if ($status === 0 || $resp === null) sl_fail(502, 'service_unavailable');
http_response_code($status);
if ($action === 'proof' && $status === 200 && stripos($ctype, 'image/svg+xml') === 0) {
    header('Content-Type: image/svg+xml');
    header("Content-Security-Policy: default-src 'none'; img-src data:; style-src 'unsafe-inline'; sandbox");
    header('Content-Disposition: inline; filename="proof.svg"');
} else {
    header('Content-Type: application/json');
}
echo $resp;
