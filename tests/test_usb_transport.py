"""Fake-I/O tests for usb_transport. No real device, sysfs, network or hardware is touched:
every OS call goes through FakeOs. VID/PID/serial values are obvious placeholders,
not qualification data. Passing these tests says nothing about physical printers.
Run from the plugin directory:  python3 -m unittest tests.test_usb_transport -v
"""
import errno, hashlib, os, stat, sys, unittest
from pathlib import Path
from types import SimpleNamespace

PLUGIN = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN))
import usb_transport as ut                 # noqa: E402
from fgl_image import encode_ticket, bitmap_to_bmp   # noqa: E402

JOB = 'job_ABCDEFGH1234'
SECRET_NAME = 'Holly Example'
PAYLOAD = encode_ticket(16, 8, b'\xaa' * 16, dpi=203, stock_width_mm=80.0, stock_length_mm=150.0)
USBDEV = '/sys/devices/platform/soc/usb1/1-1/1-1.3'
IFACE = USBDEV + '/1-1.3:1.0'


def profile(**kw):
    base = dict(device_path='/dev/usb/lp0', vendor_id='f00d', product_id='beef', serial='FAKE-SERIAL-0001',
                status_mode='s90', status_mode_qualified=True, dpi=203, stock_width_mm=80.0,
                stock_length_mm=150.0, qualification_ref='fake-only')
    base.update(kw)
    return ut.PrinterProfile(**base)


class FakeOs:
    FD = 7

    def __init__(self, n=0, serial='FAKE-SERIAL-0001', mode=stat.S_IFCHR, major=180, iface_class='07'):
        self.now = 1000.0
        self.calls, self.read_sizes, self.closed = [], [], []
        self.rx = bytearray()                 # every byte the "printer" accepted, in order
        self.write_attempts = 0
        self.inbox, self.scheduled = bytearray(), []
        self.query_replies = [(0.1, bytes([ut.ST_GOOD]))]   # consumed one per complete <S92>
        self.after_payload = []               # (delay, bytes) after a write ending in '<p>'
        self.write_plan = []                  # int | 'eagain' | 'zero' | 'stall' | exception
        self.fail_after_rx = None
        self.disconnected = False
        self.lock_error = None
        self.fstat_rdev = None
        self.rdev = os.makedev(major, n)
        cls = IFACE + f'/usbmisc/lp{n}'
        self.stats = {f'/dev/usb/lp{n}': SimpleNamespace(st_mode=mode | 0o660, st_rdev=self.rdev)}
        self.links = {f'/sys/class/usbmisc/lp{n}': cls, cls + '/device': IFACE}
        self.attrs = {cls + '/dev': f'{major}:{n}\n', IFACE + '/bInterfaceClass': iface_class + '\n',
                      USBDEV + '/idVendor': 'f00d\n', USBDEV + '/idProduct': 'beef\n',
                      USBDEV + '/serial': serial + '\n'}

    # adapter interface
    def lstat(self, path):
        self.calls.append('lstat')
        if path not in self.stats: raise FileNotFoundError(errno.ENOENT, 'x')
        return self.stats[path]

    def fstat(self, fd):
        self.calls.append('fstat')
        return SimpleNamespace(st_mode=stat.S_IFCHR | 0o660,
                               st_rdev=self.rdev if self.fstat_rdev is None else self.fstat_rdev)

    def realpath(self, path):
        self.calls.append('realpath')
        return self.links.get(path, path)

    def read_attr(self, path, limit):
        self.calls.append('read_attr')
        if path not in self.attrs: raise FileNotFoundError(errno.ENOENT, 'x')
        return self.attrs[path].encode()[:limit + 1]

    def open_device(self, path):
        self.calls.append('open_device')
        return self.FD

    def lock_exclusive(self, fd):
        self.calls.append('lock')
        if self.lock_error: raise self.lock_error

    def close(self, fd):
        self.calls.append('close'); self.closed.append(fd)

    def monotonic(self):
        return self.now

    def _deliver(self):
        due = [s for s in self.scheduled if s[0] <= self.now]
        self.scheduled = [s for s in self.scheduled if s[0] > self.now]
        for _t, data in sorted(due, key=lambda s: s[0]): self.inbox += data

    def wait(self, fd, writable, timeout):
        self.calls.append('wait_w' if writable else 'wait_r')
        assert fd == self.FD and timeout >= 0
        if self.disconnected: return ut.HANGUP
        if writable:
            if self.write_plan and self.write_plan[0] == 'stall':
                self.now += timeout; return ut.TIMEOUT
            return ut.READY
        self._deliver()
        if self.inbox: return ut.READY
        nxt = min((s[0] for s in self.scheduled), default=None)
        if nxt is not None and nxt <= self.now + timeout:
            self.now = max(self.now, nxt); self._deliver(); return ut.READY
        self.now += timeout
        return ut.TIMEOUT

    def read(self, fd, n):
        self.calls.append('read'); self.read_sizes.append(n)
        if self.disconnected: raise OSError(errno.ENODEV, 'x')
        self._deliver()
        if not self.inbox: raise BlockingIOError(errno.EAGAIN, 'x')
        out = bytes(self.inbox[:n]); del self.inbox[:n]
        return out

    def write(self, fd, data):
        self.calls.append('write'); self.write_attempts += 1
        if self.disconnected: raise OSError(errno.ENODEV, 'x')
        n = len(data)
        if self.write_plan:
            a = self.write_plan.pop(0)
            if isinstance(a, BaseException): raise a
            if a == 'eagain': raise BlockingIOError(errno.EAGAIN, 'x')
            if a == 'zero': return 0
            n = min(a, n)
        self.rx += data[:n]
        if self.fail_after_rx is not None and len(self.rx) >= self.fail_after_rx:
            self.disconnected = True
        if self.rx.endswith(ut.STATUS_QUERY) and self.query_replies:
            d, b = self.query_replies.pop(0); self.scheduled.append((self.now + d, b))
        if self.rx.endswith(b'<p>'):
            for d, b in self.after_payload: self.scheduled.append((self.now + d, b))
        return n

    def payload_bytes(self):
        return bytes(self.rx).replace(ut.STATUS_QUERY, b'')


class Intent:
    def __init__(self, fake, ret=True, exc=None):
        self.fake, self.ret, self.exc, self.calls = fake, ret, exc, []

    def __call__(self, job_id, digest):
        self.calls.append((job_id, digest, bytes(self.fake.rx)))
        if self.exc: raise self.exc
        return self.ret


def transport(fake, prof=None, **kw):
    opts = dict(enabled=True, os_adapter=fake, status_timeout=5, write_timeout=10, evidence_timeout=30,
                drain_window=0.2, settle_window=0.2)
    opts.update(kw)
    return ut.BocaUsbTransport(prof or profile(), **opts)


def run(fake, payload=PAYLOAD, intent=None, **kw):
    intent = intent or Intent(fake)
    with transport(fake, **kw).open_session() as s:
        return s.print_ticket(JOB, payload, intent), intent


class DisabledAndProfile(unittest.TestCase):
    def test_200_dpi_profile_and_exact_nominal_raster_bounds(self):
        profile(dpi=200, stock_width_mm=82.5, stock_length_mm=139.7).validate()
        payload = encode_ticket(649, 1100, bytes(82 * 1100), dpi=200,
                                stock_width_mm=82.5, stock_length_mm=139.7)
        self.assertTrue(payload.endswith(b'<p>'))
        for w, h in ((650, 1100), (649, 1101)):
            with self.assertRaises(ValueError):
                encode_ticket(w, h, bytes(((w + 7) // 8) * h), dpi=200,
                              stock_width_mm=82.5, stock_length_mm=139.7)
        for dpi in (200.0, '200', True):
            with self.assertRaises(ut.ProfileError):
                profile(dpi=dpi).validate()

    def test_s91_cannot_be_qualified_for_presenter_removal(self):
        fake = FakeOs()
        bad = profile(status_mode='s91', status_mode_qualified=True)
        with self.assertRaises(ut.ProfileError) as cm:
            ut.BocaUsbTransport(bad, enabled=True, os_adapter=fake).open_session()
        self.assertEqual(cm.exception.code, 'profile_status_mode_no_removal')
        self.assertEqual(fake.calls, [])  # refuse before status queries or device open

    def test_disabled_by_default_never_touches_os(self):
        fake = FakeOs()
        t = ut.BocaUsbTransport(profile(), os_adapter=fake)
        self.assertFalse(t.enabled)
        with self.assertRaises(ut.TransportDisabled): t.open_session()
        self.assertEqual(fake.calls, [])

    def test_only_literal_true_enables(self):
        for v in ('yes', 1, 'true', None):
            fake = FakeOs()
            with self.assertRaises(ut.TransportDisabled):
                ut.BocaUsbTransport(profile(), enabled=v, os_adapter=fake).open_session()
            self.assertEqual(fake.calls, [])

    def test_constructor_opens_nothing(self):
        fake = FakeOs(); transport(fake)
        self.assertEqual(fake.calls, [])

    def test_incomplete_or_unqualified_profile_refused_before_io(self):
        bad = [None, ut.PrinterProfile(device_path='/dev/usb/lp0'),
               profile(status_mode_qualified=False), profile(status_mode='s92'),
               profile(device_path='/dev/usb/lp*'), profile(device_path='/dev/lp0'),
               profile(device_path='/dev/usb/lp0/../lp1'), profile(vendor_id='F00D'),
               profile(serial=''), profile(dpi=600), profile(stock_width_mm=200),
               profile(qualification_ref=''), profile(allow_low_paper='yes')]
        for prof in bad:
            fake = FakeOs()
            t = ut.BocaUsbTransport(prof, enabled=True, os_adapter=fake)
            with self.assertRaises(ut.ProfileError): t.open_session()
            self.assertEqual(fake.calls, [])

    def test_timeouts_are_bounded(self):
        with self.assertRaises(ValueError): transport(FakeOs(), evidence_timeout=10_000)
        with self.assertRaises(ValueError): transport(FakeOs(), status_timeout=float('inf'))


class Identity(unittest.TestCase):
    def assert_refused_no_open(self, fake, prof=None):
        with self.assertRaises(ut.IdentityError): transport(fake, prof).open_session()
        self.assertNotIn('open_device', fake.calls)
        self.assertNotIn('write', fake.calls)

    def test_serial_mismatch(self):
        self.assert_refused_no_open(FakeOs(serial='OTHER-SERIAL'))

    def test_vid_pid_mismatch(self):
        self.assert_refused_no_open(FakeOs(), profile(product_id='0001'))

    def test_regular_file_and_symlink_rejected(self):
        self.assert_refused_no_open(FakeOs(mode=stat.S_IFREG))
        self.assert_refused_no_open(FakeOs(mode=stat.S_IFLNK))

    def test_missing_device_and_wrong_major(self):
        self.assert_refused_no_open(FakeOs(), profile(device_path='/dev/usb/lp3'))
        self.assert_refused_no_open(FakeOs(major=4))

    def test_non_printer_interface(self):
        self.assert_refused_no_open(FakeOs(iface_class='08'))

    def test_class_link_outside_sys_devices(self):
        fake = FakeOs(); fake.links['/sys/class/usbmisc/lp0'] = '/tmp/lp0'
        self.assert_refused_no_open(fake)

    def test_sysfs_dev_mismatch(self):
        fake = FakeOs(); fake.attrs[IFACE + '/usbmisc/lp0/dev'] = '180:5\n'
        self.assert_refused_no_open(fake)

    def test_ancestor_traversal_is_bounded(self):
        fake = FakeOs()
        for k in ('idVendor', 'idProduct', 'serial'): fake.attrs.pop(USBDEV + '/' + k)
        far = '/sys/devices/platform/soc'  # 4th ancestor of the interface: beyond the bound
        fake.attrs.update({far + '/idVendor': 'f00d\n', far + '/idProduct': 'beef\n',
                           far + '/serial': 'FAKE-SERIAL-0001\n'})
        self.assert_refused_no_open(fake)

    def test_identity_changed_after_open_closes_fd(self):
        fake = FakeOs(); fake.fstat_rdev = os.makedev(180, 1)
        with self.assertRaises(ut.IdentityError): transport(fake).open_session()
        self.assertEqual(fake.closed, [FakeOs.FD]); self.assertNotIn('write', fake.calls)

    def test_flock_busy_closes_fd(self):
        fake = FakeOs(); fake.lock_error = BlockingIOError(errno.EWOULDBLOCK, 'x')
        with self.assertRaises(ut.SessionBusy): transport(fake).open_session()
        self.assertEqual(fake.closed, [FakeOs.FD])


class Preflight(unittest.TestCase):
    def assert_refused(self, res, intent, fake, reason):
        self.assertEqual((res.outcome, res.reason), (ut.REFUSED, reason))
        self.assertFalse(res.payload_write_attempted); self.assertFalse(res.paper_ambiguous)
        self.assertTrue(res.definitely_no_ticket_bytes); self.assertEqual(res.bytes_accepted, 0)
        self.assertEqual(intent.calls, [])
        self.assertEqual(fake.payload_bytes(), b'')
        self.assertIn(FakeOs.FD, fake.closed)

    def test_no_reply_no_ticket(self):
        fake = FakeOs(); fake.query_replies = []
        res, intent = run(fake)
        self.assert_refused(res, intent, fake, 'no_status_reply')
        self.assertEqual(bytes(fake.rx), ut.STATUS_QUERY)

    def test_low_paper_and_ack_are_not_ready(self):
        for reply, reason in ((b'\x0f', 'low_paper'), (b'\x41\x0f', 'low_paper'), (b'\x06', 'not_ready'),
                              (b'\x16', 'not_ready')):
            fake = FakeOs(); fake.query_replies = [(0.1, reply)]
            res, intent = run(fake)
            self.assert_refused(res, intent, fake, reason)

    def test_low_paper_allowed_only_by_profile(self):
        fake = FakeOs(); fake.query_replies = [(0.1, b'\x41\x0f')]
        res, _ = run(fake, prof=profile(allow_low_paper=True))
        self.assertNotEqual(res.outcome, ut.REFUSED)

    def test_presenter_occupied_in_reply(self):
        fake = FakeOs(); fake.query_replies = [(0.1, b'\x41\x17')]
        res, intent = run(fake)
        self.assert_refused(res, intent, fake, 'presenter_occupied')

    def test_stale_waiting_refused_before_query(self):
        fake = FakeOs(); fake.inbox += b'\x17'
        res, intent = run(fake)
        self.assert_refused(res, intent, fake, 'presenter_occupied')
        self.assertEqual(bytes(fake.rx), b'')

    def test_stale_waiting_then_removed_drained_and_allowed(self):
        fake = FakeOs(); fake.inbox += b'\x06\x17\x16'
        res, _ = run(fake)
        self.assertNotEqual(res.outcome, ut.REFUSED)
        self.assertEqual(res.preflight_codes[:3], (0x06, 0x17, 0x16))

    def test_unknown_status_retained_and_refused(self):
        fake = FakeOs(); fake.query_replies = [(0.1, b'\x41\x99')]
        res, intent = run(fake)
        self.assert_refused(res, intent, fake, 'unknown_status')
        self.assertEqual(res.unknown_codes, (0x99,))
        fake = FakeOs(); fake.inbox += b'\x80'
        res, intent = run(fake)
        self.assert_refused(res, intent, fake, 'unknown_status')

    def test_delayed_reply_within_timeout_accepted(self):
        fake = FakeOs(); fake.query_replies = [(3.0, b'\x41')]
        fake.after_payload = [(0.5, b'\x06')]
        res, _ = run(fake)
        self.assertEqual(res.outcome, ut.PRINTED)

    def test_query_write_failure_is_refusal_without_paper_ambiguity(self):
        fake = FakeOs(); fake.write_plan = [OSError(errno.EIO, 'x')]
        res, intent = run(fake)
        self.assert_refused(res, intent, fake, 'status_query_failed')

    def test_disconnect_during_drain(self):
        fake = FakeOs()
        t = transport(fake); s = t.open_session(); fake.disconnected = True
        res = s.print_ticket(JOB, PAYLOAD, Intent(fake))
        self.assertEqual((res.outcome, res.reason), (ut.REFUSED, 'status_read_failed'))
        self.assertFalse(res.paper_ambiguous)

    def test_invalid_inputs_refused_without_io(self):
        big = bitmap_to_bmp(700, 1, b'\0' * 88)   # wider than 80mm @203dpi (639 dots)
        cases = [(JOB, b'<p>'), (JOB, b'<SP0,0><bmp><G5>BMxyz<p>'),
                 (JOB, b'<SP0,0><bmp><G' + str(len(big)).encode() + b'>' + big + b'<p>'),
                 (JOB, PAYLOAD + b'<p>'), ('bad id', PAYLOAD), (SECRET_NAME, PAYLOAD)]
        for job, payload in cases:
            fake = FakeOs(); intent = Intent(fake)
            with transport(fake).open_session() as s:
                before = list(fake.calls)
                res = s.print_ticket(job, payload, intent)
            self.assertEqual(res.outcome, ut.REFUSED)
            self.assertEqual([c for c in fake.calls[len(before):] if c != 'close'], [])
            self.assertEqual(intent.calls, [])


class IntentGate(unittest.TestCase):
    def test_intent_recorded_before_any_payload_byte(self):
        fake = FakeOs(); fake.after_payload = [(0.5, b'\x06')]
        res, intent = run(fake)
        self.assertEqual(len(intent.calls), 1)
        job, digest, rx_at_intent = intent.calls[0]
        self.assertEqual(job, JOB)
        self.assertEqual(digest, hashlib.sha256(PAYLOAD).hexdigest())
        self.assertEqual(rx_at_intent, ut.STATUS_QUERY)        # only the query preceded intent
        self.assertEqual(fake.payload_bytes(), PAYLOAD)

    def test_intent_refusal_sends_no_ticket(self):
        for ret, exc, reason in ((False, None, 'intent_refused'), (1, None, 'intent_refused'),
                                 (None, None, 'intent_refused'),
                                 (True, RuntimeError(SECRET_NAME), 'intent_failed')):
            fake = FakeOs(); intent = Intent(fake, ret=ret, exc=exc)
            res, _ = run(fake, intent=intent)
            self.assertEqual((res.outcome, res.reason), (ut.REFUSED, reason))
            self.assertFalse(res.paper_ambiguous)
            self.assertEqual(fake.payload_bytes(), b'')
            self.assertNotIn(SECRET_NAME, repr(res))


class PayloadWrite(unittest.TestCase):
    def assert_unknown(self, res, fake, reason):
        self.assertEqual((res.outcome, res.reason), (ut.UNKNOWN, reason))
        self.assertTrue(res.payload_write_attempted); self.assertTrue(res.paper_ambiguous)
        self.assertFalse(res.definitely_no_ticket_bytes); self.assertFalse(res.lease_releasable)
        self.assertEqual(len(fake.payload_bytes()), res.bytes_accepted)
        self.assertTrue(PAYLOAD.startswith(fake.payload_bytes()))   # never resent

    def test_partial_write_then_disconnect(self):
        fake = FakeOs(); fake.write_plan = [len(ut.STATUS_QUERY), 40]   # query, then 40 payload bytes
        fake.fail_after_rx = len(ut.STATUS_QUERY) + 40
        res, _ = run(fake)
        self.assert_unknown(res, fake, 'disconnected'); self.assertEqual(res.bytes_accepted, 40)

    def test_partial_write_then_error(self):
        fake = FakeOs(); fake.write_plan = [len(ut.STATUS_QUERY), 40, OSError(errno.EIO, 'x')]
        res, _ = run(fake)
        self.assert_unknown(res, fake, 'write_error'); self.assertEqual(res.bytes_accepted, 40)

    def test_partial_write_then_timeout(self):
        fake = FakeOs(); fake.write_plan = [len(ut.STATUS_QUERY), 40, 'stall']
        res, _ = run(fake)
        self.assert_unknown(res, fake, 'write_timeout')

    def test_zero_bytes_reported_is_still_unknown(self):
        fake = FakeOs(); fake.write_plan = [len(ut.STATUS_QUERY), 'zero', 'stall']
        res, _ = run(fake)
        self.assert_unknown(res, fake, 'write_timeout'); self.assertEqual(res.bytes_accepted, 0)

    def test_first_payload_write_error_with_zero_bytes_is_unknown(self):
        fake = FakeOs(); fake.write_plan = [len(ut.STATUS_QUERY), OSError(errno.EIO, 'x')]
        res, _ = run(fake)
        self.assert_unknown(res, fake, 'write_error'); self.assertEqual(res.bytes_accepted, 0)

    def test_eagain_then_progress_completes_without_duplication(self):
        fake = FakeOs(); fake.write_plan = [len(ut.STATUS_QUERY), 'eagain', 30, 'eagain']
        fake.after_payload = [(0.5, b'\x06')]
        res, _ = run(fake)
        self.assertEqual(res.outcome, ut.PRINTED)
        self.assertEqual(fake.payload_bytes(), PAYLOAD)

    def test_no_automatic_retry_and_single_use_session(self):
        fake = FakeOs(); fake.write_plan = [len(ut.STATUS_QUERY), 40, OSError(errno.EIO, 'x')]
        t = transport(fake); s = t.open_session(); intent = Intent(fake)
        res = s.print_ticket(JOB, PAYLOAD, intent)
        self.assertEqual(res.outcome, ut.UNKNOWN)
        attempts = fake.write_attempts
        self.assertEqual(attempts, 3)
        self.assertEqual(len(intent.calls), 1)
        with self.assertRaises(ut.SessionClosed): s.print_ticket(JOB, PAYLOAD, intent)
        self.assertEqual(fake.write_attempts, attempts)
        self.assertEqual(fake.closed, [FakeOs.FD])

    def test_sessions_are_sequential(self):
        fake = FakeOs(); t = transport(fake)
        s = t.open_session()
        with self.assertRaises(ut.SessionBusy): t.open_session()
        s.close()
        t.open_session().close()


class Evidence(unittest.TestCase):
    def test_ack_only_is_printed_not_presented(self):
        fake = FakeOs(); fake.after_payload = [(0.5, b'\x06')]
        start = fake.now
        res, _ = run(fake)
        self.assertEqual((res.outcome, res.reason), (ut.PRINTED, 'presentation_not_observed'))
        self.assertTrue(res.printed_ack); self.assertFalse(res.presented); self.assertFalse(res.removed)
        self.assertFalse(res.lease_releasable)           # printed-only timeout keeps the lease
        self.assertGreaterEqual(fake.now - start, 30)    # waited the full window, no early claim

    def test_waiting_is_presented_not_removed(self):
        fake = FakeOs(); fake.after_payload = [(0.5, b'\x06'), (1.0, b'\x17')]
        res, _ = run(fake)
        self.assertEqual(res.outcome, ut.PRESENTED)
        self.assertTrue(res.presented); self.assertFalse(res.removed); self.assertFalse(res.lease_releasable)

    def test_removal_after_waiting(self):
        fake = FakeOs(); fake.after_payload = [(0.5, b'\x06'), (1.0, b'\x17'), (5.0, b'\x16')]
        start = fake.now
        res, _ = run(fake)
        self.assertEqual(res.outcome, ut.REMOVED)
        self.assertTrue(res.removed); self.assertTrue(res.lease_releasable); self.assertFalse(res.paper_ambiguous)
        self.assertLess(fake.now - start, 30)            # stopped at the removal event

    def test_removal_without_waiting_is_not_removal(self):
        fake = FakeOs(); fake.after_payload = [(0.5, b'\x06'), (1.0, b'\x16')]
        res, _ = run(fake)
        self.assertEqual(res.outcome, ut.PRINTED)
        self.assertFalse(res.removed); self.assertFalse(res.lease_releasable)

    def test_no_evidence_is_unknown(self):
        fake = FakeOs()
        res, _ = run(fake)
        self.assertEqual((res.outcome, res.reason), (ut.UNKNOWN, 'no_evidence'))
        self.assertTrue(res.paper_ambiguous); self.assertEqual(fake.payload_bytes(), PAYLOAD)

    def test_unknown_post_byte_is_unknown_with_evidence_retained(self):
        fake = FakeOs(); fake.after_payload = [(0.5, b'\x06\x99\x17')]
        res, _ = run(fake)
        self.assertEqual((res.outcome, res.reason), (ut.UNKNOWN, 'unknown_status'))
        self.assertEqual(res.unknown_codes, (0x99,)); self.assertTrue(res.printed_ack)
        self.assertFalse(res.lease_releasable)

    def test_disconnect_after_waiting_is_unknown(self):
        fake = FakeOs(); fake.after_payload = [(0.5, b'\x17')]
        orig_read = fake.read

        def read(fd, n):   # preflight reply is 0x41 only, so any 0x17 here is post-payload
            out = orig_read(fd, n)
            if 0x17 in out: fake.disconnected = True
            return out
        fake.read = read
        res, _ = run(fake)
        self.assertEqual((res.outcome, res.reason), (ut.UNKNOWN, 'disconnected'))
        self.assertTrue(res.presented); self.assertFalse(res.lease_releasable)

    def test_optional_evidence_queries_are_status_only(self):
        fake = FakeOs()
        fake.query_replies = [(0.1, b'\x41'), (0.1, b'\x06'), (0.1, b'\x17'), (0.1, b'\x16')]
        res, _ = run(fake, evidence_query_interval=2)
        self.assertEqual(res.outcome, ut.REMOVED)
        self.assertEqual(fake.payload_bytes(), PAYLOAD)
        self.assertEqual(bytes(fake.rx).count(ut.STATUS_QUERY), 4)


class Bounds(unittest.TestCase):
    def test_stale_flood_is_bounded(self):
        fake = FakeOs(); fake.inbox += b'\x41' * 1000
        res, intent = run(fake)
        self.assertEqual((res.outcome, res.reason), (ut.REFUSED, 'status_overflow'))
        self.assertEqual(sum(fake.read_sizes), ut.MAX_STATUS_BYTES)
        self.assertLessEqual(max(fake.read_sizes), ut.READ_CHUNK)
        self.assertEqual(len(fake.inbox), 1000 - ut.MAX_STATUS_BYTES)
        self.assertEqual(intent.calls, []); self.assertEqual(bytes(fake.rx), b'')

    def test_post_payload_flood_is_bounded_unknown(self):
        fake = FakeOs(); fake.after_payload = [(0.5, b'\x06' * 1000)]
        res, _ = run(fake)
        self.assertEqual((res.outcome, res.reason), (ut.UNKNOWN, 'status_overflow'))
        self.assertLessEqual(len(res.preflight_codes) + len(res.evidence_codes), ut.MAX_STATUS_BYTES)

    def test_logs_and_results_carry_no_job_digest_or_payload(self):
        fake = FakeOs(); fake.after_payload = [(0.5, b'\x06')]
        with self.assertLogs(ut.NAME, 'INFO') as cm:
            res, intent = run(fake)
        text = '\n'.join(cm.output) + repr(res)
        digest = intent.calls[0][1]
        for secret in (JOB, digest, 'FAKE-SERIAL-0001'):
            self.assertNotIn(secret, text)
        self.assertNotIn('FAKE-SERIAL-0001', repr(profile()))


class StreamingEvidence(unittest.TestCase):
    def test_presenter_update_is_available_before_guest_removal(self):
        fake=FakeOs();fake.after_payload=[(.5,b'\x06'),(1,b'\x17'),(20,b'\x16')]
        events=[]
        def record(e):events.append((fake.now,dict(e)));return True
        start=fake.now
        with transport(fake).open_session() as session:
            result=session.print_ticket(JOB,PAYLOAD,Intent(fake),on_evidence=record)
        waiting=[t for t,e in events if e['presenter_waiting']]
        self.assertTrue(waiting);self.assertLess(waiting[0]-start,3)
        self.assertGreater(fake.now-waiting[0],15)
        self.assertEqual(result.outcome,ut.REMOVED)

    def test_failed_evidence_persistence_holds_unknown_without_resend(self):
        fake=FakeOs();fake.after_payload=[(.5,b'\x17')]
        with transport(fake).open_session() as session:
            result=session.print_ticket(JOB,PAYLOAD,Intent(fake),on_evidence=lambda e:False)
        self.assertEqual(result.outcome,ut.UNKNOWN)
        self.assertEqual(result.reason,'evidence_not_recorded')
        self.assertFalse(result.lease_releasable)
        self.assertEqual(fake.payload_bytes(),PAYLOAD)


# --- opt-in removal monitor (fake monotonic clock; never waits in real time) ---------------
class MonitorOs(FakeOs):
    """FakeOs plus timed hooks, an optional periodic status stream, read timestamps and a
    fake-clock pause. Every wait/pause advances the fake clock; nothing sleeps for real."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.hooks = []                 # (time, fn) run once when the fake clock reaches time
        self.periodic = None            # (start, period, bytes, end)
        self._next_emit = None
        self.read_times, self.pauses = [], 0

    def stream(self, start, period, data, end):
        self.periodic, self._next_emit = (start, period, data, end), start

    def _run_hooks(self):
        due = sorted((h for h in self.hooks if h[0] <= self.now), key=lambda h: h[0])
        self.hooks = [h for h in self.hooks if h[0] > self.now]
        for _t, fn in due: fn()

    def _deliver(self):
        super()._deliver()
        if self.periodic:
            _s, period, data, end = self.periodic
            while self._next_emit <= min(self.now, end):
                self.inbox += data; self._next_emit += period

    def _next_event(self):
        c = [s[0] for s in self.scheduled] + [h[0] for h in self.hooks]
        if self.periodic and self._next_emit <= self.periodic[3]: c.append(self._next_emit)
        return min(c, default=None)

    def wait(self, fd, writable, timeout):
        self._run_hooks()
        if writable or self.disconnected: return super().wait(fd, writable, timeout)
        self.calls.append('wait_r'); assert fd == self.FD and timeout >= 0
        self._deliver()
        if self.inbox: return ut.READY
        nxt = self._next_event()
        if nxt is not None and nxt <= self.now + timeout:
            self.now = max(self.now, nxt); self._run_hooks()
        else:
            self.now += timeout; self._run_hooks()
        if self.disconnected: return ut.HANGUP
        self._deliver()
        return ut.READY if self.inbox else ut.TIMEOUT

    def read(self, fd, n):
        self.read_times.append(self.now)
        return super().read(fd, n)

    def pause(self, seconds, stop):
        self.pauses += 1
        end = self.now + seconds
        while not stop.is_set():
            nxt = min((h[0] for h in self.hooks), default=None)
            if nxt is None or nxt > end: break
            self.now = max(self.now, nxt); self._run_hooks()
        if not stop.is_set(): self.now = end


def monitor(fake, **kw):
    return transport(fake, await_removal=True, **kw)


def monitor_run(fake, on_evidence=None, t=None):
    t = t or monitor(fake); intent = Intent(fake)
    with t.open_session() as s:
        return s.print_ticket(JOB, PAYLOAD, intent, on_evidence=on_evidence), intent


def max_reads_per_second(times):
    """Most reads in any 1-second window (sliding, linear; 1us tolerance for float pacing)."""
    best = j = 0
    for i, x in enumerate(times):
        while times[j] <= x - 1.0 + 1e-6: j += 1
        best = max(best, i - j + 1)
    return best


class RemovalMonitor(unittest.TestCase):
    def test_fast_removal_unchanged_in_opt_in_mode(self):
        fake = MonitorOs(); fake.after_payload = [(0.5, b'\x06'), (1.0, b'\x17'), (5.0, b'\x16')]
        start = fake.now
        res, intent = monitor_run(fake)
        self.assertEqual((res.outcome, res.reason), (ut.REMOVED, 'removal_observed'))
        self.assertTrue(res.lease_releasable); self.assertLess(fake.now - start, 30)
        self.assertEqual(fake.pauses, 0); self.assertEqual(res.monitor_counts, ())   # monitor never entered
        self.assertEqual(fake.payload_bytes(), PAYLOAD); self.assertEqual(len(intent.calls), 1)

    def test_removal_after_100s_releases_without_second_payload_or_writes(self):
        fake = MonitorOs(); fake.after_payload = [(0.5, b'\x06'), (1.0, b'\x17'), (100.0, b'\x16')]
        writes = []
        fake.hooks.append((fake.now + 45, lambda: writes.append(fake.write_attempts)))
        events = []
        start = fake.now
        res, intent = monitor_run(fake, on_evidence=lambda e: events.append(dict(e)) or True)
        self.assertEqual((res.outcome, res.reason), (ut.REMOVED, 'removal_observed'))
        self.assertTrue(res.removed); self.assertTrue(res.lease_releasable); self.assertFalse(res.paper_ambiguous)
        self.assertGreaterEqual(fake.now - start, 100); self.assertLess(fake.now - start, 102)
        self.assertEqual(fake.payload_bytes(), PAYLOAD); self.assertEqual(len(intent.calls), 1)
        self.assertEqual(fake.write_attempts, writes[0])          # read-only after the payload
        self.assertTrue(events[-1]['presenter_removed'])
        self.assertEqual(fake.closed, [FakeOs.FD])                # one session, closed once at the end

    def test_waiting_beyond_window_stays_presented_until_stop(self):
        fake = MonitorOs(); fake.after_payload = [(0.5, b'\x06'), (1.0, b'\x17')]
        t = monitor(fake); start = fake.now
        events, seen = [], []

        def record(e): events.append((fake.now - start, dict(e))); return True
        fake.hooks.append((start + 90, lambda: seen.append(('open', FakeOs.FD not in fake.closed))))
        fake.hooks.append((start + 150, t.request_stop))
        res, _ = monitor_run(fake, on_evidence=record, t=t)
        self.assertEqual(seen, [('open', True)])                  # same session still held at 90s
        self.assertEqual((res.outcome, res.reason), (ut.PRESENTED, 'monitor_stopped'))
        self.assertFalse(res.lease_releasable); self.assertFalse(res.removed)
        self.assertTrue(any(e['presenter_waiting'] for _t, e in events))
        self.assertFalse(any(e['presenter_removed'] for _t, e in events))
        self.assertLess(fake.now - (start + 150), 1.0)            # prompt termination
        self.assertEqual(fake.payload_bytes(), PAYLOAD)

    def test_stop_during_window_and_before_intent(self):
        fake = MonitorOs(); fake.after_payload = [(0.5, b'\x06'), (1.0, b'\x17')]
        t = monitor(fake); start = fake.now
        fake.hooks.append((start + 10, t.request_stop))
        res, _ = monitor_run(fake, t=t)
        self.assertEqual((res.outcome, res.reason, res.lease_releasable), (ut.PRESENTED, 'monitor_stopped', False))
        self.assertLess(fake.now - start, 12)
        fake2 = MonitorOs(); t2 = monitor(fake2); t2.request_stop()
        res2, intent2 = monitor_run(fake2, t=t2)
        self.assertEqual((res2.outcome, res2.reason), (ut.REFUSED, 'stop_requested'))
        self.assertEqual(intent2.calls, []); self.assertEqual(bytes(fake2.rx), b'')

    def test_stop_never_truncates_an_intended_payload(self):
        fake = MonitorOs(); fake.write_plan = [len(ut.STATUS_QUERY), 30, 'eagain', 30]
        fake.after_payload = [(0.5, b'\x06'), (1.0, b'\x17')]
        t = monitor(fake)

        def intent(job, digest):
            t.request_stop(); return True                         # stop arrives after intent commits
        with t.open_session() as s:
            res = s.print_ticket(JOB, PAYLOAD, intent)
        self.assertEqual(fake.payload_bytes(), PAYLOAD)           # whole payload, once
        self.assertEqual(res.reason, 'monitor_stopped'); self.assertFalse(res.lease_releasable)

    def test_disconnect_while_waiting_is_unknown(self):
        fake = MonitorOs(); fake.after_payload = [(0.5, b'\x06'), (1.0, b'\x17')]
        fake.hooks.append((fake.now + 100, lambda: setattr(fake, 'disconnected', True)))
        res, _ = monitor_run(fake)
        self.assertEqual((res.outcome, res.reason), (ut.UNKNOWN, 'disconnected'))
        self.assertTrue(res.presented); self.assertFalse(res.lease_releasable); self.assertTrue(res.paper_ambiguous)

    def test_unknown_code_while_waiting_is_unknown(self):
        fake = MonitorOs(); fake.after_payload = [(0.5, b'\x06'), (1.0, b'\x17'), (90.0, b'\x99\x16')]
        res, _ = monitor_run(fake)
        self.assertEqual((res.outcome, res.reason, res.unknown_codes), (ut.UNKNOWN, 'unknown_status', (0x99,)))
        self.assertFalse(res.lease_releasable)

    def test_good_status_and_removed_without_waiting_never_release(self):
        fake = MonitorOs(); fake.after_payload = [(0.5, b'\x06'), (80.0, b'\x41\x16\x0f\x41')]
        t = monitor(fake); fake.hooks.append((fake.now + 400, t.request_stop))
        res, _ = monitor_run(fake, t=t)
        self.assertEqual((res.outcome, res.reason), (ut.PRINTED, 'monitor_stopped'))
        self.assertFalse(res.removed); self.assertFalse(res.lease_releasable)
        fake = MonitorOs(); fake.after_payload = [(0.5, b'\x06'), (70.0, b'\x17'), (95.0, b'\x16')]
        res, _ = monitor_run(fake)                                # 0x17 first seen while monitoring
        self.assertEqual(res.outcome, ut.REMOVED); self.assertTrue(res.presented)

    def test_no_evidence_still_ends_at_window(self):
        fake = MonitorOs(); start = fake.now
        res, _ = monitor_run(fake)
        self.assertEqual((res.outcome, res.reason), (ut.UNKNOWN, 'no_evidence'))
        self.assertLess(fake.now - start, 31); self.assertEqual(fake.pauses, 0)

    def test_long_repeated_status_is_bounded_and_outlives_io_step_limit(self):
        fake = MonitorOs(); fake.after_payload = [(0.5, b'\x06'), (1.0, b'\x17')]
        start = fake.now
        hours = ut.MAX_IO_STEPS * ut.MIN_REMOVAL_POLL * 1.1        # longer than any step-count bound
        # 100 status bytes/s, repeated for the whole wait; starts after the 256-byte window budget
        fake.stream(start + 31, 0.02, b'\x41\x17', start + hours)
        fake.scheduled.append((start + hours + 1, b'\x16'))
        res, _ = monitor_run(fake)
        self.assertEqual((res.outcome, res.reason), (ut.REMOVED, 'removal_observed'))
        self.assertGreater(fake.now - start, hours)
        self.assertLessEqual(len(res.evidence_codes), ut.MAX_STATUS_BYTES + ut.MONITOR_TAIL)
        self.assertLessEqual(len(res.monitor_counts), 256)
        counts = dict(res.monitor_counts)
        self.assertEqual(counts[0x41], ut.MONITOR_COUNT_CAP)       # saturating, not growing
        monitor_reads = [x for x in fake.read_times if x > start + 31]
        self.assertLessEqual(max_reads_per_second(monitor_reads), 4)
        self.assertEqual(fake.payload_bytes(), PAYLOAD)

    def test_reads_are_paced_while_data_is_always_pending(self):
        fake = MonitorOs(); fake.after_payload = [(0.5, b'\x06'), (1.0, b'\x17')]
        start = fake.now
        fake.stream(start + 31, 0.001, b'\x41', start + 200)      # far faster than the read cap
        fake.scheduled.append((start + 200.5, b'\x16'))
        res, _ = monitor_run(fake)
        monitor_reads = [x for x in fake.read_times if x > start + 31]
        self.assertGreater(len(monitor_reads), 100)
        self.assertLessEqual(max_reads_per_second(monitor_reads), 4)
        self.assertEqual(res.outcome, ut.REMOVED)

    def test_stalled_clock_fails_closed(self):
        fake = MonitorOs(); fake.after_payload = [(0.5, b'\x06'), (1.0, b'\x17')]
        frozen = []

        def freeze():
            frozen.append(fake.now)
            fake.wait = lambda fd, w, t: ut.TIMEOUT               # clock never advances again
        fake.hooks.append((fake.now + 40, freeze))
        res, _ = monitor_run(fake)
        self.assertEqual((res.outcome, res.reason, res.lease_releasable), (ut.UNKNOWN, 'monitor_stalled', False))

    def test_default_transport_keeps_bounded_contract(self):
        fake = MonitorOs(); fake.after_payload = [(0.5, b'\x06'), (1.0, b'\x17'), (100.0, b'\x16')]
        t = transport(fake); self.assertFalse(t.await_removal)
        self.assertFalse(ut.BocaUsbTransport(profile(), os_adapter=FakeOs()).await_removal)
        self.assertFalse(transport(FakeOs(), await_removal='yes').await_removal)    # literal True only
        start = fake.now
        with t.open_session() as s:
            res = s.print_ticket(JOB, PAYLOAD, Intent(fake))
        self.assertEqual((res.outcome, res.reason), (ut.PRESENTED, 'removal_not_observed'))
        self.assertFalse(res.lease_releasable)
        self.assertGreaterEqual(fake.now - start, 30); self.assertLess(fake.now - start, 31)
        self.assertEqual((fake.pauses, res.monitor_counts), (0, ()))

    def test_monitor_configuration_is_bounded_and_read_only(self):
        with self.assertRaises(ValueError): monitor(FakeOs(), removal_poll_interval=0.1)   # > 4 reads/s
        with self.assertRaises(ValueError): monitor(FakeOs(), removal_poll_interval=float('nan'))
        with self.assertRaises(ValueError): monitor(FakeOs(), evidence_query_interval=2)   # would write
        self.assertEqual(monitor(FakeOs()).removal_poll_interval, 0.25)


if __name__ == '__main__':
    unittest.main()
