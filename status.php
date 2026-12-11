<?php
// Included by FPP's plugin.php, using the existing FPP theme and authentication.
// Read-only readiness view plus the privacy delete control. No enable or print controls.
require_once __DIR__ . '/santalink_lib.php';
$slDir = sl_data_dir($settings);
$slPrepared = is_dir($slDir);
$slCfg = sl_config($settings);
$slEnabled = $slCfg && ($slCfg['enabled'] ?? false) === true;
$slUp = $slCfg ? sl_service_up($slCfg) : false;
$slNonce = $slCfg ? sl_ui_nonce($slCfg['api_token']) : '';
function sl_badge($ok, $yes, $no) {
    return '<span class="badge ' . ($ok ? 'text-bg-success' : 'text-bg-secondary') . '">' . htmlspecialchars($ok ? $yes : $no, ENT_QUOTES, 'UTF-8') . '</span>';
}
?>
<div class="container-fluid" id="santalink-root" data-nonce="<?= htmlspecialchars($slNonce, ENT_QUOTES, 'UTF-8') ?>" data-up="<?= $slUp ? '1' : '0' ?>">
  <h2>SantaLink Mailbox &amp; BOCA</h2>
  <div class="alert alert-warning">Disabled by default. Proof mode creates SVG files only. USB bench printing requires explicit activation and a private profile qualified against the connected BOCA. Status below reports the actual selected mode.</div>
  <div class="row g-3">
    <div class="col-lg-6"><div class="card h-100"><div class="card-body">
      <h3 class="card-title h5">Readiness (checked now)</h3>
      <ul class="list-unstyled mb-0">
        <li>Private data: <?= sl_badge($slPrepared, 'prepared', 'not prepared') ?></li>
        <li>Private settings readable by web UI: <?= sl_badge((bool)$slCfg, 'yes', 'no') ?></li>
        <li>Start with FPP (own setting): <?= sl_badge($slEnabled, 'enabled', 'disabled') ?></li>
        <li>Loopback device service: <?= sl_badge($slUp, 'running', 'stopped') ?></li>
        <li>Service mode: <span id="santalink-mode" class="badge text-bg-secondary">unknown</span></li>
        <li>Output lock: <span id="santalink-blocked" class="badge text-bg-secondary">unknown</span></li>
        <li>Printer transport: <span id="santalink-transport" class="badge text-bg-secondary">not selected</span></li>
        <li>Real printing: <span id="santalink-real-printing" class="badge text-bg-secondary">disabled</span></li>
      </ul>
    </div></div></div>
    <div class="col-lg-6"><div class="card h-100"><div class="card-body">
      <h3 class="card-title h5">Responsibilities</h3>
      <p>This plugin keeps the mailbox ticket queue, an anonymous button/letter event outbox and local status. The Lights on Falcon server runs the experience and artwork; UltraSkelly keeps audio, microphone, conversation and lip-sync. Nothing here changes those.</p>
      <p class="mb-0">Ticket artwork (which may show a visitor's name) is deleted automatically after at most 24 hours. Ticket fingerprints and status are kept so a ticket is never produced twice.</p>
    </div></div></div>
  </div>
  <div class="card mt-3"><div class="card-body">
    <h3 class="card-title h5">Recent tickets</h3>
    <p id="santalink-msg" class="text-body-secondary"><?= $slUp ? 'Loading…' : 'Service is not running; nothing to show.' ?></p>
    <div class="table-responsive"><table class="table table-sm align-middle">
      <thead><tr><th>Ticket</th><th>Status</th><th>Created</th><th>Proof</th></tr></thead>
      <tbody id="santalink-tickets"></tbody>
    </table></div>
    <div id="santalink-proof" class="mt-2"></div>
    <button type="button" id="santalink-purge" class="btn btn-outline-danger mt-2" <?= $slUp ? '' : 'disabled' ?>>Delete stored artwork and press events now</button>
    <p class="form-text">Removes ticket artwork, proof files and the mailbox press-event outbox immediately. Ticket fingerprints, status and any output-uncertainty lock are kept.</p>
  </div></div>
</div>
<script src="plugin.php?plugin=fpp-santalink&amp;file=status.js&amp;nopage=1" defer></script>
