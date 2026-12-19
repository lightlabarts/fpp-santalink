"""Linux usblp transport for exactly one BOCA FGL ticket per session.

DISABLED BY DEFAULT. HARDWARE UNQUALIFIED. Bench activation is explicit.
The device service imports it only for explicitly selected, qualified bench mode.
Nothing here has been run against a physical printer, kernel or presenter.
Linux usblp availability and readback of BOCA status bytes through /dev/usb/lpN
are UNQUALIFIED (READBACK_QUALIFICATION) until someone bench-tests them with the
exact printer, firmware, presenter option, cable/hub and kernel.

Manufacturer facts used (BOCA FGL46 rev16.7 June 2025 pp11-12, 41; Lemur-Z RevC pp4-5):
  * Ticket = '<SP0,0><bmp><G{count}>' + exactly {count} BMP bytes + '<p>'
    (produced by fgl_image.encode_ticket; validated again here, never built here).
  * '<S92>' requests solicited status. The compatible S90 mode is operator
    state: this module never sends <S90>/<S91>, never sends legacy <S1>, and a
    reply may arrive seconds later.
  * 0x41 good, 0x0F low paper, 0x06 printed ACK, 0x17 ticket waiting,
    0x16 ticket removed. Every other byte is retained as an unknown status code
    and is never read as ready. More codes still need manual qualification.
  * Presenter/retract depends on option and firmware. No retract command exists here.

API (actual):
    profile = PrinterProfile(device_path='/dev/usb/lp0', vendor_id='xxxx',
        product_id='xxxx', serial='...', status_mode='s90', status_mode_qualified=True,
        dpi=203, stock_width_mm=80.0, stock_length_mm=150.0, qualification_ref='bench-id')
    transport = BocaUsbTransport(profile, enabled=True)    # the constructor opens nothing
    with transport.open_session() as session:              # identity check, open, flock
        result = session.print_ticket(job_id, payload, on_intent)

  * open_session() raises TransportDisabled / ProfileError / IdentityError /
    SessionBusy before it sends any byte. Each of these is a definite refusal.
  * print_ticket() returns a TicketResult. It does not raise for device
    conditions. A session takes one ticket and then closes its descriptor.
    A second call raises SessionClosed.
  * Optional on_evidence(dict) receives changed printed/presenter evidence within
    a 250ms observation segment, while the session continues to own the descriptor.
    It must durably record the evidence and return exactly True; failure becomes
    unknown. This prevents a UI from waiting until removal/timeout to learn that
    paper is waiting. The device worker persists these callbacks in the queue.
  * on_intent(job_id, sha256_hex) must durably record intent and return exactly
    True. It is called only after preflight passes, and before the first ticket
    byte is written. If it raises or returns anything else, no ticket bytes are sent.

Outcomes (TicketResult.outcome):
  refused    no ticket byte was written (bad input, preflight or intent). Only this
             outcome is definite. Status query bytes ('<S92>') may have been sent.
  unknown    the first payload write was attempted, then something went wrong
             (partial write, error, hangup, timeout, zero progress, unknown status
             or no evidence). Paper output is ambiguous. This is never safe to retry.
  printed    the payload was accepted and printed ACK 0x06 was seen. That is not
             proof the ticket was presented or taken.
  presented  0x17 (ticket waiting) was seen and no later removal.
  removed    0x16 was seen after 0x17. This is evidence the presenter emptied, not
             that any particular guest collected the ticket.
  lease_releasable is True only for 'removed'. A timeout never implies removal.
  For a printed-only or presented-only timeout, the presenter lease stays held.
  'Accepted' bytes are bytes the kernel took, not bytes the printer printed.

Opt-in removal monitor (await_removal=True; default False keeps the bounded contract above):
  * Selected only by device_service.build_bench_transport for an operator-qualified bench
    profile. It requires evidence_query_interval=None: nothing at all is written after the
    payload (no <S92>, no resend, reset, retract, firmware or status-mode command).
  * When the evidence window ends with exact printed (0x06) or presented (0x17) evidence,
    no unknown code and no removal, the same session keeps the descriptor and keeps
    reading: at most one read of READ_CHUNK bytes per removal_poll_interval (>= 0.25s,
    so <= 4 reads/s) until 0x16-after-0x17, an unknown code, a disconnect/read error,
    request_stop(), or a stalled clock. Elapsed time, 0x41 good or 0x0F never imply removal.
  * Bytes read while monitoring are folded into bounded summaries (a fixed tail plus
    per-code counts, at most 256 keys); they never consume the 256-byte session budget
    and MAX_IO_STEPS does not bound or end the monitor (it still bounds the window).
  * request_stop() (called by PrinterWorker.stop) refuses a ticket that has not reached
    intent, and ends a monitor promptly with reason 'monitor_stopped' and the evidence
    seen so far (printed/presented/unknown). The lease is never releasable on stop.
  * Changed evidence is streamed through on_evidence while monitoring, so the queue
    and HTTP status show 'presented' for the whole wait.
  This does not qualify a physical BOCA's status mode, unsolicited status or presenter.

Deliberately absent: device enumeration/auto-selection, chmod/udev/package/
kernel/module changes, status-mode changes, retract, automatic resend, write loops,
queueing a second ticket, and any recovery or clear-unknown feature.
Logs and exceptions carry fixed reason codes, outcome and byte counts only.
They never include the job id, digest, payload, names or callback messages.
"""
from __future__ import annotations

import collections
import hashlib
import logging
import math
import os
import posixpath
import re
import select
import stat
import struct
import threading
import time
from dataclasses import dataclass, field

NAME = 'fpp-santalink.usb'
log = logging.getLogger(NAME)
log.addHandler(logging.NullHandler())
log.propagate = False

READBACK_QUALIFICATION = 'UNQUALIFIED'
STATUS_QUERY = b'<S92>'
MAX_STATUS_BYTES = 256          # per session, across drain, reply and evidence
READ_CHUNK = 64
WRITE_CHUNK = 4096
MAX_IO_STEPS = 100_000          # hard loop bound in addition to deadlines
MAX_DOTS = 2400                 # mirrors fgl_image.MAX_DOTS
MAX_PAYLOAD_BYTES = 800_000
USBLP_MAJOR = 180               # Linux USB_MAJOR; usblp minor == N for lpN (bench-verify)
MAX_SYSFS_ANCESTORS = 3
ATTR_LIMIT = 256
MIN_REMOVAL_POLL = 0.25         # opt-in monitor: at most 4 reads per second
MONITOR_TAIL = 32               # most recent monitor bytes kept in TicketResult.evidence_codes
MONITOR_COUNT_CAP = 1_000_000   # per-code counter saturates; the dict has at most 256 keys
MONITOR_STALL_LIMIT = 1000      # consecutive monitor iterations without clock progress -> unknown

ST_GOOD, ST_LOW_PAPER, ST_PRINTED_ACK = 0x41, 0x0F, 0x06
ST_TICKET_WAITING, ST_TICKET_REMOVED = 0x17, 0x16
KNOWN_STATUS = frozenset((ST_GOOD, ST_LOW_PAPER, ST_PRINTED_ACK, ST_TICKET_WAITING, ST_TICKET_REMOVED))

REFUSED, UNKNOWN, PRINTED, PRESENTED, REMOVED = 'refused', 'unknown', 'printed', 'presented', 'removed'
READY, TIMEOUT, HANGUP = 'ready', 'timeout', 'hangup'   # OsAdapter.wait results

_DEV_RE = re.compile(r'/dev/usb/lp(0|[1-9][0-9]?)', re.ASCII)
_HEX4 = re.compile(r'[0-9a-f]{4}', re.ASCII)
_SERIAL = re.compile(r'[\x21-\x7e](?:[\x20-\x7e]{0,62}[\x21-\x7e])?', re.ASCII)
_REF = re.compile(r'[A-Za-z0-9._-]{1,64}', re.ASCII)
_JOB = re.compile(r'[A-Za-z0-9_-]{8,100}', re.ASCII)       # ticket_queue.KEY_RE
_FGL_HDR = re.compile(rb'<SP0,0><bmp><G([1-9][0-9]{0,6})>')


# --- errors (fixed codes only) -----------------------------------------------------
class TransportError(Exception):
    code = 'transport_error'

    def __init__(self, code=None):
        if code is not None:
            self.code = code
        super().__init__(self.code)


class TransportDisabled(TransportError): code = 'transport_disabled'
class ProfileError(TransportError): code = 'profile_incomplete'
class IdentityError(TransportError): code = 'identity_mismatch'
class SessionBusy(TransportError): code = 'session_busy'
class SessionClosed(TransportError): code = 'session_closed'


# --- operator-qualified profile ----------------------------------------------------
@dataclass(frozen=True)
class PrinterProfile:
    """Every field except allow_low_paper is required. Defaults exist only so that an
    incomplete profile can be constructed and then refused at open time."""
    device_path: str | None = None
    vendor_id: str | None = None          # 4 lowercase hex, as in sysfs idVendor
    product_id: str | None = None         # 4 lowercase hex, as in sysfs idProduct
    serial: str | None = field(default=None, repr=False)
    status_mode: str | None = None        # 's90' only: S91 cannot report the required removal evidence
    status_mode_qualified: bool = False   # the operator bench-verified that mode with <S92>
    dpi: int | None = None
    stock_width_mm: float | None = None
    stock_length_mm: float | None = None
    qualification_ref: str | None = None  # operator bench record id
    allow_low_paper: bool = False

    def validate(self):
        if not (isinstance(self.device_path, str) and _DEV_RE.fullmatch(self.device_path)):
            raise ProfileError('profile_device_path')
        for v in (self.vendor_id, self.product_id):
            if not (isinstance(v, str) and _HEX4.fullmatch(v)):
                raise ProfileError('profile_usb_id')
        if not (isinstance(self.serial, str) and _SERIAL.fullmatch(self.serial)):
            raise ProfileError('profile_serial')
        if self.status_mode not in ('s90', 's91') or self.status_mode_qualified is not True:
            raise ProfileError('profile_status_mode_unqualified')
        # Lemur-Z Rev C 11.10.26 pp46-47: S91 never reports 16H removed.
        # This transport requires 17H -> 16H; accepting S91 would strand the lease.
        if self.status_mode != 's90':
            raise ProfileError('profile_status_mode_no_removal')
        if type(self.dpi) is not int or self.dpi not in (200, 203, 300):
            raise ProfileError('profile_dpi')
        for v in (self.stock_width_mm, self.stock_length_mm):
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ProfileError('profile_stock')
        if not 50.8 <= self.stock_width_mm <= 82.5 or not 40 <= self.stock_length_mm <= 300:
            raise ProfileError('profile_stock')
        if not (isinstance(self.qualification_ref, str) and _REF.fullmatch(self.qualification_ref)):
            raise ProfileError('profile_qualification_ref')
        if type(self.allow_low_paper) is not bool:
            raise ProfileError('profile_low_paper')

    @property
    def device_index(self):
        return int(self.device_path[len('/dev/usb/lp'):])


# --- result ------------------------------------------------------------------------
@dataclass(frozen=True)
class TicketResult:
    outcome: str
    reason: str
    payload_write_attempted: bool
    bytes_accepted: int                    # kernel-accepted, not printed
    payload_length: int
    preflight_codes: tuple = ()            # status bytes seen before intent
    evidence_codes: tuple = ()             # status bytes seen after the payload write
    unknown_codes: tuple = ()
    printed_ack: bool = False
    presented: bool = False
    removed: bool = False
    lease_releasable: bool = False
    paper_ambiguous: bool = False
    readback_qualification: str = READBACK_QUALIFICATION
    monitor_counts: tuple = ()             # opt-in monitor only: sorted (code, saturating count)

    @property
    def definitely_no_ticket_bytes(self):
        return self.outcome == REFUSED


def validate_fgl_payload(payload, profile):
    """True only for exactly '<SP0,0><bmp><G{n}>' + n-byte 1-bit BMP + '<p>' within profile stock."""
    if not isinstance(payload, bytes) or not 0 < len(payload) <= MAX_PAYLOAD_BYTES:
        return False
    m = _FGL_HDR.match(payload)
    if not m:
        return False
    count, start = int(m.group(1)), m.end()
    bmp = payload[start:start + count]
    if len(bmp) != count or payload[start + count:] != b'<p>' or count < 62:
        return False
    sig, size, _r1, _r2, off = struct.unpack_from('<2sIHHI', bmp, 0)
    hsize, w, h, planes, bpp, comp, _isz = struct.unpack_from('<IiiHHII', bmp, 14)
    if sig != b'BM' or size != count or off != 62 or hsize != 40 or planes != 1 or bpp != 1 or comp != 0:
        return False
    if not (1 <= w <= MAX_DOTS and 1 <= h <= MAX_DOTS):
        return False
    if count != off + ((w + 31) // 32) * 4 * h:
        return False
    return (w <= int(profile.stock_width_mm * profile.dpi / 25.4)
            and h <= int(profile.stock_length_mm * profile.dpi / 25.4))


def _fold_presenter(seen_waiting, state, b):
    """One step of the presenter state machine; 0x16 counts only after a 0x17."""
    if b == ST_TICKET_WAITING:
        return True, 'waiting'
    if b == ST_TICKET_REMOVED and seen_waiting:
        return seen_waiting, 'removed'
    return seen_waiting, state


def _presenter_state(codes):
    """Last presenter byte in order: 'waiting', 'removed' (only if a 0x17 came first) or None."""
    seen_waiting, state = False, None
    for b in codes:
        seen_waiting, state = _fold_presenter(seen_waiting, state, b)
    return state


def _unknown_codes(codes):
    return tuple(sorted({b for b in codes if b not in KNOWN_STATUS}))


# --- OS adapter --------------------------------------------------------------------
class LinuxOsAdapter:
    """The real adapter. Constructing it does nothing. Tests inject a fake with these methods."""

    def lstat(self, path): return os.lstat(path)
    def fstat(self, fd): return os.fstat(fd)
    def realpath(self, path): return os.path.realpath(path)

    def read_attr(self, path, limit):
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
        try:
            return os.read(fd, limit + 1)
        finally:
            os.close(fd)

    def open_device(self, path):
        return os.open(path, os.O_RDWR | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC | os.O_NOFOLLOW)

    def lock_exclusive(self, fd):
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def close(self, fd): os.close(fd)
    def read(self, fd, n): return os.read(fd, n)
    def write(self, fd, data): return os.write(fd, data)
    def monotonic(self): return time.monotonic()

    def pause(self, seconds, stop):
        """Pacing for the opt-in monitor; returns early when stop (threading.Event) is set."""
        stop.wait(max(0.0, seconds))

    def wait(self, fd, writable, timeout):
        p = select.poll()
        p.register(fd, select.POLLOUT if writable else select.POLLIN)
        ev = p.poll(max(0, math.ceil(timeout * 1000)))
        if not ev:
            return TIMEOUT
        if ev[0][1] & (select.POLLERR | select.POLLHUP | select.POLLNVAL):
            return HANGUP
        return READY


def _bounded(name, v, lo, hi):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not lo <= v <= hi:
        raise ValueError(f'{name} out of bounds')
    return float(v)


# --- transport ---------------------------------------------------------------------
class BocaUsbTransport:
    def __init__(self, profile=None, *, enabled=False, os_adapter=None, status_timeout=5.0,
                 write_timeout=30.0, evidence_timeout=60.0, drain_window=0.25, settle_window=0.25,
                 evidence_query_interval=None, await_removal=False, removal_poll_interval=MIN_REMOVAL_POLL):
        self._enabled = enabled is True           # only the literal True enables
        self._profile = profile
        self._os = os_adapter if os_adapter is not None else LinuxOsAdapter()
        self.status_timeout = _bounded('status_timeout', status_timeout, 0.5, 30)
        self.write_timeout = _bounded('write_timeout', write_timeout, 1, 300)
        self.evidence_timeout = _bounded('evidence_timeout', evidence_timeout, 1, 600)
        self.drain_window = _bounded('drain_window', drain_window, 0.05, 2)
        self.settle_window = _bounded('settle_window', settle_window, 0, 2)
        # Optional <S92> polling after the payload. Whether it is needed or safe in the
        # configured mode is a hardware qualification gate. None means passive only.
        self.evidence_query_interval = (None if evidence_query_interval is None else
                                        _bounded('evidence_query_interval', evidence_query_interval, 1, 60))
        # Opt-in removal monitor; only the literal True selects it. Read-only after the payload,
        # so it cannot be combined with post-payload <S92> polling.
        self.await_removal = await_removal is True
        self.removal_poll_interval = _bounded('removal_poll_interval', removal_poll_interval, MIN_REMOVAL_POLL, 60)
        if self.await_removal and self.evidence_query_interval is not None:
            raise ValueError('await_removal is read-only after the payload; evidence_query_interval must be None')
        self._stop = threading.Event()
        self._busy = threading.Lock()

    @property
    def enabled(self):
        return self._enabled

    @property
    def stop_requested(self):
        return self._stop.is_set()

    def request_stop(self):
        """Terminal. Refuses any ticket not yet at intent and ends an opt-in monitor promptly.
        It never truncates or retries a payload whose intent is already committed, never
        releases a lease, and sends nothing to the device."""
        self._stop.set()

    def open_session(self):
        if not self._enabled:
            raise TransportDisabled()
        p = self._profile
        if not isinstance(p, PrinterProfile):
            raise ProfileError()
        p.validate()
        if not self._busy.acquire(blocking=False):
            raise SessionBusy()
        fd, ok = None, False
        try:
            st = self._verify_identity(p)
            try:
                fd = self._os.open_device(p.device_path)
                fst = self._os.fstat(fd)
            except OSError:
                raise IdentityError('device_open_failed') from None
            if not stat.S_ISCHR(fst.st_mode) or fst.st_rdev != st.st_rdev:
                raise IdentityError('identity_changed')
            try:
                self._os.lock_exclusive(fd)
            except OSError:
                raise SessionBusy('device_locked') from None
            if self._verify_identity(p).st_rdev != st.st_rdev:   # re-check after open
                raise IdentityError('identity_changed')
            session = TicketSession(self, fd, p)
            ok = True
            log.info('usb session opened')
            return session
        finally:
            if not ok:
                if fd is not None:
                    try:
                        self._os.close(fd)
                    except OSError:
                        pass
                self._busy.release()

    def _attr(self, path, missing_ok=False):
        try:
            raw = self._os.read_attr(path, ATTR_LIMIT)
        except FileNotFoundError:
            if missing_ok:
                return None
            raise IdentityError('sysfs_attribute_missing') from None
        except OSError:
            raise IdentityError('sysfs_unreadable') from None
        if not isinstance(raw, bytes) or len(raw) > ATTR_LIMIT:
            raise IdentityError('sysfs_attribute_invalid')
        try:
            s = raw.decode('ascii')
        except UnicodeDecodeError:
            raise IdentityError('sysfs_attribute_invalid') from None
        return s[:-1] if s.endswith('\n') else s

    def _verify_identity(self, p):
        n = p.device_index
        try:
            st = self._os.lstat(p.device_path)
        except OSError:
            raise IdentityError('device_missing') from None
        if not stat.S_ISCHR(st.st_mode):                     # lstat: symlinks rejected too
            raise IdentityError('not_char_device')
        major, minor = os.major(st.st_rdev), os.minor(st.st_rdev)
        if major != USBLP_MAJOR or minor != n:
            raise IdentityError('device_number')
        cls = self._os.realpath(f'/sys/class/usbmisc/lp{n}')
        if not cls.startswith('/sys/devices/') or posixpath.basename(cls) != f'lp{n}':
            raise IdentityError('sysfs_class_path')
        if self._attr(cls + '/dev') != f'{major}:{minor}':
            raise IdentityError('sysfs_dev_mismatch')
        iface = self._os.realpath(cls + '/device')
        if not iface.startswith('/sys/devices/') or not cls.startswith(iface + '/'):
            raise IdentityError('sysfs_interface_path')
        if self._attr(iface + '/bInterfaceClass') != '07':  # USB printer class
            raise IdentityError('not_printer_interface')
        cur = iface
        for _ in range(MAX_SYSFS_ANCESTORS):                 # bounded: first USB device ancestor only
            cur = posixpath.dirname(cur)
            if not cur.startswith('/sys/devices/'):
                break
            vid = self._attr(cur + '/idVendor', missing_ok=True)
            if vid is None:
                continue
            if (vid != p.vendor_id or self._attr(cur + '/idProduct') != p.product_id
                    or self._attr(cur + '/serial') != p.serial):
                raise IdentityError('identity_mismatch')
            return st
        raise IdentityError('identity_not_found')


class TicketSession:
    """Exclusively owns one descriptor for one ticket. Closed after print_ticket()."""

    def __init__(self, transport, fd, profile):
        self._t, self._os, self._fd, self._p = transport, transport._os, fd, profile
        self._budget = MAX_STATUS_BYTES
        self._used = self._closed = False
        self._reported = None

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self._os.close(self._fd)
        except OSError:
            pass
        finally:
            self._t._busy.release()

    def print_ticket(self, job_id, payload, on_intent, *, on_evidence=None):
        if self._closed or self._used:
            raise SessionClosed()
        self._used = True
        try:
            result = self._run(job_id, payload, on_intent, on_evidence)
        finally:
            self.close()
        log.info('usb ticket outcome=%s reason=%s accepted=%d/%d', result.outcome, result.reason,
                 result.bytes_accepted, result.payload_length)
        return result

    # -- phases --
    def _run(self, job_id, payload, on_intent, on_evidence):
        plen = len(payload) if isinstance(payload, bytes) else 0
        if not (isinstance(job_id, str) and _JOB.fullmatch(job_id)):
            return self._refuse('invalid_job_id', plen, ())
        if on_evidence is not None and not callable(on_evidence):
            return self._refuse('invalid_evidence_callback', plen, ())
        if not callable(on_intent):
            return self._refuse('invalid_intent_callback', plen, ())
        if not validate_fgl_payload(payload, self._p):
            return self._refuse('invalid_payload', plen, ())
        digest = hashlib.sha256(payload).hexdigest()
        if self._t._stop.is_set():                      # stopping: not even a status query
            return self._refuse('stop_requested', plen, ())
        pre = []
        reason = self._preflight(pre)
        if reason:
            return self._refuse(reason, plen, pre)
        if self._t._stop.is_set():                      # last check before committing intent
            return self._refuse('stop_requested', plen, pre)
        try:
            ok = on_intent(job_id, digest)
        except Exception:
            return self._refuse('intent_failed', plen, pre)
        if ok is not True:
            return self._refuse('intent_refused', plen, pre)
        # Point of no return: from here on, nothing may report refused or safe to retry.
        sent, err = self._write_all(payload, self._os.monotonic() + self._t.write_timeout)
        if err:
            return self._unknown(err, sent, plen, pre, ())
        return self._observe(sent, plen, pre, on_evidence)

    def _preflight(self, pre):
        t, os_ = self._t, self._os
        stale, err = self._collect(os_.monotonic() + t.drain_window)
        pre.extend(stale)
        if err:
            return 'status_overflow' if err == 'status_overflow' else 'status_read_failed'
        if any(b not in KNOWN_STATUS for b in stale):
            return 'unknown_status'
        if _presenter_state(stale) == 'waiting':
            return 'presenter_occupied'
        _sent, err = self._write_all(STATUS_QUERY, os_.monotonic() + t.status_timeout)
        if err:
            return 'status_query_failed'
        reply, err = self._collect(os_.monotonic() + t.status_timeout, settle=t.settle_window)
        pre.extend(reply)
        if err:
            return 'status_overflow' if err == 'status_overflow' else 'status_read_failed'
        if not reply:
            return 'no_status_reply'
        if any(b not in KNOWN_STATUS for b in reply):
            return 'unknown_status'
        if ST_TICKET_WAITING in reply:
            return 'presenter_occupied'
        if ST_LOW_PAPER in reply and not self._p.allow_low_paper:
            return 'low_paper'
        allowed = {ST_GOOD, ST_LOW_PAPER} if self._p.allow_low_paper else {ST_GOOD}
        if ST_GOOD not in reply or any(b not in allowed for b in reply):
            return 'not_ready'
        return None

    def _observe(self, sent, plen, pre, on_evidence=None):
        t, os_ = self._t, self._os
        post = []
        self._reported = None
        stoppable = t.await_removal              # default mode keeps the original bounded window
        deadline = os_.monotonic() + t.evidence_timeout
        interval = t.evidence_query_interval
        next_query = os_.monotonic() + interval if interval else None
        for _ in range(MAX_IO_STEPS):
            if stoppable and t._stop.is_set():
                return self._result(sent, plen, pre, post, ST_PRINTED_ACK in post, ST_TICKET_WAITING in post,
                                    _presenter_state(post), _unknown_codes(post), stopped=True)
            seg = min(deadline, os_.monotonic() + 0.25, next_query if next_query else deadline)
            data, err = self._collect(seg, stop=lambda buf: _presenter_state(post + list(buf)) == 'removed')
            post.extend(data)
            if err:
                return self._unknown(err, sent, plen, pre, post)
            if post and not self._report(on_evidence, ST_PRINTED_ACK in post, _presenter_state(post), _unknown_codes(post)):
                return self._unknown('evidence_not_recorded', sent, plen, pre, post)
            if _presenter_state(post) == 'removed':
                break
            now = os_.monotonic()
            if now >= deadline:
                break
            if next_query is not None and now >= next_query:
                _s, qerr = self._write_all(STATUS_QUERY, min(deadline, now + t.status_timeout))
                if qerr:
                    return self._unknown('evidence_query_failed', sent, plen, pre, post)
                next_query = os_.monotonic() + interval
        else:
            return self._unknown('io_step_limit', sent, plen, pre, post)
        printed, presented = ST_PRINTED_ACK in post, ST_TICKET_WAITING in post
        state, unknown = _presenter_state(post), _unknown_codes(post)
        if t.await_removal and not unknown and state != 'removed' and (printed or presented):
            return self._await_removal(sent, plen, pre, post, on_evidence)
        return self._result(sent, plen, pre, post, printed, presented, state, unknown)

    def _await_removal(self, sent, plen, pre, post, on_evidence):
        """Opt-in, read-only continuation of the window in the same session: wait for the exact
        removal of this session's one ticket. Never writes. Ends only on removal (0x16 after
        0x17), an unknown code, a disconnect/read error, a callback failure, request_stop() or
        a stalled clock. All monitor state is bounded regardless of how long it runs."""
        t, os_ = self._t, self._os
        printed, presented = ST_PRINTED_ACK in post, ST_TICKET_WAITING in post
        seen_waiting, state = False, None
        for b in post:
            seen_waiting, state = _fold_presenter(seen_waiting, state, b)
        unknown, counts = set(), {}
        tail = collections.deque(maxlen=MONITOR_TAIL)
        pause = getattr(os_, 'pause', None)
        interval = t.removal_poll_interval
        last, stalls = os_.monotonic(), 0

        def finish(**kw):
            codes = list(post) + list(tail)
            return self._result(sent, plen, pre, codes, printed, presented, state, tuple(sorted(unknown)),
                                counts=tuple(sorted(counts.items())), **kw)
        log.info('usb monitor awaiting removal')
        while True:
            if t._stop.is_set():
                return finish(stopped=True)
            w = os_.wait(self._fd, False, interval)
            if w == HANGUP:
                return finish(error='disconnected')
            if w == READY:
                try:
                    chunk = bytes(os_.read(self._fd, READ_CHUNK) or b'')[:READ_CHUNK]
                except BlockingIOError:
                    chunk = b''
                except OSError:
                    return finish(error='disconnected')
                for b in chunk:
                    counts[b] = min(counts.get(b, 0) + 1, MONITOR_COUNT_CAP)
                    tail.append(b)
                    if b not in KNOWN_STATUS:
                        unknown.add(b)
                    printed = printed or b == ST_PRINTED_ACK
                    presented = presented or b == ST_TICKET_WAITING
                    seen_waiting, state = _fold_presenter(seen_waiting, state, b)
                if chunk and not self._report(on_evidence, printed, state, tuple(sorted(unknown))):
                    return finish(error='evidence_not_recorded')
                if unknown or state == 'removed':
                    return finish()
                # Pace from the completed read, not the preceding poll: a short wait
                # followed by an immediate next poll must not squeeze five reads into 1 s.
                rest = interval
                if rest > 0:                             # at most one read per interval
                    if pause is not None:
                        pause(rest, t._stop)
                    else:
                        t._stop.wait(rest)
            now = os_.monotonic()
            if now > last:
                last, stalls = now, 0
            else:
                stalls += 1
                if stalls > MONITOR_STALL_LIMIT:
                    return finish(error='monitor_stalled')

    def _report(self, on_evidence, printed, state, unknown):
        """Stream changed evidence; True when unchanged or durably recorded (exactly True)."""
        evidence = (printed, state, unknown)
        if on_evidence is None or evidence == self._reported:
            return True
        payload = {'printed_ack': printed, 'presenter_waiting': state == 'waiting',
                   'presenter_removed': state == 'removed', 'unknown_codes': unknown}
        try:
            recorded = on_evidence(payload)
        except Exception:
            recorded = False
        if recorded is not True:
            return False
        self._reported = evidence
        return True

    @staticmethod
    def _result(sent, plen, pre, codes, printed, presented, state, unknown, *, stopped=False, error=None, counts=()):
        removed = state == 'removed'
        if error:
            outcome, reason = UNKNOWN, error
        elif unknown:
            outcome, reason = UNKNOWN, 'unknown_status'
        elif removed:
            outcome, reason = REMOVED, 'removal_observed'
        elif presented:
            outcome, reason = PRESENTED, 'monitor_stopped' if stopped else 'removal_not_observed'
        elif printed:
            outcome, reason = PRINTED, 'monitor_stopped' if stopped else 'presentation_not_observed'
        else:
            outcome, reason = UNKNOWN, 'monitor_stopped' if stopped else 'no_evidence'
        return TicketResult(outcome, reason, True, sent, plen, tuple(pre), tuple(codes), tuple(unknown),
                            printed, presented, removed, lease_releasable=(outcome == REMOVED),
                            paper_ambiguous=outcome == UNKNOWN, monitor_counts=tuple(counts))

    # -- results --
    @staticmethod
    def _refuse(reason, plen, pre):
        return TicketResult(REFUSED, reason, False, 0, plen, tuple(pre),
                            unknown_codes=tuple(sorted({b for b in pre if b not in KNOWN_STATUS})))

    @staticmethod
    def _unknown(reason, sent, plen, pre, post):
        state = _presenter_state(post)
        return TicketResult(UNKNOWN, reason, True, sent, plen, tuple(pre), tuple(post),
                            tuple(sorted({b for b in post if b not in KNOWN_STATUS})),
                            ST_PRINTED_ACK in post, ST_TICKET_WAITING in post, state == 'removed',
                            lease_releasable=False, paper_ambiguous=True)

    # -- bounded I/O --
    def _collect(self, deadline, *, settle=None, stop=None):
        """Read status bytes until the deadline, the shared 256-byte budget, or stop(buf).
        Returns (bytes, err) where err is None, 'status_overflow', 'disconnected' or 'io_step_limit'."""
        buf = bytearray()
        for _ in range(MAX_IO_STEPS):
            now = self._os.monotonic()
            if now >= deadline:
                return bytes(buf), None
            w = self._os.wait(self._fd, False, deadline - now)
            if w == HANGUP:
                return bytes(buf), 'disconnected'
            if w != READY:
                continue
            want = min(READ_CHUNK, self._budget)
            try:
                chunk = self._os.read(self._fd, want)
            except BlockingIOError:
                continue
            except OSError:
                return bytes(buf), 'disconnected'
            if not chunk:
                continue
            chunk = bytes(chunk[:want])
            self._budget -= len(chunk)
            first = not buf
            buf += chunk
            if self._budget <= 0:
                return bytes(buf), 'status_overflow'
            if settle is not None and first:
                deadline = min(deadline, self._os.monotonic() + settle)
            if stop is not None and stop(buf):
                return bytes(buf), None
        return bytes(buf), 'io_step_limit'

    def _write_all(self, data, deadline):
        """Nonblocking bounded write. Returns (accepted, err). Zero-byte writes are not
        progress, and the deadline still governs. There is no rewrite of accepted bytes."""
        sent, view = 0, memoryview(data)
        for _ in range(MAX_IO_STEPS):
            if sent >= len(data):
                return sent, None
            now = self._os.monotonic()
            if now >= deadline:
                return sent, 'write_timeout'
            w = self._os.wait(self._fd, True, deadline - now)
            if w == HANGUP:
                return sent, 'disconnected'
            if w != READY:
                continue
            chunk = bytes(view[sent:sent + WRITE_CHUNK])
            try:
                n = self._os.write(self._fd, chunk)
            except BlockingIOError:
                continue
            except OSError:
                return sent, 'write_error'
            if type(n) is not int or n < 0 or n > len(chunk):
                return sent, 'write_error'
            sent += n
        return sent, 'io_step_limit'
