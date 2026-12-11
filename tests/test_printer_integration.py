"""Fake-transport tests for the physical (bench) job workflow.

No real USB, sysfs, device node, network or hardware is touched. Every transport here is
either FakeTransport (contract mimic) or the real BocaUsbTransport driven by
test_usb_transport.FakeOs. VID/PID/serial are obvious placeholders, not qualification
data. Passing these tests says nothing about a physical printer or presenter.

State fixtures live under ../qa (UNAS); proof dirs under the launch export test-artifacts
directory, exactly like test_device_service. Override with SANTALINK_QA_DIR /
SANTALINK_ARTIFACT_DIR. Run from the plugin directory:
    python3 -m unittest tests.test_printer_integration -v
"""
import base64, dataclasses, errno, hashlib, http.client, json, logging, os, shutil, sqlite3, sys, threading, time, unittest, uuid
from pathlib import Path
from unittest import mock

PLUGIN = Path(__file__).resolve().parent.parent
TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(PLUGIN)); sys.path.insert(0, str(TESTS))
import device_service as ds          # noqa: E402
import ticket_queue as tq            # noqa: E402
import usb_transport as ut           # noqa: E402
from fgl_image import encode_ticket, bitmap_to_bmp   # noqa: E402
import test_usb_transport as tut     # noqa: E402  (FakeOs only)

QA_ROOT = Path(os.environ.get('SANTALINK_QA_DIR', PLUGIN.parent / 'qa')) / 'fpp-santalink-tests'
ARTIFACT_ROOT = Path(os.environ.get('SANTALINK_ARTIFACT_DIR', '/Volumes/Studio/Exports/SantaLink-Launch-20261212/test-artifacts'))

PAYLOAD = encode_ticket(16, 8, b'\xaa' * 16, dpi=203, stock_width_mm=80.0, stock_length_mm=150.0)
OTHER = encode_ticket(16, 8, b'\x55' * 16, dpi=203, stock_width_mm=80.0, stock_length_mm=150.0)
SVG = (b'<?xml version="1.0" encoding="UTF-8"?>\n<svg xmlns="http://www.w3.org/2000/svg" width="400" height="200" '
       b'viewBox="0 0 400 200"><rect width="400" height="200" fill="#c00"/></svg>')
PROFILE = ut.PrinterProfile(device_path='/dev/usb/lp0', vendor_id='f00d', product_id='beef', serial='FAKE-SERIAL-0001',
                            status_mode='s91', status_mode_qualified=True, dpi=203, stock_width_mm=80.0,
                            stock_length_mm=150.0, qualification_ref='fake-only')
PROFILE_JSON = dict(device_path='/dev/usb/lp0', vendor_id='f00d', product_id='beef', serial='FAKE-SERIAL-0001',
                    status_mode='s91', status_mode_qualified=True, dpi=203, stock_width_mm=80.0, stock_length_mm=150.0,
                    qualification_ref='fake-only', operator_qualified=True, readback_qualified=True, presenter_qualified=True)
STATUS_KEYS = {'mode', 'real_printing', 'blocked', 'tickets', 'instance_id', 'display_ready', 'display_status'}

EV_PRINTED = {'printed_ack': True, 'presenter_waiting': False, 'presenter_removed': False, 'unknown_codes': ()}
EV_WAITING = {'printed_ack': True, 'presenter_waiting': True, 'presenter_removed': False, 'unknown_codes': ()}
EV_REMOVED = {'printed_ack': True, 'presenter_waiting': False, 'presenter_removed': True, 'unknown_codes': ()}
SCENARIOS = {'printed': ([EV_PRINTED], ut.PRINTED, 'presentation_not_observed'),
             'presented': ([EV_PRINTED, EV_WAITING], ut.PRESENTED, 'removal_not_observed'),
             'removed': ([EV_PRINTED, EV_WAITING, EV_REMOVED], ut.REMOVED, 'removal_observed')}


def setUpModule():
    if not QA_ROOT.parent.parent.is_dir() or not ARTIFACT_ROOT.parent.parent.is_dir():
        raise unittest.SkipTest('QA (UNAS) or launch export volume not mounted; refusing other locations')
    QA_ROOT.mkdir(parents=True, exist_ok=True); ARTIFACT_ROOT.mkdir(parents=True, exist_ok=True)


class Clock:
    def __init__(self, t=1_800_000_000.0): self.t = t
    def __call__(self): return self.t


class Capture(logging.Handler):
    def __init__(self, sink): super().__init__(); self.sink = sink
    def emit(self, record): self.sink.append(record.getMessage())


# --- fake transport (contract mimic of usb_transport.BocaUsbTransport) ------------------
class FakeSession:
    def __init__(self, t): self.t, self.used = t, False
    def __enter__(self): return self
    def __exit__(self, *_a): self.t.closed += 1

    def print_ticket(self, job_id, payload, on_intent, *, on_evidence=None):
        t = self.t
        if self.used: raise ut.SessionClosed()
        self.used = True
        plen = len(payload)

        def refused(reason): return ut.TicketResult(ut.REFUSED, reason, False, 0, plen)

        def unknown(reason, sent): return ut.TicketResult(ut.UNKNOWN, reason, True, sent, plen, paper_ambiguous=True)
        if not ut.validate_fgl_payload(payload, t.profile): return refused('invalid_payload')
        if t.before_intent: t.before_intent()                # races during preflight
        if t.preflight_reason: return refused(t.preflight_reason)
        try:
            ok = on_intent(job_id, hashlib.sha256(payload).hexdigest())
        except Exception:
            return refused('intent_failed')
        if ok is not True: return refused('intent_refused')
        if t.after_intent: t.after_intent()                  # point of no return
        s = t.scenario
        if s == 'raise_after_intent':
            t.sent.append(payload[:40]); raise OSError(errno.EIO, 'simulated')
        if s == 'partial':
            t.sent.append(payload[:40]); return unknown('disconnected', 40)
        t.sent.append(payload)
        events, outcome, reason = SCENARIOS[s]
        for ev in events:
            try:
                rec = on_evidence(dict(ev)) if on_evidence else True
            except Exception:
                rec = False
            if rec is not True: return unknown('evidence_not_recorded', plen)
            if t.on_evidence_hook: t.on_evidence_hook(ev)
        return ut.TicketResult(outcome, reason, True, plen, plen, printed_ack=True,
                               presented=s in ('presented', 'removed'), removed=s == 'removed',
                               lease_releasable=s == 'removed')


class FakeTransport:
    def __init__(self, profile=PROFILE):
        self.enabled, self.profile = True, profile
        self.opens = self.closed = 0
        self.open_error = self.preflight_reason = None
        self.before_intent = self.after_intent = self.on_evidence_hook = None
        self.scenario = 'removed'
        self.sent = []                                       # ticket bytes "accepted", per session

    def open_session(self):
        self.opens += 1
        if self.open_error: raise self.open_error
        return FakeSession(self)


def real_transport(fake):
    return ut.BocaUsbTransport(PROFILE, enabled=True, os_adapter=fake, status_timeout=5, write_timeout=10,
                               evidence_timeout=30, drain_window=0.2, settle_window=0.2)


# --- base ---------------------------------------------------------------------------------
class Base(unittest.TestCase):
    bench = True

    def setUp(self):
        run = f'{self._testMethodName}-{uuid.uuid4().hex[:10]}'
        self.data = QA_ROOT / run / 'plugindata' / 'fpp-santalink'
        self.proofs = ARTIFACT_ROOT / run
        self.addCleanup(shutil.rmtree, QA_ROOT / run, True)
        self.addCleanup(shutil.rmtree, self.proofs, True)
        ds.initialize_config(self.data)
        self.token = json.loads((self.data / 'settings.json').read_text())['api_token']
        self.clock, self.mono, self.transport = Clock(), Clock(500.0), FakeTransport()
        self.logs = []
        h = Capture(self.logs); ds.log.addHandler(h); ds.log.setLevel(logging.DEBUG)
        self.addCleanup(ds.log.removeHandler, h)
        self.app = self.make_app()

    def tearDown(self):
        self.app.close()

    def make_app(self, **kw):
        opts = dict(proof_mode=False, clock=self.clock, monotonic=self.mono, transport=self.transport, start_worker=False)
        if self.bench: opts.update(bench_print=True, printer_profile=PROFILE)
        opts.update(kw)
        return ds.DeviceApp(self.data, self.proofs, **opts)

    def restart(self, **kw):
        self.app.close(); self.app = self.make_app(**kw)

    @staticmethod
    def body(key, payload=PAYLOAD, sha=None, fmt='fgl_bitmap', **extra):
        return dict(id=key, payload_b64=base64.b64encode(payload).decode(),
                    sha256=sha or hashlib.sha256(payload).hexdigest(), format=fmt, **extra)

    def submit(self, key, payload=PAYLOAD, **kw):
        return self.app.submit_job(self.body(key, payload, **kw))

    def http_err(self, status, code, fn, *a, **kw):
        with self.assertRaises(ds.HttpError) as cm: fn(*a, **kw)
        self.assertEqual((cm.exception.status, cm.exception.code), (status, code))

    def run_worker(self):
        return self.app.worker.run_once()

    def ticket(self, key):
        return self.app.queue.get(key)

    def lease(self):
        return self.app.queue.lease_job()


# --- happy path -----------------------------------------------------------------------------
class Workflow(Base):
    def test_accepted_fgl_queued_intent_printed_presented_removed(self):
        key = 'fgl-job-0001'
        status, body = self.submit(key)
        self.assertEqual((status, body['ticket']['status'], body['ticket']['format'], body['duplicate'], body['renewed']),
                         (201, 'queued', 'fgl_bitmap', False, False))
        self.assertTrue(body['ticket']['payload_retained'])
        self.assertEqual(self.transport.opens, 0)            # enqueue never opens a device
        seen = []

        def at_intent():
            t = self.ticket(key); seen.append(('intent', t['status'], t['payload_retained'], self.lease()))
        self.transport.after_intent = at_intent
        self.transport.on_evidence_hook = lambda ev: seen.append(('ev', self.ticket(key)['status'], self.lease()))
        self.assertEqual(self.run_worker(), ut.REMOVED)
        self.assertEqual(seen, [('intent', 'submitting', False, key), ('ev', 'printed', key),
                                ('ev', 'presented', key), ('ev', 'removed', key)])
        t = self.ticket(key)
        self.assertEqual((t['status'], t['reason'], t['payload_retained']), ('removed', 'removal_observed', False))
        self.assertEqual(t['evidence'], {'printed_ack': True, 'presented': True, 'removed': True})
        self.assertIsNone(self.lease())
        self.assertEqual((self.transport.sent, self.transport.opens, self.transport.closed), ([PAYLOAD], 1, 1))
        st = self.app.status()
        self.assertEqual((st['mode'], st['real_printing'], st['blocked']), ('bench_print', True, False))
        self.assertEqual(st['printer'], {'block_reason': None, 'presenter_lease_job': None,
                                         'readback_qualification': ut.READBACK_QUALIFICATION})
        raw = json.dumps(st)
        self.assertNotIn(base64.b64encode(PAYLOAD).decode()[:40], raw)
        self.assertNotIn('payload_b64', raw); self.assertNotIn('FAKE-SERIAL', raw)
        self.assertIsNone(self.run_worker())
        self.assertEqual(len(self.transport.sent), 1)
        logs = '\n'.join(self.logs)
        self.assertTrue(logs); self.assertNotIn(key, logs); self.assertNotIn(t['digest'], logs)

    def test_real_usb_transport_with_fake_os(self):
        fake = tut.FakeOs(); fake.after_payload = [(0.5, b'\x06'), (1.0, b'\x17'), (5.0, b'\x16')]
        self.restart(transport=real_transport(fake))
        self.submit('usb-job-0001')
        self.assertEqual(self.run_worker(), ut.REMOVED)
        self.assertEqual(fake.payload_bytes(), PAYLOAD)
        t = self.ticket('usb-job-0001')
        self.assertEqual((t['status'], t['evidence']['removed']), ('removed', True))
        self.assertIsNone(self.lease())

    def test_background_thread_processes_one_job(self):
        self.restart(start_worker=True)
        self.submit('fgl-thread-01')
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and self.ticket('fgl-thread-01')['status'] != 'removed':
            time.sleep(0.02)
        self.assertEqual(self.ticket('fgl-thread-01')['status'], 'removed')
        self.assertEqual(self.transport.sent, [PAYLOAD])


# --- disabled / qualification gates ----------------------------------------------------------
class Disabled(Base):
    bench = False

    def test_hold_and_proof_modes_reject_fgl_and_never_open(self):
        for kw in ({}, {'proof_mode': True}):
            self.restart(**kw)
            self.http_err(409, 'physical_output_unavailable', self.submit, 'fgl-hold-0001')
            self.assertIsNone(self.ticket('fgl-hold-0001'))
            self.assertIsNone(self.app.worker)
            st = self.app.status()
            self.assertEqual(set(st), STATUS_KEYS)
            self.assertIs(st['real_printing'], False)
            self.assertEqual(st['mode'], 'proof' if kw else 'qualification_hold')
        self.assertEqual(list(self.proofs.glob('*.svg')), [])
        self.assertEqual(self.transport.opens, 0)

    def test_bench_requires_qualified_profile_and_enabled_transport(self):
        with self.assertRaises(ds.ConfigError):
            self.make_app(proof_mode=True, bench_print=True, printer_profile=PROFILE)
        for prof in (None, ut.PrinterProfile(device_path='/dev/usb/lp0'),
                     dataclasses.replace(PROFILE, status_mode_qualified=False),
                     dataclasses.replace(PROFILE, status_mode=None)):
            with self.assertRaises(ds.ConfigError): self.make_app(bench_print=True, printer_profile=prof)
        off = FakeTransport(); off.enabled = False
        with self.assertRaises(ds.ConfigError): self.make_app(bench_print=True, printer_profile=PROFILE, transport=off)
        with self.assertRaises(ds.ConfigError): self.make_app(bench_print=True, printer_profile=PROFILE, transport=None)
        app = self.make_app(bench_print=1, printer_profile=PROFILE)   # only the literal True selects bench
        try:
            self.assertEqual((app.mode, app.physical, app.worker), ('qualification_hold', False, None))
        finally:
            app.close()
        self.assertEqual((self.transport.opens, off.opens), (0, 0))

    def test_install_and_settings_never_select_bench(self):
        cfg = json.loads((self.data / 'settings.json').read_text())
        cfg.update(real_printing=True, transport='usb', bench_print=True, enabled=True)
        ds.atomic_write(self.data / 'settings.json', json.dumps(cfg).encode(), 0o600)
        self.restart()
        self.assertEqual((self.app.mode, self.app.status()['real_printing']), ('qualification_hold', False))
        cfg = ds.initialize_config(self.data)
        self.assertEqual((cfg['real_printing'], cfg['transport']), (False, 'disabled'))
        self.assertFalse((self.data / ds.PRINTER_PROFILE).exists())
        self.assertEqual(self.transport.opens, 0)

    def test_cli_refuses_mixed_modes_and_unqualified_profile_before_transport(self):
        old_umask = os.umask(0o077); os.umask(old_umask)
        self.addCleanup(os.umask, old_umask)
        env = {k: v for k, v in os.environ.items() if k != 'LOGDIR'}
        with mock.patch.object(ds.ut, 'BocaUsbTransport') as ctor, mock.patch.object(ds, 'DeviceApp') as app_ctor, \
                mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(ds.main(['--data', str(self.data), '--proof', '--bench-print']), 2)
            self.assertEqual(ds.main(['--data', str(self.data), '--printer-profile', str(self.data / 'x.json')]), 2)
            self.assertEqual(ds.main(['--data', str(self.data), '--bench-print']), 2)   # no profile file
            ds.atomic_write(self.data / ds.PRINTER_PROFILE,
                            json.dumps(dict(PROFILE_JSON, presenter_qualified=False)).encode(), 0o600)
            self.assertEqual(ds.main(['--data', str(self.data), '--bench-print']), 2)   # incomplete qualification
            ctor.assert_not_called(); app_ctor.assert_not_called()

    def test_profile_loader_is_strict_and_private(self):
        path = self.data / ds.PRINTER_PROFILE

        def write(obj, mode=0o600):
            if path.exists() or path.is_symlink(): path.unlink()
            ds.atomic_write(path, json.dumps(obj).encode(), mode)
        write(PROFILE_JSON)
        self.assertEqual(ds.load_printer_profile(path), PROFILE)
        bad = [{k: v for k, v in PROFILE_JSON.items() if k != a} for a in ds.PROFILE_ATTESTATIONS]
        bad += [dict(PROFILE_JSON, operator_qualified='true'), dict(PROFILE_JSON, status_mode_qualified=False),
                dict(PROFILE_JSON, gpio=17), {k: v for k, v in PROFILE_JSON.items() if k != 'serial'},
                dict(PROFILE_JSON, vendor_id='F00D'), dict(PROFILE_JSON, status_mode='s92'), [PROFILE_JSON]]
        with mock.patch.object(ds.ut, 'BocaUsbTransport') as ctor:
            for obj in bad:
                with self.subTest(obj=str(obj)[:60]):
                    write(obj)
                    with self.assertRaises(ds.ConfigError) as cm: ds.build_bench_transport(path)
                    self.assertNotIn('FAKE-SERIAL', str(cm.exception))
            ctor.assert_not_called()
            write(PROFILE_JSON)
            ds.build_bench_transport(path)
            ctor.assert_called_once_with(PROFILE, enabled=True, await_removal=True)
        write(PROFILE_JSON, 0o644)
        if os.stat(path).st_mode & 0o077:      # the share honours mode bits (as test_device_service assumes)
            with self.assertRaises(ds.ConfigError): ds.load_printer_profile(path)
        write(PROFILE_JSON)
        link = self.data / 'profile-link.json'; link.symlink_to(path)
        with self.assertRaises(ds.ConfigError): ds.load_printer_profile(link)


# --- validation --------------------------------------------------------------------------------
class Validation(Base):
    def test_bad_digest_bitmap_and_fields_rejected(self):
        self.http_err(422, 'digest_mismatch', self.submit, 'fgl-bad-0001', sha=hashlib.sha256(OTHER).hexdigest())
        self.http_err(422, 'invalid_fgl_bitmap', self.submit, 'fgl-bad-0002', b'<SP0,0><bmp><G5>BMxyz<p>')
        wide = bitmap_to_bmp(700, 1, b'\0' * 88)                # wider than 80mm @203dpi
        self.http_err(422, 'invalid_fgl_bitmap', self.submit, 'fgl-bad-0003',
                      b'<SP0,0><bmp><G' + str(len(wide)).encode() + b'>' + wide + b'<p>')
        self.http_err(422, 'invalid_fgl_bitmap', self.submit, 'fgl-bad-0004', SVG)
        self.http_err(422, 'invalid_fgl_bitmap', self.submit, 'fgl-bad-0005', PAYLOAD + b'<p>')
        for v in (0, 11, True, 5.0, '5', None):
            self.http_err(400, 'invalid_valid_for_seconds', self.submit, 'fgl-bad-0006', valid_for_seconds=v)
        self.http_err(400, 'unexpected_fields', self.app.submit_job, dict(self.body('fgl-bad-0007'), device_path='/dev/usb/lp0'))
        self.http_err(400, 'unexpected_fields', self.app.submit_job, self.body('fgl-bad-0008', SVG, fmt='proof_svg', valid_for_seconds=5))
        self.http_err(400, 'invalid_id', self.submit, 'bad id/../x')
        self.http_err(413, 'payload_too_large', self.app.submit_job,
                      dict(self.body('fgl-bad-0009'), payload_b64='A' * (4 * ((ds.FGL_MAX_PAYLOAD + 2) // 3) + 4)))
        self.assertEqual(self.app.status()['tickets'], [])
        self.assertEqual(self.transport.opens, 0)


# --- races and authorization leases ------------------------------------------------------------------
class Races(Base):
    def test_cancel_during_preflight_sends_zero_payload(self):
        key = 'fgl-cancel-01'
        self.submit(key)
        self.transport.before_intent = lambda: self.app.cancel_job(key)
        self.assertEqual(self.run_worker(), 'refused')
        self.assertEqual(self.transport.sent, [])
        t = self.ticket(key)
        self.assertEqual((t['status'], t['payload_retained']), ('cancelled', False))
        self.assertIsNone(self.lease())
        self.transport.before_intent = None
        status, body = self.submit(key)                       # never revived
        self.assertEqual((status, body['ticket']['status'], body['renewed']), (200, 'cancelled', False))
        self.assertIsNone(self.run_worker())
        self.assertEqual((self.transport.opens, self.transport.sent), (1, []))

    def test_cancel_after_intent_is_refused(self):
        key = 'fgl-cancel-02'
        self.submit(key)
        errors = []

        def try_cancel():
            try: self.app.cancel_job(key)
            except ds.HttpError as e: errors.append((e.status, e.code))
        self.transport.after_intent = try_cancel
        self.assertEqual(self.run_worker(), ut.REMOVED)
        self.assertEqual(errors, [(409, 'not_cancellable')])
        self.assertEqual(self.transport.sent, [PAYLOAD])

    def test_lease_expiry_means_no_send_until_fresh_authorization(self):
        key = 'fgl-lease-01'
        self.submit(key, valid_for_seconds=5)
        self.mono.t += 5.0                                    # expired exactly at the deadline
        self.assertIsNone(self.run_worker())
        t = self.ticket(key)
        self.assertEqual((t['status'], t['reason'], t['payload_retained']), ('held', 'authorization_expired', True))
        self.assertIsNone(self.run_worker())
        self.assertEqual(self.transport.opens, 0)
        status, body = self.submit(key, valid_for_seconds=10)  # explicit rearm
        self.assertEqual((status, body['ticket']['status'], body['renewed']), (200, 'queued', True))

        def expire(): self.mono.t += 10.0
        self.transport.before_intent = expire                 # expires during preflight
        self.assertEqual(self.run_worker(), 'refused')
        self.assertEqual(self.transport.sent, [])
        self.assertEqual((self.ticket(key)['status'], self.ticket(key)['reason']), ('held', 'authorization_expired'))
        self.assertIsNone(self.lease())
        self.transport.before_intent = None
        self.assertTrue(self.submit(key)[1]['renewed'])       # default 5s
        self.mono.t += 4.9
        self.assertEqual(self.run_worker(), ut.REMOVED)
        self.assertEqual(self.transport.sent, [PAYLOAD])
        status, body = self.submit(key)
        self.assertEqual((status, body['ticket']['status'], body['renewed']), (200, 'removed', False))

    def test_lease_is_measured_from_request_receipt(self):
        self.app.submit_job(self.body('fgl-lease-02', valid_for_seconds=5), received=self.mono() - 4.5)
        self.mono.t += 0.5
        self.assertIsNone(self.run_worker())
        self.assertEqual(self.ticket('fgl-lease-02')['status'], 'held')
        self.assertEqual(self.transport.opens, 0)

    def test_preflight_refusal_is_held_until_explicit_rearm(self):
        key = 'fgl-paper-01'
        self.submit(key)
        self.transport.preflight_reason = 'low_paper'
        self.assertEqual(self.run_worker(), 'refused')
        t = self.ticket(key)
        self.assertEqual((t['status'], t['reason'], t['payload_retained']), ('held', 'low_paper', True))
        for _ in range(3): self.assertIsNone(self.run_worker())   # no tight loop
        self.assertEqual((self.transport.opens, self.transport.sent), (1, []))
        self.transport.preflight_reason = None
        self.assertTrue(self.submit(key)[1]['renewed'])
        self.assertEqual(self.run_worker(), ut.REMOVED)
        self.assertEqual((self.transport.opens, self.transport.sent), (2, [PAYLOAD]))

    def test_session_open_refusal_is_definite_hold(self):
        self.submit('fgl-open-0001')
        self.transport.open_error = ut.IdentityError('identity_mismatch')
        self.assertEqual(self.run_worker(), 'refused')
        t = self.ticket('fgl-open-0001')
        self.assertEqual((t['status'], t['reason']), ('held', 'identity_mismatch'))
        self.assertIsNone(self.lease()); self.assertEqual(self.transport.sent, [])
        self.assertIsNone(self.run_worker())


# --- idempotency -------------------------------------------------------------------------------------
class Idempotency(Base):
    def test_duplicate_never_second_ticket_and_different_hash_conflicts(self):
        key = 'fgl-dup-0001'
        self.assertEqual(self.submit(key)[0], 201)
        status, body = self.submit(key)
        self.assertEqual((status, body['duplicate'], body['renewed'], body['ticket']['status']), (200, True, True, 'queued'))
        self.http_err(409, 'id_conflict', self.submit, key, OTHER)
        self.http_err(409, 'id_conflict', self.app.submit_job, self.body(key, SVG, fmt='proof_svg'))
        self.http_err(409, 'id_conflict', self.app.submit_job, self.body(key, PAYLOAD, fmt='proof_svg'))
        self.http_err(423, 'printer_busy', self.submit, 'fgl-dup-0002')   # one physical job at a time
        self.assertEqual(self.run_worker(), ut.REMOVED)
        for _ in range(2):
            status, body = self.submit(key)
            self.assertEqual((status, body['renewed'], body['ticket']['status']), (200, False, 'removed'))
            self.assertIsNone(self.run_worker())
        self.http_err(409, 'id_conflict', self.submit, key, OTHER)
        self.assertEqual((self.transport.opens, self.transport.sent), (1, [PAYLOAD]))
        self.assertEqual(self.submit('fgl-dup-0002')[0], 201)            # presenter emptied: next allowed


# --- uncertainty ---------------------------------------------------------------------------------------
class Uncertainty(Base):
    def assert_locked(self, key, status='unknown'):
        self.assertEqual(self.ticket(key)['status'], status)
        self.assertEqual(self.lease(), key)
        self.assertTrue(self.app.status()['blocked'])

    def test_partial_write_after_intent_unknown_survives_restart_purge_install(self):
        key = 'fgl-unk-0001'
        self.transport.scenario = 'partial'
        self.submit(key)
        self.assertEqual(self.run_worker(), ut.UNKNOWN)
        self.assertEqual(self.ticket(key)['reason'], 'disconnected')
        self.assertEqual(self.transport.sent, [PAYLOAD[:40]])
        self.assert_locked(key)
        self.http_err(423, 'output_uncertain', self.submit, 'fgl-unk-0002')
        self.http_err(409, 'not_cancellable', self.app.cancel_job, key)
        self.restart(); self.assert_locked(key)
        self.clock.t += 25 * 3600
        self.assertTrue(self.app.purge({'scope': 'all'})['blocked'])
        self.app.maintenance(); self.assert_locked(key)
        ds.initialize_config(self.data); self.restart(); self.assert_locked(key)
        status, body = self.submit(key)                       # identical delivery cannot revive it
        self.assertEqual((status, body['renewed'], body['ticket']['status']), (200, False, 'unknown'))
        self.http_err(423, 'output_uncertain', self.submit, 'fgl-unk-0003')
        self.http_err(423, 'output_uncertain', self.app.submit_job, self.body('proof-unk-01', SVG, fmt='proof_svg'))
        self.assertIsNone(self.run_worker())
        self.assertEqual(self.transport.opens, 1)

    def test_exception_after_intent_is_unknown(self):
        self.transport.scenario = 'raise_after_intent'
        self.submit('fgl-unk-0101')
        self.assertEqual(self.run_worker(), 'error')
        self.assertEqual(self.ticket('fgl-unk-0101')['reason'], 'worker_exception')
        self.assert_locked('fgl-unk-0101')
        self.restart(); self.assert_locked('fgl-unk-0101')

    def test_evidence_persistence_failure_is_unknown(self):
        self.submit('fgl-unk-0201')
        with mock.patch.object(self.app.queue, 'record_evidence', side_effect=sqlite3.OperationalError('disk I/O error')):
            self.assertEqual(self.run_worker(), ut.UNKNOWN)
        self.assertEqual(self.ticket('fgl-unk-0201')['reason'], 'evidence_not_recorded')
        self.assert_locked('fgl-unk-0201')

    def test_real_transport_partial_write_unknown_survives_restart(self):
        fake = tut.FakeOs(); fake.write_plan = [len(ut.STATUS_QUERY), 40, OSError(errno.EIO, 'x')]
        self.restart(transport=real_transport(fake))
        self.submit('usb-unk-0001')
        self.assertEqual(self.run_worker(), ut.UNKNOWN)
        self.assertEqual(fake.payload_bytes(), PAYLOAD[:40])
        self.assert_locked('usb-unk-0001')
        self.restart(transport=real_transport(fake))
        self.assert_locked('usb-unk-0001')
        self.assertIsNone(self.run_worker())
        self.assertEqual(fake.payload_bytes(), PAYLOAD[:40])  # never resent


# --- presenter lease ----------------------------------------------------------------------------------
class Presenter(Base):
    def test_presented_without_removal_blocks_next_and_restart_makes_unknown(self):
        key = 'fgl-pres-0001'
        self.transport.scenario = 'presented'
        self.submit(key)
        self.assertEqual(self.run_worker(), ut.PRESENTED)
        t = self.ticket(key)
        self.assertEqual((t['status'], t['evidence']['presented'], t['evidence']['removed']), ('presented', True, False))
        self.assertEqual(self.lease(), key)
        self.http_err(423, 'presenter_occupied', self.submit, 'fgl-pres-0002')
        st = self.app.status()
        self.assertEqual((st['blocked'], st['printer']['block_reason'], st['printer']['presenter_lease_job']),
                         (True, 'presenter_occupied', key))
        self.assertIsNone(self.run_worker())
        self.restart()
        self.assertEqual((self.ticket(key)['status'], self.ticket(key)['reason']), ('unknown', 'restart_in_flight'))
        self.assertEqual(self.lease(), key)
        self.http_err(423, 'output_uncertain', self.submit, 'fgl-pres-0002')
        self.assertEqual(self.transport.sent, [PAYLOAD])

    def test_printed_only_keeps_lease(self):
        self.transport.scenario = 'printed'
        self.submit('fgl-pres-0101')
        self.assertEqual(self.run_worker(), ut.PRINTED)
        self.assertEqual((self.ticket('fgl-pres-0101')['status'], self.lease()), ('printed', 'fgl-pres-0101'))
        self.http_err(423, 'presenter_occupied', self.submit, 'fgl-pres-0102')

    def test_removed_releases_only_its_exact_job(self):
        self.submit('fgl-pres-a001'); self.assertEqual(self.run_worker(), ut.REMOVED)
        self.transport.scenario = 'presented'
        self.submit('fgl-pres-b001'); self.assertEqual(self.run_worker(), ut.PRESENTED)
        removed = ut.TicketResult(ut.REMOVED, 'removal_observed', True, 10, 10, printed_ack=True, presented=True,
                                  removed=True, lease_releasable=True)
        self.app.queue.finish('fgl-pres-a001', removed)
        self.assertFalse(self.app.queue.record_evidence('fgl-pres-a001', EV_REMOVED))
        self.assertEqual(self.lease(), 'fgl-pres-b001')
        self.assertEqual(self.ticket('fgl-pres-b001')['status'], 'presented')


# --- opt-in removal monitor (real transport, MonitorOs fake clock) -------------------------------------
def monitor_transport(fake):
    return ut.BocaUsbTransport(PROFILE, enabled=True, os_adapter=fake, status_timeout=5, write_timeout=10,
                               evidence_timeout=60, drain_window=0.2, settle_window=0.2, await_removal=True)


class RemovalMonitor(Base):
    def test_late_removal_releases_exact_lease_without_second_send(self):
        key = 'mon-late-0001'
        fake = tut.MonitorOs(); start = fake.now
        fake.after_payload = [(0.5, b'\x06'), (1.0, b'\x17'), (110.0, b'\x16')]
        self.restart(transport=monitor_transport(fake))
        self.submit(key)
        during = []

        def at_90s():                                          # runs on the worker thread, mid-wait
            during.append((self.ticket(key)['status'], self.lease(), self.app.status()['blocked'],
                           self.app.status()['printer']['block_reason'], fake.write_attempts))
            during.append(self.app.worker.run_once())          # no re-entry: one physical job
            during.append(self.app.queue.next_physical(self.mono()))
            try: self.submit('mon-late-0002')
            except ds.HttpError as e: during.append((e.status, e.code))
        fake.hooks.append((start + 90, at_90s))
        self.assertEqual(self.run_worker(), ut.REMOVED)
        writes_at_90 = during[0][4]
        self.assertEqual(during, [('presented', key, True, 'presenter_occupied', writes_at_90), None, None,
                                  (423, 'presenter_occupied')])
        self.assertEqual(fake.write_attempts, writes_at_90)   # nothing written while waiting
        t = self.ticket(key)
        self.assertEqual((t['status'], t['reason'], t['evidence']['removed']), ('removed', 'removal_observed', True))
        self.assertIsNone(self.lease())
        self.assertEqual(fake.payload_bytes(), PAYLOAD)
        self.assertIsNone(self.run_worker())
        self.assertEqual(self.submit('mon-late-0002')[0], 201)  # only the exact removal frees the presenter

    def test_stop_while_waiting_keeps_lease_and_restart_is_unknown(self):
        key = 'mon-stop-0001'
        fake = tut.MonitorOs(); start = fake.now
        fake.after_payload = [(0.5, b'\x06'), (1.0, b'\x17')]
        self.restart(transport=monitor_transport(fake))
        self.submit(key)
        out = []
        th = threading.Thread(target=lambda: out.append(self.run_worker()), daemon=True); th.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and fake.now - start < 120:
            time.sleep(0.01)
        self.assertGreaterEqual(fake.now - start, 120)          # well past the 60s window
        self.assertEqual((self.ticket(key)['status'], self.lease()), ('presented', key))
        self.assertTrue(self.app.worker.stop())                 # invokes transport.request_stop()
        th.join(5); self.assertFalse(th.is_alive())
        self.assertEqual(out, [ut.PRESENTED])
        t = self.ticket(key)
        self.assertEqual((t['status'], t['reason'], self.lease()), ('presented', 'monitor_stopped', key))
        self.http_err(423, 'presenter_occupied', self.submit, 'mon-stop-0002')
        self.restart()
        self.assertEqual((self.ticket(key)['status'], self.ticket(key)['reason'], self.lease()),
                         ('unknown', 'restart_in_flight', key))
        self.http_err(423, 'output_uncertain', self.submit, 'mon-stop-0002')
        self.assertEqual(fake.payload_bytes(), PAYLOAD)

    def test_disconnect_while_waiting_unknown_survives_restart(self):
        key = 'mon-disc-0001'
        fake = tut.MonitorOs(); start = fake.now
        fake.after_payload = [(0.5, b'\x06'), (1.0, b'\x17')]
        fake.hooks.append((start + 100, lambda: setattr(fake, 'disconnected', True)))
        self.restart(transport=monitor_transport(fake))
        self.submit(key)
        self.assertEqual(self.run_worker(), ut.UNKNOWN)
        t = self.ticket(key)
        self.assertEqual((t['status'], t['reason'], self.lease()), ('unknown', 'disconnected', key))
        self.restart(transport=monitor_transport(tut.MonitorOs()))
        self.assertEqual((self.ticket(key)['status'], self.lease()), ('unknown', key))
        self.assertTrue(self.app.status()['blocked'])
        self.assertIsNone(self.run_worker())
        self.http_err(423, 'output_uncertain', self.submit, 'mon-disc-0002')
        self.assertEqual(fake.payload_bytes(), PAYLOAD)

    def test_worker_stop_requests_transport_stop_and_refuses_unsent_job(self):
        key = 'mon-pre-00001'
        fake = tut.MonitorOs()
        transport = monitor_transport(fake)
        self.restart(transport=transport)
        self.submit(key)
        self.assertTrue(self.app.worker.stop())
        self.assertTrue(transport.stop_requested)
        self.assertEqual(self.app.worker.run_once(), 'refused')   # direct call after stop: definite refusal
        t = self.ticket(key)
        self.assertEqual((t['status'], t['reason'], t['payload_retained']), ('held', 'stop_requested', True))
        self.assertIsNone(self.lease()); self.assertEqual(bytes(fake.rx), b'')


# --- restart -----------------------------------------------------------------------------------------
class Restart(Base):
    def test_stale_awaiting_jobs_never_replay_after_restart(self):
        a, b = 'fgl-stale-a01', 'fgl-stale-b01'
        self.submit(a)
        self.restart()
        t = self.ticket(a)
        self.assertEqual((t['status'], t['reason'], t['payload_retained']), ('held', 'restarted', True))
        for _ in range(2): self.assertIsNone(self.run_worker())
        self.assertEqual(self.transport.opens, 0)
        self.assertTrue(self.submit(a)[1]['renewed'])         # only an explicit fresh authorization
        self.assertEqual(self.run_worker(), ut.REMOVED)
        self.submit(b)
        with self.app.lock, self.app.queue.db:                # simulate a crash after intent
            self.app.queue.db.execute("UPDATE tickets SET status='submitting',payload=x'' WHERE id=?", (b,))
            self.app.queue.db.execute('INSERT INTO presenter_lease (id,job,since) VALUES (1,?,0)', (b,))
        self.restart()
        self.assertEqual((self.ticket(b)['status'], self.lease()), ('unknown', b))
        self.assertIsNone(self.run_worker())
        self.http_err(423, 'output_uncertain', self.submit, 'fgl-stale-c01')
        self.assertEqual((self.transport.opens, self.transport.sent), (1, [PAYLOAD]))


# --- proof compatibility and HTTP ------------------------------------------------------------------------
class Compatibility(Base):
    def test_proof_svg_unchanged_in_proof_mode(self):
        self.restart(proof_mode=True, bench_print=False, printer_profile=None)
        status, body = self.app.submit_job(self.body('proof-0001', SVG, fmt='proof_svg'))
        self.assertEqual((status, body['ticket']['status'], body['ticket']['proof_available']), (201, 'proof_ready', True))
        self.assertEqual(set(body), {'ticket', 'duplicate'})
        self.assertEqual((self.proofs / 'proof-0001.svg').read_bytes(), SVG)
        st = self.app.status()
        self.assertEqual((set(st), st['mode'], st['real_printing']), (STATUS_KEYS, 'proof', False))

    def test_proof_svg_in_bench_mode_is_held_never_rendered_or_printed(self):
        status, body = self.app.submit_job(self.body('proof-0002', SVG, fmt='proof_svg'))
        self.assertEqual((status, body['ticket']['status'], body['ticket']['proof_available']),
                         (201, 'held_for_qualification', False))
        self.assertEqual(list(self.proofs.glob('*.svg')), [])
        self.assertIsNone(self.run_worker())
        self.assertEqual(self.transport.opens, 0)

    def test_http_fgl_roundtrip_keeps_gateway_contract(self):
        srv = ds.make_server(self.app, 0)
        th = threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True); th.start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close(), th.join(5)))

        def req(method, path, body=None, token=self.token):
            conn = http.client.HTTPConnection('127.0.0.1', srv.server_address[1], timeout=5)
            h = {'Authorization': f'Bearer {token}'} if token else {}
            data = None
            if body is not None: data = json.dumps(body).encode(); h['Content-Type'] = 'application/json'
            conn.request(method, path, body=data, headers=h)
            r = conn.getresponse(); raw = r.read(); conn.close()
            return r.status, raw
        self.assertEqual(req('POST', '/jobs', self.body('http-fgl-01'), token=None)[0], 401)
        status, raw = req('POST', '/jobs', self.body('http-fgl-01', valid_for_seconds=10))
        self.assertEqual((status, json.loads(raw)['ticket']['status']), (201, 'queued'))
        self.assertEqual(self.run_worker(), ut.REMOVED)
        status, raw = req('GET', '/status')
        self.assertEqual(status, 200)
        self.assertNotIn(base64.b64encode(PAYLOAD)[:40], raw)
        self.assertEqual(json.loads(raw)['tickets'][0]['status'], 'removed')
        self.assertEqual(req('POST', '/reset', {})[0], 404)


if __name__ == '__main__':
    unittest.main()
