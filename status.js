(function () {
  var root = document.getElementById('santalink-root');
  if (!root || root.dataset.up !== '1') return;
  var nonce = root.dataset.nonce;
  function call(action, opts) {
    opts = opts || {};
    var q = new URLSearchParams({plugin: 'fpp-santalink', page: 'gateway.php', nopage: '1', action: action});
    if (opts.id) q.set('id', opts.id);
    var headers = {'X-SantaLink-Nonce': nonce};
    if (opts.body) headers['Content-Type'] = 'application/json';
    return fetch('plugin.php?' + q.toString(), {method: opts.method || 'GET', credentials: 'same-origin', headers: headers, body: opts.body});
  }
  function msg(t) { document.getElementById('santalink-msg').textContent = t; }
  function badge(id, text, ok) {
    var el = document.getElementById(id); el.textContent = text;
    el.className = 'badge ' + (ok ? 'text-bg-success' : 'text-bg-warning');
  }
  function showProof(id) {
    var box = document.getElementById('santalink-proof');
    call('proof', {id: id}).then(function (r) { if (!r.ok) throw r; return r.blob(); }).then(function (b) {
      box.textContent = '';
      var img = document.createElement('img');
      img.alt = 'SVG proof preview (not a printed ticket)'; img.className = 'img-fluid border';
      img.src = URL.createObjectURL(b); box.appendChild(img);
    }).catch(function () { box.textContent = 'Proof unavailable (expired, cancelled or page nonce expired — reload).'; });
  }
  function load() {
    call('status').then(function (r) { if (!r.ok) throw r; return r.json(); }).then(function (s) {
      badge('santalink-mode', s.mode === 'proof' ? 'proof rehearsal (SVG only)' : s.mode === 'bench_print' ? 'USB bench print' : 'held for qualification', true);
      badge('santalink-transport', s.real_printing ? 'USB bench mode' : 'disabled', !s.real_printing);
      badge('santalink-real-printing', s.real_printing ? 'BENCH: enabled' : 'disabled', !s.real_printing);
      badge('santalink-blocked', s.blocked ? 'Held: ' + ((s.printer || {}).block_reason || 'uncertain output') : 'clear', !s.blocked);
      var body = document.getElementById('santalink-tickets'); body.textContent = '';
      (s.tickets || []).forEach(function (t) {
        var tr = document.createElement('tr');
        [t.id.slice(0, 12) + (t.id.length > 12 ? '…' : ''), t.status, new Date(t.created * 1000).toLocaleString()].forEach(function (v) {
          var td = document.createElement('td'); td.textContent = v; tr.appendChild(td);
        });
        var td = document.createElement('td');
        if (t.proof_available) {
          var b = document.createElement('button'); b.type = 'button'; b.className = 'btn btn-sm btn-outline-secondary';
          b.textContent = 'View proof'; b.addEventListener('click', function () { showProof(t.id); }); td.appendChild(b);
        } else { td.textContent = '—'; }
        tr.appendChild(td); body.appendChild(tr);
      });
      msg((s.tickets || []).length ? '' : 'No tickets.');
    }).catch(function () { msg('Status unavailable (reload the page if it has been open more than 10 minutes).'); });
  }
  document.getElementById('santalink-purge').addEventListener('click', function () {
    if (!confirm('Delete all stored ticket artwork, proofs and press events now?')) return;
    call('purge', {method: 'POST', body: JSON.stringify({scope: 'all'})}).then(function (r) { if (!r.ok) throw r; return r.json(); }).then(function () {
      if (window.jQuery && jQuery.jGrowl) jQuery.jGrowl('Stored artwork and press events deleted', {themeState: 'success'});
      document.getElementById('santalink-proof').textContent = ''; load();
    }).catch(function () { if (window.jQuery && jQuery.jGrowl) jQuery.jGrowl('Delete failed', {themeState: 'danger'}); else msg('Delete failed.'); });
  });
  load();
})();
