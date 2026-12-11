"""Real loopback HTTP tests for the SantaLink device service (ephemeral port, server thread).

State fixtures live under ../qa (UNAS); proof artifacts only under the launch export
test-artifacts directory. Override with SANTALINK_QA_DIR / SANTALINK_ARTIFACT_DIR.
No test runs FPP lifecycle scripts, touches devices, or uses the system temp dir.
Run from the plugin directory:  python3 -m unittest discover -s tests -v
"""
import base64, fcntl, hashlib, http.client, json, logging, os, shutil, subprocess, sys, threading, unittest, uuid
from pathlib import Path
from unittest import mock

PLUGIN = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN))
import device_service as ds          # noqa: E402
import pluginctl                     # noqa: E402
import ticket_queue as tq            # noqa: E402
from svg_guard import validate_svg, UnsafeSvg   # noqa: E402

QA_ROOT = Path(os.environ.get('SANTALINK_QA_DIR', PLUGIN.parent / 'qa')) / 'fpp-santalink-tests'
ARTIFACT_ROOT = Path(os.environ.get('SANTALINK_ARTIFACT_DIR', '/Volumes/Studio/Exports/SantaLink-Launch-20261212/test-artifacts'))

VISITOR = 'Holly Example'
GOOD = ('<?xml version="1.0" encoding="UTF-8"?>\n'
        '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="200" viewBox="0 0 400 200">'
        '<defs><linearGradient id="g"><stop offset="0" stop-color="#c00"/><stop offset="1" stop-color="#060"/></linearGradient></defs>'
        f'<rect width="400" height="200" fill="url(#g)"/><text x="20" y="100" font-family="serif" font-size="32">{VISITOR}</text></svg>').encode()
OTHER = GOOD.replace(b'#060', b'#006')
PNG = base64.b64encode(b'\x89PNG\r\n\x1a\n' + b'\0' * 16).decode()
S = '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink">'
MALICIOUS = {
    'script': S + '<script>alert(1)</script></svg>',
    'onload': '<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>',
    'foreign-object': S + '<foreignObject><div xmlns="http://www.w3.org/1999/xhtml">x</div></foreignObject></svg>',
    'doctype-entity': '<?xml version="1.0"?><!DOCTYPE svg [<!ENTITY a "aaaa">]>' + S + '<text>&a;</text></svg>',
    'external-entity': '<!DOCTYPE svg [<!ENTITY x SYSTEM "file:///etc/passwd">]>' + S + '<text>&x;</text></svg>',
    'external-image': S + '<image href="http://192.0.2.1/x.png"/></svg>',
    'xlink-javascript': S + '<use xlink:href="java&#9;script:alert(1)"/></svg>',
    'style-attr-url': S + '<rect style="fill:url(https://example.invalid/a)"/></svg>',
    'style-element': S + '<style>@import url(https://example.invalid/x.css);</style></svg>',
    'nested-svg-data': S + '<image href="data:image/svg+xml;base64,PHN2Zy8+"/></svg>',
    'stylesheet-pi': '<?xml-stylesheet href="https://example.invalid/x.css"?>' + S + '</svg>',
    'anchor': S + '<a href="https://example.invalid"><text>x</text></a></svg>',
    'animation-set': S + '<set attributeName="href" to="javascript:alert(1)"/></svg>',
    'xml-base': '<svg xmlns="http://www.w3.org/2000/svg" xml:base="https://example.invalid/"/>',
    'filter-url': S + '<rect filter="url( https://example.invalid/f.svg#x )"/></svg>',
    'png-mislabelled': S + f'<image href="data:image/jpeg;base64,{PNG}"/></svg>',
    'not-svg-root': '<html xmlns="http://www.w3.org/1999/xhtml"/>',
}


def setUpModule():
    if not QA_ROOT.parent.parent.is_dir() or not ARTIFACT_ROOT.parent.parent.is_dir():
        raise unittest.SkipTest('QA (UNAS) or launch export volume not mounted; refusing other locations')
    QA_ROOT.mkdir(parents=True, exist_ok=True); ARTIFACT_ROOT.mkdir(parents=True, exist_ok=True)


class Clock:
    def __init__(self): self.t = 1_800_000_000.0
    def __call__(self): return self.t


class Capture(logging.Handler):
    def __init__(self, sink): super().__init__(); self.sink = sink
    def emit(self, record): self.sink.append(record.getMessage())


class ServiceCase(unittest.TestCase):
    proof_mode = True

    def setUp(self):
        run = f'{self._testMethodName}-{uuid.uuid4().hex[:10]}'
        self.data = QA_ROOT / run / 'plugindata' / 'fpp-santalink'
        self.proofs = ARTIFACT_ROOT / run
        self.addCleanup(shutil.rmtree, QA_ROOT / run, True)
        ds.initialize_config(self.data)
        self.token = json.loads((self.data / 'settings.json').read_text())['api_token']
        self.clock = Clock()
        self.logs = []
        h = Capture(self.logs); ds.log.addHandler(h); ds.log.setLevel(logging.DEBUG)
        self.addCleanup(ds.log.removeHandler, h)
        self._start()

    def tearDown(self):
        self._stop()

    def _start(self):
        self.app = ds.DeviceApp(self.data, self.proofs, proof_mode=self.proof_mode, clock=self.clock)
        self.srv = ds.make_server(self.app, 0)
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        self.thread.start()

    def _stop(self):
        self.srv.shutdown(); self.srv.server_close(); self.thread.join(5); self.app.close()

    def restart(self):
        self._stop(); self._start()

    # --- HTTP helpers ---
    def request(self, method, path, body=None, token='default', headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        h = dict(headers or {})
        token = self.token if token == 'default' else token
        if token: h['Authorization'] = f'Bearer {token}'
        data = None
        if body is not None:
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            h.setdefault('Content-Type', 'application/json')
        conn.request(method, path, body=data, headers=h)
        r = conn.getresponse(); raw = r.read(); conn.close()
        return r.status, r, raw

    def jreq(self, *a, **kw):
        s, _r, raw = self.request(*a, **kw)
        return s, json.loads(raw)

    def headers_only(self, path, length, token=None):
        """Announce a large body but never send it: the reply must not wait for it."""
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        conn.putrequest('POST', path)
        conn.putheader('Content-Type', 'application/json'); conn.putheader('Content-Length', str(length))
        if token: conn.putheader('Authorization', f'Bearer {token}')
        conn.endheaders()
        r = conn.getresponse(); raw = r.read(); conn.close()
        return r.status, json.loads(raw)

    @staticmethod
    def job(key, svg=GOOD, sha=None):
        return {'id': key, 'payload_b64': base64.b64encode(svg).decode(),
                'sha256': sha or hashlib.sha256(svg).hexdigest(), 'format': 'proof_svg'}

    def submit(self, key, svg=GOOD, sha=None):
        return self.jreq('POST', '/jobs', self.job(key, svg, sha))

    def ticket(self, key):
        return {t['id']: t for t in self.jreq('GET', '/status')[1]['tickets']}.get(key)

    def proof_path(self, key):
        return self.proofs / f'{key}.svg'


class AuthAndLimits(ServiceCase):
    def test_bound_to_loopback_only(self):
        self.assertEqual(self.srv.server_address[0], '127.0.0.1')

    def test_health_is_the_only_unauthenticated_route(self):
        self.assertEqual(self.jreq('GET', '/health', token=None), (200, {'ok': True}))
        for tok in (None, 'wrong-token-' + 'x' * 30, self.token + 'x'):
            self.assertEqual(self.request('GET', '/status', token=tok)[0], 401)
            self.assertEqual(self.request('GET', '/events', token=tok)[0], 401)

    def test_unauthorized_rejected_before_payload(self):
        status, body = self.headers_only('/jobs', 600000)
        self.assertEqual((status, body), (401, {'error': 'unauthorized'}))
        status, body = self.headers_only('/jobs', 600000, token='z' * 43)
        self.assertEqual(status, 401)
        self.assertEqual(self.jreq('GET', '/status')[1]['tickets'], [])

    def test_oversize_rejected_before_payload(self):
        status, body = self.headers_only('/jobs', ds.MAX_BODY + 1, token=self.token)
        self.assertEqual((status, body), (413, {'error': 'body_too_large'}))

    def test_foreign_host_and_origin_rejected(self):
        self.assertEqual(self.request('GET', '/status', headers={'Host': 'santa.example.invalid'})[0], 421)
        self.assertEqual(self.request('GET', '/health', token=None, headers={'Host': 'santa.example.invalid'})[0], 421)
        self.assertEqual(self.request('GET', '/status', headers={'Origin': 'http://santa.example.invalid'})[0], 403)

    def test_strict_json_and_fields(self):
        j = self.job('strict-json-1')
        dup = b'{"id":"strict-json-1","id":"strict-json-2","payload_b64":"","sha256":"","format":"proof_svg"}'
        self.assertEqual(self.jreq('POST', '/jobs', dup), (400, {'error': 'invalid_json'}))
        self.assertEqual(self.jreq('POST', '/jobs', dict(j, device_path='/dev/usb/lp0'))[0], 400)
        self.assertEqual(self.jreq('POST', '/jobs', dict(j, format='raw_escpos'))[0], 400)
        self.assertEqual(self.jreq('POST', '/jobs', dict(j, payload_b64='not base64!!'))[0], 400)
        self.assertEqual(self.jreq('POST', '/jobs', dict(j, id='bad id/../x'))[0], 400)
        self.assertEqual(self.jreq('POST', '/jobs', json.dumps(j).encode(), headers={'Content-Type': 'text/plain'})[0], 415)
        self.assertEqual(self.jreq('POST', '/jobs', b'{"id": NaN}')[0], 400)
        self.assertEqual(self.request('POST', '/reset', {})[0], 404)
        self.assertEqual(list(self.proofs.glob('*.svg')), [])


class Jobs(ServiceCase):
    def test_hash_mismatch_rejected(self):
        status, body = self.submit('mismatch-01', sha=hashlib.sha256(OTHER).hexdigest())
        self.assertEqual((status, body), (422, {'error': 'digest_mismatch'}))
        self.assertIsNone(self.ticket('mismatch-01'))
        self.assertFalse(self.proof_path('mismatch-01').exists())

    def test_duplicate_has_stable_identity_and_one_artifact(self):
        status, first = self.submit('ticket-0001')
        self.assertEqual(status, 201)
        self.assertEqual(first['ticket']['status'], 'proof_ready')
        self.assertEqual(first['ticket']['digest'], hashlib.sha256(GOOD).hexdigest())
        before = self.proof_path('ticket-0001').stat()
        status, again = self.submit('ticket-0001')
        self.assertEqual(status, 200); self.assertTrue(again['duplicate'])
        self.assertEqual(again['ticket']['digest'], first['ticket']['digest'])
        after = self.proof_path('ticket-0001').stat()
        self.assertEqual((before.st_ino, before.st_mtime_ns), (after.st_ino, after.st_mtime_ns))
        self.assertEqual(sorted(p.name for p in self.proofs.glob('*.svg')), ['ticket-0001.svg'])
        status, resp, raw = self.request('GET', '/proofs/ticket-0001.svg')
        self.assertEqual((status, raw), (200, GOOD))
        self.assertEqual(resp.getheader('Content-Type'), 'image/svg+xml')
        self.assertIn('sandbox', resp.getheader('Content-Security-Policy'))
        self.assertEqual(self.request('GET', '/proofs/ticket-0001.svg', token=None)[0], 401)

    def test_changed_payload_same_id_rejected(self):
        self.submit('ticket-0002')
        self.assertEqual(self.submit('ticket-0002', OTHER), (409, {'error': 'id_conflict'}))
        self.assertEqual(self.proof_path('ticket-0002').read_bytes(), GOOD)

    def test_cancelled_job_is_never_revived(self):
        self.submit('ticket-0003')
        status, body = self.jreq('POST', '/jobs/ticket-0003/cancel')
        self.assertEqual((status, body['ticket']['status']), (200, 'cancelled'))
        self.assertFalse(self.proof_path('ticket-0003').exists())
        self.assertEqual(self.request('GET', '/proofs/ticket-0003.svg')[0], 404)
        for _ in range(2):
            status, body = self.submit('ticket-0003')
            self.assertEqual((status, body['ticket']['status'], body['duplicate']), (200, 'cancelled', True))
            self.assertFalse(self.proof_path('ticket-0003').exists())
            self.restart()
        self.assertEqual(self.jreq('POST', '/jobs/missing-0003/cancel')[0], 404)

    def test_malicious_svg_rejected(self):
        for name, svg in MALICIOUS.items():
            with self.subTest(name):
                with self.assertRaises(UnsafeSvg): validate_svg(svg.encode())
                key = f'malicious-{name}'
                self.assertEqual(self.submit(key, svg.encode()), (422, {'error': 'unsafe_svg'}))
                self.assertIsNone(self.ticket(key))
        self.assertEqual(list(self.proofs.glob('*.svg')), [])

    def test_inert_svg_features_allowed(self):
        validate_svg(GOOD)
        validate_svg((S + f'<defs><clipPath id="c"><rect width="1" height="1"/></clipPath></defs>'
                      f'<image href="data:image/png;base64,{PNG}" clip-path="url(#c)"/><use xlink:href="#c"/></svg>').encode())


class HoldMode(ServiceCase):
    proof_mode = False

    def test_hold_mode_renders_nothing(self):
        status, body = self.submit('held-0001')
        self.assertEqual((status, body['ticket']['status'], body['ticket']['proof_available']), (201, 'held_for_qualification', False))
        self.assertEqual(list(self.proofs.glob('*.svg')), [])
        st = self.jreq('GET', '/status')[1]
        self.assertEqual((st['mode'], st['real_printing']), ('qualification_hold', False))


class Uncertainty(ServiceCase):
    def test_unknown_blocks_new_work(self):
        self.submit('ticket-0101')
        self.app.queue.mark_unknown('ticket-0101')
        self.assertEqual(self.submit('ticket-0102'), (423, {'error': 'output_uncertain'}))
        self.assertTrue(self.jreq('GET', '/status')[1]['blocked'])
        self.assertEqual(self.jreq('POST', '/jobs/ticket-0101/cancel'), (409, {'error': 'not_cancellable'}))
        status, body = self.submit('ticket-0101')
        self.assertEqual((status, body['ticket']['status']), (200, 'unknown'))
        self.assertIsNone(self.ticket('ticket-0102'))

    def test_startup_recovery_marks_in_flight_unknown(self):
        self.submit('ticket-0201'); self.submit('ticket-0202')
        with self.app.lock, self.app.queue.db:   # simulate a crash mid-transmission
            self.app.queue.db.execute("UPDATE tickets SET status='submitting' WHERE id='ticket-0202'")
        self.restart()
        self.assertEqual(self.ticket('ticket-0202')['status'], 'unknown')
        proof = self.ticket('ticket-0201')   # a rendered proof is not a paper delivery
        self.assertEqual((proof['status'], proof['proof_available']), ('proof_ready', True))
        st = self.jreq('GET', '/status')[1]
        self.assertEqual((st['blocked'], st['real_printing']), (True, False))
        self.assertEqual(self.submit('ticket-0203')[0], 423)

    def test_purge_keeps_locks_and_tombstones(self):
        self.submit('ticket-0301'); self.submit('ticket-0302')
        self.app.queue.mark_unknown('ticket-0302')
        self.clock.t += 25 * 3600
        self.app.maintenance()
        self.assertEqual(list(self.proofs.glob('*.svg')), [])
        a, b = self.ticket('ticket-0301'), self.ticket('ticket-0302')
        self.assertEqual((a['status'], a['proof_available'], a['payload_retained']), ('proof_ready', False, False))
        self.assertEqual((b['status'], b['payload_retained']), ('unknown', False))
        self.assertEqual(self.request('GET', '/proofs/ticket-0301.svg')[0], 404)
        status, body = self.submit('ticket-0301')            # tombstone still deduplicates
        self.assertEqual((status, body['duplicate']), (200, True))
        self.assertFalse(self.proof_path('ticket-0301').exists())
        self.assertEqual(self.submit('ticket-0301', OTHER)[0], 409)
        self.assertEqual(self.jreq('POST', '/purge', {'scope': 'all'}), (200, {'purged_proofs': 0, 'blocked': True}))
        self.restart()
        self.assertEqual(self.ticket('ticket-0302')['status'], 'unknown')

    def test_operator_purge_all_is_immediate(self):
        self.submit('ticket-0401')
        self.app.queue.record_input('press-0401', 'button')
        self.assertEqual(self.jreq('POST', '/purge', {'scope': 'all'}), (200, {'purged_proofs': 1, 'blocked': False}))
        self.assertFalse(self.proof_path('ticket-0401').exists())
        self.assertEqual(self.ticket('ticket-0401')['status'], 'proof_ready')
        self.assertEqual(self.jreq('GET', '/events')[1]['events'], [])
        self.assertEqual(self.jreq('POST', '/purge', {'scope': 'everything'})[0], 400)


class Inputs(ServiceCase):
    def test_outbox_dedup_freshness_and_expiry(self):
        s1, e1 = self.jreq('POST', '/inputs', {'id': 'press-0001', 'kind': 'button'})
        self.assertEqual((s1, e1['duplicate'], e1['event']['type'], e1['event']['kind']), (201, False, 'input', 'button'))
        s2, e2 = self.jreq('POST', '/inputs', {'id': 'press-0001', 'kind': 'button'})
        self.assertEqual((s2, e2['duplicate'], e2['event']['seq']), (200, True, e1['event']['seq']))
        self.assertEqual(self.jreq('POST', '/inputs', {'id': 'press-0001', 'kind': 'letter'})[0], 409)
        self.assertEqual(self.jreq('POST', '/inputs', {'id': 'press-0009', 'kind': 'gpio'})[0], 400)
        self.assertEqual(self.jreq('POST', '/inputs', {'id': 'press-0009', 'kind': 'button', 'cmd': 'x'})[0], 400)
        ev = self.jreq('GET', '/events?after=0')[1]
        self.assertEqual([e['id'] for e in ev['events']], ['press-0001'])
        self.clock.t += 11                                      # stale: no longer returned
        ev = self.jreq('GET', '/events?after=0')[1]
        self.assertEqual((ev['events'], ev['last_seq']), ([], e1['event']['seq']))
        s3, e3 = self.jreq('POST', '/inputs', {'id': 'press-0002', 'kind': 'letter'})
        self.assertGreater(e3['event']['seq'], e1['event']['seq'])
        self.assertEqual([e['id'] for e in self.jreq('GET', '/events?after=0')[1]['events']], ['press-0002'])
        self.assertEqual(self.jreq('GET', f'/events?after={e3["event"]["seq"]}')[1]['events'], [])
        for i in range(105): self.app.queue.record_input(f'bulk-{i:04d}', 'button')
        self.assertEqual(len(self.jreq('GET', '/events?after=0')[1]['events']), 100)
        self.clock.t += 86401
        self.app.maintenance()
        s4, e4 = self.jreq('POST', '/inputs', {'id': 'press-0001', 'kind': 'button'})
        self.assertEqual(s4, 201)
        self.assertGreater(e4['event']['seq'], e3['event']['seq'])   # sequence never reused

    def test_events_query_is_strict(self):
        self.assertEqual(self.request('GET', '/events?after=abc')[0], 400)
        self.assertEqual(self.request('GET', '/events?after=1&x=2')[0], 400)
        self.assertEqual(self.request('GET', '/status?x=1')[0], 400)


class Privacy(ServiceCase):
    def test_status_events_errors_and_logs_reveal_no_secrets(self):
        self.submit('ticket-0501'); self.jreq('POST', '/inputs', {'id': 'press-0501', 'kind': 'letter'})
        self.jreq('POST', '/jobs/ticket-0501/cancel'); self.submit('ticket-0502')
        st_code, _r, status_raw = self.request('GET', '/status')
        status = json.loads(status_raw)
        self.assertEqual(set(status), {'mode', 'real_printing', 'blocked', 'tickets', 'instance_id', 'display_ready', 'display_status'})
        self.assertIs(status['real_printing'], False)
        _s, _r, err_raw = self.request('POST', '/jobs', self.job(f'{VISITOR}!'))
        _s, _r, events_raw = self.request('GET', '/events')
        b64 = base64.b64encode(GOOD)
        for raw in (status_raw, events_raw, err_raw):
            self.assertNotIn(self.token.encode(), raw)
            self.assertNotIn(VISITOR.encode(), raw)
            self.assertNotIn(b64[:40], raw)
            self.assertNotIn(b'payload_b64', raw)
        logs = '\n'.join(self.logs)
        for secret in (self.token, VISITOR, 'ticket-0501', 'press-0501'):
            self.assertNotIn(secret, logs)
        self.assertTrue(logs)   # something was logged, just nothing private


class Lifecycle(unittest.TestCase):
    """pluginctl own-data functions only; never runs FPP scripts or signals other processes."""
    def setUp(self):
        run = f'{self._testMethodName}-{uuid.uuid4().hex[:10]}'
        self.media = QA_ROOT / run / 'media'
        self.addCleanup(shutil.rmtree, QA_ROOT / run, True)
        self.data = pluginctl.data_dir(self.media)
        ds.initialize_config(self.data)

    def test_data_symlinks_cannot_redirect_lifecycle(self):
        foreign = self.media.parent / 'foreign'; foreign.mkdir()
        link_media = self.media.parent / 'linked-media'; link_media.mkdir()
        (link_media / 'plugindata').symlink_to(foreign, target_is_directory=True)
        with self.assertRaises(ValueError): pluginctl.data_dir(link_media)
        own_link = self.media / 'plugindata' / 'another'
        own_link.symlink_to(foreign, target_is_directory=True)
        # The real own path is separately rejected even within the same base.
        import tempfile
        second = self.media.parent / 'second'; (second / 'plugindata').mkdir(parents=True)
        (second / 'plugindata' / ds.NAME).symlink_to(foreign, target_is_directory=True)
        with self.assertRaises(ValueError): pluginctl.data_dir(second)

    def test_install_is_idempotent_private_and_disabled(self):
        first = json.loads((self.data / 'settings.json').read_text())
        ds.initialize_config(self.data)
        second = json.loads((self.data / 'settings.json').read_text())
        self.assertEqual((first['api_token'], first['instance_id']), (second['api_token'], second['instance_id']))
        self.assertEqual((second['enabled'], second['real_printing']), (False, False))
        # No group/other access (exact bits may differ on the UNAS mount).
        self.assertEqual(os.stat(self.data / 'settings.json').st_mode & 0o077, 0)
        self.assertEqual(os.stat(self.data).st_mode & 0o077, 0)

    def test_stop_never_signals_an_unverified_pid(self):
        pid_file = self.data / ds.PID_FILE
        pid_file.write_text(json.dumps({'pid': os.getpid()}))
        self.assertFalse(pluginctl.is_our_worker(os.getpid(), self.data))
        self.assertEqual(pluginctl.stop(self.data), 0)          # no lock holder: stale PID file removed only
        self.assertFalse(pid_file.exists())
        pid_file.write_text(json.dumps({'pid': os.getpid()}))
        # Use a separate process, as the real worker does. SMB's flock semantics
        # may coalesce locks within one process, unlike local Linux flock.
        code = "import fcntl,os,sys; fd=os.open(sys.argv[1],os.O_RDWR|os.O_CREAT,0o600); fcntl.flock(fd,fcntl.LOCK_EX); print('locked',flush=True); sys.stdin.read(); os.close(fd)"
        child = subprocess.Popen([sys.executable, '-c', code, str(self.data / ds.LOCK_FILE)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), 'locked')
            with mock.patch('pluginctl.os.kill') as signal:
                self.assertEqual(pluginctl.stop(self.data), 1)
                signal.assert_not_called()
        finally:
            child.communicate('', timeout=10)
        self.assertTrue(pid_file.exists())

    def test_uninstall_retains_uncertain_evidence(self):
        q = tq.TicketQueue(self.data / ds.DB_NAME)
        q.enqueue('ticket-0601', GOOD); q.mark_unknown('ticket-0601'); q.close()
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('FPP_PLUGIN_REINSTALL', None)
            self.assertEqual(pluginctl.uninstall(self.data, None), 2)
            self.assertTrue((self.data / ds.DB_NAME).exists())
            os.environ['FPP_PLUGIN_REINSTALL'] = '1'
            self.assertEqual(pluginctl.uninstall(self.data, None), 0)
            self.assertTrue((self.data / 'settings.json').exists())

    def test_uninstall_removes_resolved_own_data(self):
        q = tq.TicketQueue(self.data / ds.DB_NAME)
        q.enqueue('ticket-0701', GOOD); q.close()
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('FPP_PLUGIN_REINSTALL', None)
            self.assertEqual(pluginctl.uninstall(self.data, None), 0)
            self.assertFalse(self.data.exists())
            self.assertEqual(pluginctl.uninstall(self.data, None), 0)   # idempotent


if __name__ == '__main__':
    unittest.main()
