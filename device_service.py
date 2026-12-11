#!/usr/bin/env python3
"""SantaLink mailbox device service: loopback-only HTTP API over the ticket spool.

Owns the device queue, anonymous input outbox and local status. Modes (exactly one):
  qualification_hold  default. Nothing is rendered or printed; fgl_bitmap is refused.
  proof               --proof: inert SVG artifact per proof_svg ticket; never paper.
  bench_print         --bench-print: requires a private, operator-qualified
                      printer-profile.json. Only this mode constructs an enabled
                      usb_transport and a PrinterWorker. Never enabled by HTTP,
                      settings.json, install or update.
Secrets, ticket ids and artwork are never logged or echoed.
"""
from __future__ import annotations
import argparse, base64, binascii, fcntl, hashlib, hmac, json, logging, logging.handlers
import os, re, secrets, signal, stat, sys, threading, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

# Launched with python3 -I (no cwd/script-dir path injection); import only our own modules.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from ticket_queue import (TicketQueue, QueueError, KeyConflict, Blocked, NotFound, NotCancellable,
                          MAX_PAYLOAD, MAX_AUTH_SECONDS, PHYSICAL_FORMATS, valid_key)
from svg_guard import validate_svg, UnsafeSvg
import usb_transport as ut                      # importing opens nothing; only open_session() touches a device
from printer_worker import PrinterWorker
import video_health                             # importing performs no I/O; read_status() never raises

NAME = 'fpp-santalink'
MODE_HOLD, MODE_PROOF, MODE_BENCH = 'qualification_hold', 'proof', 'bench_print'
FGL_MAX_PAYLOAD = min(MAX_PAYLOAD, ut.MAX_PAYLOAD_BYTES)
DEFAULT_VALID_FOR = 5
PRINTER_PROFILE = 'printer-profile.json'
PROFILE_MAX_BYTES = 4096
PROFILE_FIELDS = ('device_path', 'vendor_id', 'product_id', 'serial', 'status_mode', 'status_mode_qualified',
                  'dpi', 'stock_width_mm', 'stock_length_mm', 'qualification_ref')
PROFILE_OPTIONAL = ('allow_low_paper',)
# Operator attestations, each the literal true, made after bench-testing this exact printer,
# firmware, presenter option, cable/hub and kernel (usb_transport.READBACK_QUALIFICATION).
PROFILE_ATTESTATIONS = ('operator_qualified', 'readback_qualified', 'presenter_qualified')
HOST = '127.0.0.1'
DEFAULT_PORT = 3471
MAX_BODY = 700000
MAX_B64 = 4 * ((MAX_PAYLOAD + 2) // 3)
EVENT_MAX_AGE = 10
INPUT_DEDUP_SECONDS = 86400
MAX_RETENTION_HOURS = 24
MAINTENANCE_SECONDS = 60
SETTINGS, DB_NAME, PROOF_MARKER = 'settings.json', 'queue.sqlite3', '.santalink-proofs'
PID_FILE, LOCK_FILE = 'worker.pid', 'worker.lock'
_TOKEN_RE = re.compile(r'[A-Za-z0-9_-]{32,128}')
_SHA_RE = re.compile(r'[0-9a-f]{64}')
_PROOF_PATH = re.compile(r'/proofs/([A-Za-z0-9_-]{8,100})\.svg')
_CANCEL_PATH = re.compile(r'/jobs/([A-Za-z0-9_-]{8,100})/cancel')
_AFTER_Q = re.compile(r'after=(\d{1,18})')

log = logging.getLogger(NAME)
log.addHandler(logging.NullHandler())
log.propagate = False


class ConfigError(RuntimeError): pass


class HttpError(Exception):
    def __init__(self, status, code):
        super().__init__(code); self.status, self.code = status, code


# --- private config -----------------------------------------------------------
def atomic_write(path, data, mode=0o600):
    path = Path(path)
    tmp = path.with_name(f'.{path.name}.{secrets.token_hex(6)}.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data); f.flush(); os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try: os.unlink(tmp)
        except OSError: pass
        raise
    try:
        dfd = os.open(path.parent, os.O_RDONLY)
        try: os.fsync(dfd)
        finally: os.close(dfd)
    except OSError:
        pass


def initialize_config(data_dir):
    """Explicit, idempotent initializer (pluginctl install, tests). Never rotates an
    existing token or instance id; always disabled by default; real printing forced off."""
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True); os.chmod(data_dir, 0o700)
    path = data_dir / SETTINGS
    cfg = json.loads(path.read_text()) if path.exists() else {}
    if not isinstance(cfg, dict): raise ConfigError('settings.json is not an object')
    cfg.setdefault('enabled', False)
    cfg.setdefault('payload_retention_hours', MAX_RETENTION_HOURS)
    cfg.setdefault('port', DEFAULT_PORT)
    cfg['real_printing'] = False; cfg['transport'] = 'disabled'
    for legacy in ('device_path', 'server_url'):   # never accepted as configuration
        cfg.pop(legacy, None)
    if not (isinstance(cfg.get('api_token'), str) and _TOKEN_RE.fullmatch(cfg['api_token'])):
        cfg['api_token'] = secrets.token_urlsafe(32)
    try: uuid.UUID(str(cfg.get('instance_id')))
    except ValueError: cfg['instance_id'] = str(uuid.uuid4())
    atomic_write(path, (json.dumps(cfg, indent=2) + '\n').encode(), 0o600)
    return cfg


def load_config(data_dir):
    path = Path(data_dir) / SETTINGS
    try:
        st = path.stat(); cfg = json.loads(path.read_text())
    except (OSError, ValueError):
        raise ConfigError('private settings missing or unreadable; run pluginctl install') from None
    if st.st_mode & 0o077: raise ConfigError('private settings must be mode 0600')
    if not isinstance(cfg, dict) or not isinstance(cfg.get('api_token'), str) or not _TOKEN_RE.fullmatch(cfg['api_token']):
        raise ConfigError('private settings lack a valid token')
    try: uuid.UUID(str(cfg.get('instance_id')))
    except ValueError: raise ConfigError('private settings lack an instance id') from None
    port, hours = cfg.get('port', DEFAULT_PORT), cfg.get('payload_retention_hours', MAX_RETENTION_HOURS)
    if not isinstance(port, int) or not 1024 <= port <= 65535: raise ConfigError('invalid port')
    if not isinstance(hours, (int, float)) or hours <= 0: raise ConfigError('invalid retention')
    cfg['payload_retention_hours'] = min(hours, MAX_RETENTION_HOURS)
    cfg['enabled'] = cfg.get('enabled') is True
    return cfg


def load_printer_profile(path):
    """Strictly load an operator-qualified, private printer profile. Raises ConfigError
    before anything constructs a transport or touches a device. Messages carry field
    codes only, never the serial or other values."""
    path = Path(path)
    try:
        st = os.lstat(path)
    except OSError:
        raise ConfigError('printer profile missing') from None
    if not stat.S_ISREG(st.st_mode): raise ConfigError('printer profile must be a regular file, not a symlink')
    if st.st_mode & 0o077: raise ConfigError('printer profile must be mode 0600')
    if st.st_uid != os.geteuid(): raise ConfigError('printer profile must be owned by the worker user')
    if st.st_size > PROFILE_MAX_BYTES: raise ConfigError('printer profile too large')
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0))
        try: raw = os.read(fd, PROFILE_MAX_BYTES + 1)
        finally: os.close(fd)
    except OSError:
        raise ConfigError('printer profile unreadable') from None
    if len(raw) > PROFILE_MAX_BYTES: raise ConfigError('printer profile too large')
    try:
        obj = _strict_json(raw)
    except HttpError:
        raise ConfigError('printer profile is not a strict JSON object') from None
    keys = set(obj)
    required = set(PROFILE_FIELDS) | set(PROFILE_ATTESTATIONS)
    if not required <= keys or not keys <= required | set(PROFILE_OPTIONAL):
        raise ConfigError('printer profile fields incomplete or unexpected')
    for a in PROFILE_ATTESTATIONS:
        if obj[a] is not True: raise ConfigError(f'printer profile not qualified: {a}')
    profile = ut.PrinterProfile(**{k: obj[k] for k in PROFILE_FIELDS + PROFILE_OPTIONAL if k in obj})
    try:
        profile.validate()
    except ut.ProfileError as e:
        raise ConfigError(f'printer profile refused: {e.code}') from None
    return profile


def build_bench_transport(profile_path):
    """Explicit --bench-print only. Returns (profile, transport). The transport constructor
    opens nothing; a device is opened only when the worker starts a qualified job.
    This qualified bench factory is the only place that selects the opt-in, read-only
    removal monitor (await_removal=True): after exact printed/presented evidence the
    session keeps reading until real removal, stop, disconnect or unknown evidence, so a
    late-taken ticket still releases its own lease. It does not qualify the printer."""
    profile = load_printer_profile(profile_path)
    return profile, ut.BocaUsbTransport(profile, enabled=True, await_removal=True)


# --- application --------------------------------------------------------------
def _strict_json(raw):
    def pairs(items):
        d = {}
        for k, v in items:
            if k in d: raise ValueError('duplicate key')
            d[k] = v
        return d
    def const(_c): raise ValueError('non-finite')
    try:
        obj = json.loads(raw.decode('utf-8'), object_pairs_hook=pairs, parse_constant=const)
    except (UnicodeDecodeError, ValueError):
        raise HttpError(400, 'invalid_json') from None
    if not isinstance(obj, dict): raise HttpError(400, 'invalid_json')
    return obj


def _keys(body, required, optional=()):
    keys = set(body)
    if not set(required) <= keys or not keys <= set(required) | set(optional):
        raise HttpError(400, 'unexpected_fields')


class DeviceApp:
    def __init__(self, data_dir, proof_dir, proof_mode=False, clock=time.time, *, bench_print=False,
                 printer_profile=None, transport=None, monotonic=time.monotonic, start_worker=True,
                 display_reader=None):
        """transport is injectable for tests. It is used only when bench_print is the literal
        True AND printer_profile validates AND transport.enabled is True; otherwise it is
        never touched (no worker exists, so open_session() can never be called).
        display_reader(data_dir) -> {'display_ready', 'code', 'age_s'} is injectable for tests;
        the default is the fixed-path, fail-closed video_health.read_status."""
        if proof_mode and bench_print:
            raise ConfigError('--proof and --bench-print are mutually exclusive')
        self.bench_print = bench_print is True
        if self.bench_print:
            if not isinstance(printer_profile, ut.PrinterProfile):
                raise ConfigError('bench print requires an operator-qualified printer profile')
            try:
                printer_profile.validate()
            except ut.ProfileError as e:
                raise ConfigError(f'printer profile refused: {e.code}') from None
            if transport is None or getattr(transport, 'enabled', False) is not True:
                raise ConfigError('bench print requires an explicitly enabled transport')
        self.printer_profile = printer_profile if self.bench_print else None
        self.mono = monotonic
        self.worker = None
        self.data_dir, self.proof_dir = Path(data_dir), Path(proof_dir)
        self.proof_mode, self.clock = bool(proof_mode), clock
        # The native video worker's exact --data argument is this folder's resolved path.
        self._display_data = str(self.data_dir.resolve())
        self._display_reader = display_reader or video_health.read_status
        cfg = load_config(self.data_dir)
        self._token = cfg['api_token'].encode()
        self.instance_id = cfg['instance_id']
        self.retention = cfg['payload_retention_hours'] * 3600
        self._prepare_proof_dir()
        db = self.data_dir / DB_NAME
        self.queue = TicketQueue(db, clock=clock)   # startup recovery: once per worker start
        try: os.chmod(db, 0o600)
        except OSError: pass
        self.lock = self.queue.lock                 # one lock for enqueue/proof/cancel/purge/intent
        self.maintenance()
        if self.bench_print:
            self.worker = PrinterWorker(self.queue, transport, monotonic=monotonic)
            if start_worker: self.worker.start()

    @property
    def mode(self):
        return MODE_BENCH if self.bench_print else MODE_PROOF if self.proof_mode else MODE_HOLD

    @property
    def physical(self):
        return self.worker is not None

    def _prepare_proof_dir(self):
        d = self.proof_dir
        if d.exists() and any(p.name != PROOF_MARKER for p in d.iterdir()) and not (d / PROOF_MARKER).exists():
            raise ConfigError('proof directory must be empty or dedicated to SantaLink proofs')
        d.mkdir(parents=True, exist_ok=True); os.chmod(d, 0o700)
        (d / PROOF_MARKER).touch(mode=0o600, exist_ok=True)

    def close(self):
        # An in-flight session that outlives the join fails closed: its callbacks hit a
        # closed database (-> transport unknown) and restart recovery marks it unknown.
        if self.worker is not None: self.worker.stop()
        with self.lock: self.queue.close()

    def authorized(self, header):
        if not isinstance(header, str) or not header.startswith('Bearer ') or len(header) > 300:
            hmac.compare_digest(b'x' * len(self._token), self._token)
            return False
        return hmac.compare_digest(header[7:].encode('utf-8', 'replace'), self._token)

    def display_status(self):
        """Separate from printing: never changes mode, real_printing or queue eligibility.
        Fixed code and age only; any reader problem is reported as not ready."""
        try:
            r = self._display_reader(self._display_data)
        except Exception:
            r = None
        if not isinstance(r, dict):
            return False, {'code': 'unavailable', 'age_s': None}
        code = r.get('code') if r.get('code') in video_health.CODES else 'unavailable'
        age = r.get('age_s')
        if type(age) not in (int, float) or age != age or not 0 <= age <= 3600:
            age = None
        ready = r.get('display_ready') is True and code == video_health.OK
        return ready, {'code': code, 'age_s': age}

    def status(self):
        ready, detail = self.display_status()    # RAM read outside the queue lock
        with self.lock:
            st = {'mode': self.mode, 'real_printing': self.physical,
                  'blocked': self.queue.blocked(), 'tickets': self.queue.list(), 'instance_id': self.instance_id,
                  'display_ready': ready, 'display_status': detail}
            if self.physical:   # opaque ids and fixed codes only; never payload or profile identity
                st['printer'] = {'block_reason': self.queue.block_reason(), 'presenter_lease_job': self.queue.lease_job(),
                                 'readback_qualification': ut.READBACK_QUALIFICATION}
            return st

    def submit_job(self, body, received=None):
        """received: device monotonic time at request receipt (before the body was read)."""
        received = self.mono() if received is None else received
        if isinstance(body, dict) and body.get('format') in PHYSICAL_FORMATS:
            return self._submit_physical(body, received)
        _keys(body, ('id', 'payload_b64', 'sha256', 'format'))
        key, b64, sha = body['id'], body['payload_b64'], body['sha256']
        if not valid_key(key): raise HttpError(400, 'invalid_id')
        if body['format'] != 'proof_svg': raise HttpError(400, 'unsupported_format')
        if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha): raise HttpError(400, 'invalid_sha256')
        if not isinstance(b64, str) or not b64 or len(b64) > MAX_B64: raise HttpError(413, 'payload_too_large')
        try:
            payload = base64.b64decode(b64.encode('ascii'), validate=True)
        except (UnicodeEncodeError, binascii.Error, ValueError):
            raise HttpError(400, 'invalid_base64') from None
        if not 1 <= len(payload) <= MAX_PAYLOAD: raise HttpError(413, 'payload_too_large')
        if not hmac.compare_digest(hashlib.sha256(payload).hexdigest(), sha): raise HttpError(422, 'digest_mismatch')
        with self.lock:   # idempotent re-delivery: never re-render, never revive
            existing = self.queue.get(key)
        if existing:
            if not hmac.compare_digest(existing['digest'], sha) or existing['format'] != 'proof_svg':
                raise HttpError(409, 'id_conflict')
            return 200, {'ticket': existing, 'duplicate': True}
        try:
            validate_svg(payload)
        except UnsafeSvg:
            raise HttpError(422, 'unsafe_svg') from None
        with self.lock:
            try:
                ticket, created = self.queue.add(key, payload, self._write_proof if self.proof_mode else None)
            except KeyConflict: raise HttpError(409, 'id_conflict') from None
            except Blocked as e: raise HttpError(423, e.code) from None
            except QueueError: raise HttpError(400, 'invalid_request') from None
            except OSError:
                log.error('proof artifact write failed'); raise HttpError(500, 'proof_write_failed') from None
        if created: log.info('ticket accepted status=%s', ticket['status'])
        return (201 if created else 200), {'ticket': ticket, 'duplicate': not created}

    def _submit_physical(self, body, received):
        """fgl_bitmap: only in bench_print mode. Never rendered as a proof, never a fallback."""
        if not self.physical: raise HttpError(409, 'physical_output_unavailable')
        _keys(body, ('id', 'payload_b64', 'sha256', 'format'), ('valid_for_seconds',))
        key, b64, sha, fmt = body['id'], body['payload_b64'], body['sha256'], body['format']
        valid_for = body.get('valid_for_seconds', DEFAULT_VALID_FOR)
        if type(valid_for) is not int or not 1 <= valid_for <= MAX_AUTH_SECONDS: raise HttpError(400, 'invalid_valid_for_seconds')
        if not valid_key(key): raise HttpError(400, 'invalid_id')
        if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha): raise HttpError(400, 'invalid_sha256')
        if not isinstance(b64, str) or not b64 or len(b64) > 4 * ((FGL_MAX_PAYLOAD + 2) // 3): raise HttpError(413, 'payload_too_large')
        try:
            payload = base64.b64decode(b64.encode('ascii'), validate=True)
        except (UnicodeEncodeError, binascii.Error, ValueError):
            raise HttpError(400, 'invalid_base64') from None
        if not 1 <= len(payload) <= FGL_MAX_PAYLOAD: raise HttpError(413, 'payload_too_large')
        if not hmac.compare_digest(hashlib.sha256(payload).hexdigest(), sha): raise HttpError(422, 'digest_mismatch')
        deadline = received + valid_for      # device monotonic clock, from request receipt
        with self.lock:
            existing = self.queue.get(key)
            if existing:   # identical re-delivery may only re-arm a definitely unsent job
                if not hmac.compare_digest(existing['digest'], sha) or existing['format'] != fmt:
                    raise HttpError(409, 'id_conflict')
                try: ticket, renewed = self.queue.renew(key, sha, fmt, deadline)
                except KeyConflict: raise HttpError(409, 'id_conflict') from None
                except Blocked as e: raise HttpError(423, e.code) from None
                if renewed:
                    self.worker.wake(); log.info('physical ticket authorization renewed')
                return 200, {'ticket': ticket, 'duplicate': True, 'renewed': renewed}
        if not ut.validate_fgl_payload(payload, self.printer_profile): raise HttpError(422, 'invalid_fgl_bitmap')
        with self.lock:
            try:
                ticket, created = self.queue.add_physical(key, payload, fmt, deadline)
            except KeyConflict: raise HttpError(409, 'id_conflict') from None
            except Blocked as e: raise HttpError(423, e.code) from None
            except QueueError: raise HttpError(400, 'invalid_request') from None
        if created:
            self.worker.wake(); log.info('physical ticket queued')
        return (201 if created else 200), {'ticket': ticket, 'duplicate': not created, 'renewed': False}

    def cancel_job(self, key):
        with self.lock:
            try: ticket = self.queue.cancel_unsent(key)
            except NotFound: raise HttpError(404, 'not_found') from None
            except NotCancellable: raise HttpError(409, 'not_cancellable') from None
            self._remove_proof(key)
        log.info('ticket cancelled')
        return {'ticket': ticket}

    def proof_bytes(self, key):
        with self.lock:
            t = self.queue.get(key)
            if not t or not t['proof_available']: raise HttpError(404, 'not_found')
            try: return (self.proof_dir / f'{key}.svg').read_bytes()
            except OSError: raise HttpError(404, 'not_found') from None

    def record_input(self, body):
        _keys(body, ('id', 'kind'))
        try: event, created = self.queue.record_input(body['id'], body['kind'])
        except KeyConflict: raise HttpError(409, 'id_conflict') from None
        except QueueError: raise HttpError(400, 'invalid_input') from None
        return (201 if created else 200), {'event': event, 'duplicate': not created}

    def events(self, after):
        events, last = self.queue.events_after(after, EVENT_MAX_AGE, 100)
        return {'events': events, 'last_seq': last}

    def purge(self, body):
        _keys(body, (), ('scope',))
        scope = body.get('scope', 'expired')
        if scope not in ('expired', 'all'): raise HttpError(400, 'invalid_scope')
        with self.lock:
            keys = self.queue.purge_payloads(self.retention if scope == 'expired' else 0)
            for k in keys: self._remove_proof(k)
            if scope == 'all': self.queue.clear_inputs()
            else: self.queue.expire_inputs(INPUT_DEDUP_SECONDS)
            self._sweep_proofs()
            blocked = self.queue.blocked()
        log.info('purge scope=%s proofs_removed=%d', scope, len(keys))
        return {'purged_proofs': len(keys), 'blocked': blocked}

    def maintenance(self):
        with self.lock:
            for k in self.queue.purge_payloads(self.retention): self._remove_proof(k)
            self.queue.expire_inputs(INPUT_DEDUP_SECONDS)
            self._sweep_proofs()

    def _write_proof(self, key, payload):
        atomic_write(self.proof_dir / f'{key}.svg', payload, 0o600)

    def _remove_proof(self, key):
        try: (self.proof_dir / f'{key}.svg').unlink()
        except FileNotFoundError: pass

    def _sweep_proofs(self):
        """Remove leftovers in the dedicated proof dir: temp files and artifacts whose
        ticket was purged/cancelled or never committed. Caller holds the lock."""
        for p in self.proof_dir.iterdir():
            n = p.name
            if n.startswith('.') and n.endswith('.tmp'):
                p.unlink()
            elif n.endswith('.svg') and valid_key(n[:-4]):
                t = self.queue.get(n[:-4])
                if not t or not t['proof_available']: p.unlink()


# --- HTTP ----------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version, sys_version = 'SantaLink', ''
    timeout = 10

    def log_message(self, *_a):   # http.server would log paths and ids
        pass

    def do_GET(self): self._dispatch('GET')
    def do_POST(self): self._dispatch('POST')
    def do_PUT(self): self._dispatch('PUT')
    def do_DELETE(self): self._dispatch('DELETE')
    def do_PATCH(self): self._dispatch('PATCH')

    def _dispatch(self, method):
        app = self.server.app
        received = app.mono()   # authorization leases are measured from request receipt
        try:
            self._check_host_origin()
            url = urlsplit(self.path); path, query = url.path, url.query
            if method == 'GET' and path == '/health' and not query:
                return self._json(200, {'ok': True})
            # Authenticate before any body byte is read.
            if not app.authorized(self.headers.get('Authorization')):
                raise HttpError(401, 'unauthorized')
            if query and not (method == 'GET' and path == '/events'):
                raise HttpError(400, 'unexpected_query')
            if method == 'GET':
                if path == '/status': return self._json(200, app.status())
                if path == '/events':
                    m = _AFTER_Q.fullmatch(query) if query else None
                    if query and not m: raise HttpError(400, 'invalid_after')
                    return self._json(200, app.events(int(m.group(1)) if m else 0))
                m = _PROOF_PATH.fullmatch(path)
                if m: return self._svg(app.proof_bytes(m.group(1)))
            elif method == 'POST':
                if path == '/jobs': return self._json(*app.submit_job(self._read_json(), received=received))
                if path == '/inputs': return self._json(*app.record_input(self._read_json()))
                if path == '/purge': return self._json(200, app.purge(self._read_json(allow_empty=True)))
                m = _CANCEL_PATH.fullmatch(path)
                if m:
                    if self._read_json(allow_empty=True): raise HttpError(400, 'unexpected_fields')
                    return self._json(200, app.cancel_job(m.group(1)))
            else:
                raise HttpError(405, 'method_not_allowed')
            raise HttpError(404, 'not_found')
        except HttpError as e:
            extra = {'WWW-Authenticate': 'Bearer'} if e.status == 401 else {}
            self._json(e.status, {'error': e.code}, extra)
        except Exception as e:  # no traceback: frames could hold request data
            log.error('internal error %s', type(e).__name__)
            self._json(500, {'error': 'internal'})

    def _check_host_origin(self):
        port = str(self.server.server_address[1])
        host = self.headers.get('Host')
        if host is not None:
            name, _, hport = host.strip().lower().partition(':')
            if name not in ('127.0.0.1', 'localhost') or (hport and hport != port):
                raise HttpError(421, 'misdirected')
        origin = self.headers.get('Origin')
        if origin is not None and origin not in (f'http://127.0.0.1:{port}', f'http://localhost:{port}'):
            raise HttpError(403, 'origin_forbidden')

    def _read_json(self, allow_empty=False):
        if self.headers.get('Transfer-Encoding'): raise HttpError(411, 'length_required')
        cl = self.headers.get('Content-Length')
        if cl is None or cl.strip() == '0':
            if allow_empty: return {}
            raise HttpError(411, 'length_required')
        cl = cl.strip()
        if not cl.isdigit() or len(cl) > 7: raise HttpError(400, 'invalid_length')
        n = int(cl)
        if n > MAX_BODY: raise HttpError(413, 'body_too_large')
        ctype = (self.headers.get('Content-Type') or '').split(';')[0].strip().lower()
        if ctype != 'application/json': raise HttpError(415, 'unsupported_media_type')
        raw = self.rfile.read(n)
        if len(raw) != n: raise HttpError(400, 'short_body')
        return _strict_json(raw)

    def _send(self, status, ctype, body, extra=None):
        self.send_response(status)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Connection', 'close')
        for k, v in (extra or {}).items(): self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def _json(self, status, obj, extra=None):
        self._send(status, 'application/json', json.dumps(obj, separators=(',', ':')).encode(), extra)

    def _svg(self, data):
        self._send(200, 'image/svg+xml', data, {
            'Content-Security-Policy': "default-src 'none'; img-src data:; style-src 'unsafe-inline'; sandbox",
            'Content-Disposition': 'inline; filename="proof.svg"'})


class LoopbackServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, app, port):
        super().__init__((HOST, port), Handler)
        self.app = app
        if self.server_address[0] != HOST:
            self.server_close(); raise RuntimeError('refusing non-loopback bind')


def make_server(app, port=0):
    if not isinstance(port, int) or not 0 <= port <= 65535: raise ValueError('invalid port')
    return LoopbackServer(app, port)


# --- worker entrypoint -----------------------------------------------------------
def setup_logging(logdir):
    """Single runtime log; WatchedFileHandler follows FPP's rotation. No own rotation."""
    if not logdir or any(isinstance(h, logging.handlers.WatchedFileHandler) for h in log.handlers): return
    try:
        h = logging.handlers.WatchedFileHandler(os.path.join(logdir, f'plugin-{NAME}.log'))
    except OSError:
        return
    h.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    log.addHandler(h); log.setLevel(logging.INFO)


def _drop_privileges(data_dir):
    """FPP hooks run as root; run the worker as the owner of its own data dir."""
    if os.geteuid() != 0: return
    st = os.stat(data_dir)
    if st.st_uid == 0: return
    os.setgroups([]); os.setgid(st.st_gid); os.setuid(st.st_uid)


def main(argv=None):
    p = argparse.ArgumentParser(description='SantaLink loopback device service (worker)')
    p.add_argument('--data', type=Path, required=True)
    p.add_argument('--proof-dir', type=Path)
    p.add_argument('--proof', action='store_true', help='explicit local rehearsal: SVG artifacts only, never paper')
    p.add_argument('--bench-print', action='store_true',
                   help='explicit bench activation: physical fgl_bitmap output via an operator-qualified private profile')
    p.add_argument('--printer-profile', type=Path,
                   help=f'--bench-print only: private 0600 profile (default: <data>/{PRINTER_PROFILE})')
    a = p.parse_args(argv)
    if a.proof and a.bench_print:
        sys.stderr.write('refused: --proof and --bench-print are mutually exclusive\n'); return 2
    if a.printer_profile and not a.bench_print:
        sys.stderr.write('refused: --printer-profile requires --bench-print\n'); return 2
    data = a.data.resolve(); proof_dir = (a.proof_dir or data / 'proofs').resolve()
    os.umask(0o077)
    _drop_privileges(data)
    lock_fd = os.open(data / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 3   # another worker owns this data dir
    setup_logging(os.environ.get('LOGDIR'))
    try:
        port = load_config(data)['port']
        profile = transport = None
        if a.bench_print:   # refuse incomplete qualification before any transport exists
            profile, transport = build_bench_transport((a.printer_profile or data / PRINTER_PROFILE).resolve())
        app = DeviceApp(data, proof_dir, proof_mode=a.proof, bench_print=a.bench_print,
                        printer_profile=profile, transport=transport)
        server = make_server(app, port)
    except (ConfigError, OSError) as e:
        msg = str(e) if isinstance(e, ConfigError) else type(e).__name__
        log.error('worker not started: %s', msg); sys.stderr.write(f'worker not started: {msg}\n')
        os.close(lock_fd)
        return 2
    pid_path = data / PID_FILE
    atomic_write(pid_path, json.dumps({'pid': os.getpid(), 'mode': app.mode}).encode(), 0o600)
    stop = threading.Event()

    def on_signal(_s, _f):
        stop.set(); threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, on_signal); signal.signal(signal.SIGINT, on_signal)

    def maint():
        while not stop.wait(MAINTENANCE_SECONDS):
            try: app.maintenance()
            except Exception as e: log.error('maintenance failed %s', type(e).__name__)
    threading.Thread(target=maint, daemon=True).start()
    log.info('worker started mode=%s listen=%s:%d real_printing=%s readback=%s', app.mode, HOST, port,
             'true' if app.physical else 'false', ut.READBACK_QUALIFICATION)
    try:
        server.serve_forever()
    finally:
        server.server_close(); app.close()
        try:
            if json.loads(pid_path.read_text()).get('pid') == os.getpid(): pid_path.unlink()
        except (OSError, ValueError): pass
        log.info('worker stopped')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
