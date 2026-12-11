<?php
// Shared helpers for gateway.php and status.php. Defines functions only; produces no output.
// The private token is read from plugindata and never placed in HTML, URLs or logs.
const SL_NAME = 'fpp-santalink';
const SL_MAX_BODY = 700000;
const SL_NONCE_TTL = 600;

function sl_data_dir($settings) {
    return rtrim($settings['mediaDirectory'] ?? '/home/fpp/media', '/') . '/plugindata/' . SL_NAME;
}

function sl_config($settings) {
    $f = sl_data_dir($settings) . '/settings.json';
    if (!is_file($f) || !is_readable($f)) return null;
    $c = json_decode((string)file_get_contents($f), true);
    if (!is_array($c) || !is_string($c['api_token'] ?? null) || !preg_match('/^[A-Za-z0-9_-]{32,128}$/D', $c['api_token'])) return null;
    $port = $c['port'] ?? 3471;
    if (!is_int($port) || $port < 1024 || $port > 65535) return null;
    $c['port'] = $port;
    return $c;
}

function sl_log($settings, $msg) {
    $dir = $settings['logDirectory'] ?? '';
    if ($dir === '') return;
    @file_put_contents($dir . '/plugin-' . SL_NAME . '.log', date('c') . ' gateway.php ' . $msg . "\n", FILE_APPEND | LOCK_EX);
}

// Operator UI nonce: timestamp.random.HMAC(key derived from the token). Short-lived, CSRF-only.
function sl_ui_key($token) { return hash_hmac('sha256', 'fpp-santalink-ui-v1', $token, true); }

function sl_ui_nonce($token) {
    $ts = (string)time(); $r = bin2hex(random_bytes(12));
    return $ts . '.' . $r . '.' . hash_hmac('sha256', $ts . '.' . $r, sl_ui_key($token));
}

function sl_ui_nonce_ok($token, $nonce) {
    if (!is_string($nonce) || !preg_match('/^(\d{10})\.([0-9a-f]{24})\.([0-9a-f]{64})$/D', $nonce, $m)) return false;
    $age = time() - (int)$m[1];
    if ($age < -30 || $age > SL_NONCE_TTL) return false;
    return hash_equals(hash_hmac('sha256', $m[1] . '.' . $m[2], sl_ui_key($token)), $m[3]);
}

function sl_host_of($url) {
    $p = parse_url($url);
    if (!is_array($p) || !isset($p['host'])) return null;
    return strtolower($p['host'] . (isset($p['port']) ? ':' . $p['port'] : ''));
}

// Strict same-origin for browser calls: Sec-Fetch-Site if sent, Origin (required for POST)
// or Referer (GET) must match the Host the page was served from.
function sl_same_origin() {
    $host = strtolower($_SERVER['HTTP_HOST'] ?? '');
    if ($host === '') return false;
    $sfs = $_SERVER['HTTP_SEC_FETCH_SITE'] ?? null;
    if ($sfs !== null && $sfs !== 'same-origin') return false;
    if (isset($_SERVER['HTTP_ORIGIN'])) return sl_host_of($_SERVER['HTTP_ORIGIN']) === $host;
    if (($_SERVER['REQUEST_METHOD'] ?? '') !== 'GET') return false;
    return isset($_SERVER['HTTP_REFERER']) && sl_host_of($_SERVER['HTTP_REFERER']) === $host;
}

function sl_bearer() {
    // Separate plugin token from Apache/FPP Basic authentication when present.
    $pluginToken = $_SERVER['HTTP_X_SANTALINK_TOKEN'] ?? null;
    if ($pluginToken !== null) return is_string($pluginToken) && preg_match('/^[A-Za-z0-9_-]{32,128}$/D', $pluginToken) ? $pluginToken : '';
    $h = $_SERVER['HTTP_AUTHORIZATION'] ?? ($_SERVER['REDIRECT_HTTP_AUTHORIZATION'] ?? null);
    if ($h === null && function_exists('getallheaders')) {
        foreach (getallheaders() as $k => $v) if (strcasecmp($k, 'Authorization') === 0) $h = $v;
    }
    if ($h === null) return null;
    return preg_match('/^Bearer ([A-Za-z0-9_-]{32,128})$/D', $h, $m) ? $m[1] : '';
}

// Fixed loopback target only; path is always built from an allowlisted action.
function sl_loopback($cfg, $method, $path, $body = null, $auth = true, $timeout = 5) {
    $hdr = 'Host: 127.0.0.1:' . $cfg['port'] . "\r\nConnection: close\r\n";
    if ($auth) $hdr .= 'Authorization: Bearer ' . $cfg['api_token'] . "\r\n";
    if ($body !== null) $hdr .= "Content-Type: application/json\r\nContent-Length: " . strlen($body) . "\r\n";
    $ctx = stream_context_create(['http' => ['method' => $method, 'header' => $hdr, 'content' => $body ?? '',
        'timeout' => $timeout, 'ignore_errors' => true, 'follow_location' => 0, 'max_redirects' => 0, 'protocol_version' => 1.0]]);
    $resp = @file_get_contents('http://127.0.0.1:' . $cfg['port'] . $path, false, $ctx);
    $status = 0; $ctype = '';
    foreach (($http_response_header ?? []) as $h) {
        if (preg_match('#^HTTP/\S+\s+(\d{3})#', $h, $m)) $status = (int)$m[1];
        elseif (stripos($h, 'Content-Type:') === 0) $ctype = trim(substr($h, 13));
    }
    return [$status, $ctype, $resp === false ? null : $resp];
}

function sl_service_up($cfg) {
    [$s, , $r] = sl_loopback($cfg, 'GET', '/health', null, false, 1);
    return $s === 200 && is_string($r) && (json_decode($r, true)['ok'] ?? false) === true;
}
