"""Durable mailbox-side spool, including the physical (bench) job state machine.

This module neither contacts Santa nor interprets names. The LOF coordinator
supplies immutable ticket requests. A key is bound forever to one payload hash
and one format; the row (id, digest, format, status, evidence flags, reason) is
a nonpersonal tombstone kept after the payload expires so re-delivery can never
print or render twice.

Exactly one process (the device service) should own the database. Constructing
TicketQueue performs crash recovery, so construct it once per worker start,
never per request:
  * submitting/sent/printed/presented -> unknown   (never resumed, never resent)
  * queued -> held('restarted')                    (stale authorizations never replay)
  * the presenter lease is kept exactly as it was.

Physical job states (format 'fgl_bitmap'):
  queued      payload retained, authorization deadline (caller's monotonic clock) set.
  held        definitely unsent; reason says why (preflight refusal, expired
              authorization, restart, purge). Needs an explicit renew to run again.
  cancelled   definitely unsent; payload released.
  submitting  intent committed: the payload may be on the wire. Payload released.
  printed / presented / removed   durable evidence streamed from the transport.
  unknown     paper output ambiguous. Blocks all new work until a person resolves it.

The presenter lease (one row) is taken in the same transaction as intent and is
released only by a 'removed' outcome for exactly the job that holds it. Purge,
cancel, restart, install and update never clear it; there is no API to do so.
"""
from __future__ import annotations
import hashlib, hmac, re, sqlite3, threading, time
from pathlib import Path

KEY_RE = re.compile(r'[A-Za-z0-9_-]{8,100}', re.ASCII)
MAX_PAYLOAD = 512000
UNCERTAIN = ('unknown', 'submitting', 'sent')          # output may have happened: blocks new work
IN_FLIGHT = ('submitting', 'sent', 'printed', 'presented')   # restart -> unknown
OUTPUT_PENDING = ('unknown', 'submitting', 'sent', 'printed', 'presented')
CANCELLABLE = ('held_for_qualification', 'proof_ready', 'cancelled', 'queued', 'held')
RENEWABLE = ('queued', 'held')                         # definitely unsent
PROOF_FORMAT = 'proof_svg'
PHYSICAL_FORMATS = ('fgl_bitmap',)
MAX_AUTH_SECONDS = 10
INPUT_KINDS = ('button', 'letter')
_RANK = {'submitting': 0, 'printed': 1, 'presented': 2, 'removed': 3}
_REASON_RE = re.compile(r'[a-z0-9_]{1,48}', re.ASCII)
_COLS = ('id,digest,status,created,updated,proof,length(payload) AS payload_len,format,reason,'
         'ev_printed,ev_presented,ev_removed,auth_deadline')
_MIGRATIONS = (('proof', 'INTEGER NOT NULL DEFAULT 0'), ('purged', 'REAL'),
               ('format', "TEXT NOT NULL DEFAULT 'proof_svg'"), ('reason', 'TEXT'),
               ('ev_printed', 'INTEGER NOT NULL DEFAULT 0'), ('ev_presented', 'INTEGER NOT NULL DEFAULT 0'),
               ('ev_removed', 'INTEGER NOT NULL DEFAULT 0'), ('auth_deadline', 'REAL'))


class QueueError(ValueError): pass
class KeyConflict(QueueError): pass
class NotFound(QueueError): pass
class NotCancellable(QueueError): pass


class Blocked(QueueError):
    """code: 'output_uncertain' | 'presenter_occupied' | 'printer_busy' (fixed, nonpersonal)."""
    def __init__(self, code='output_uncertain'):
        super().__init__(code); self.code = code


def valid_key(key):
    return isinstance(key, str) and KEY_RE.fullmatch(key) is not None


def _reason(r):
    return r if isinstance(r, str) and _REASON_RE.fullmatch(r) else 'unrecognized'


def _in(values):
    return ','.join('?' * len(values))


def uncertain_count(path):
    """Read-only count of rows/leases that must be resolved by a person; no recovery, no schema changes."""
    p = Path(path)
    if not p.exists():
        return 0
    db = sqlite3.connect(p.resolve().as_uri() + '?mode=ro', uri=True)
    try:
        try:
            n = db.execute(f'SELECT COUNT(*) FROM tickets WHERE status IN ({_in(OUTPUT_PENDING)})', OUTPUT_PENDING).fetchone()[0]
        except sqlite3.OperationalError as e:
            if 'no such table' not in str(e): raise
            n = 0
        try:
            n += db.execute('SELECT COUNT(*) FROM presenter_lease').fetchone()[0]
        except sqlite3.OperationalError as e:
            if 'no such table' not in str(e): raise
        return n
    finally:
        db.close()


class TicketQueue:
    def __init__(self, path, clock=time.time, recover=True):
        self.lock = threading.RLock(); self.clock = clock
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        # NAS/SD friendly: rollback journal, full sync; never WAL.
        self.db.execute('PRAGMA journal_mode=DELETE'); self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('PRAGMA fullfsync=ON')
        with self.lock, self.db:
            self.db.execute('CREATE TABLE IF NOT EXISTS tickets (id TEXT PRIMARY KEY, digest TEXT NOT NULL, payload BLOB NOT NULL, status TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL)')
            cols = {r[1] for r in self.db.execute('PRAGMA table_info(tickets)')}
            for col, ddl in _MIGRATIONS:   # additive migrations from earlier schemas
                if col not in cols:
                    self.db.execute(f'ALTER TABLE tickets ADD COLUMN {col} {ddl}')
            self.db.execute('CREATE INDEX IF NOT EXISTS tickets_created ON tickets(created)')
            # At most one physical ticket may occupy the presenter, across restarts.
            self.db.execute('CREATE TABLE IF NOT EXISTS presenter_lease (id INTEGER PRIMARY KEY CHECK (id=1), job TEXT NOT NULL, since REAL NOT NULL)')
            # AUTOINCREMENT: sequence numbers are never reused after expiry.
            self.db.execute('CREATE TABLE IF NOT EXISTS inputs (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, created REAL NOT NULL)')
            if recover:
                now = self.clock()
                self.db.execute(f"UPDATE tickets SET status='unknown',reason='restart_in_flight',updated=? WHERE status IN ({_in(IN_FLIGHT)})",
                                (now, *IN_FLIGHT))
                self.db.execute("UPDATE tickets SET status='held',reason='restarted',auth_deadline=NULL,updated=? WHERE status='queued'", (now,))

    # --- tickets -------------------------------------------------------------
    def enqueue(self, key, payload):
        """Original API: hold the ticket for qualification (no rendering, no transport)."""
        return self.add(key, payload)[0]

    def add(self, key, payload, write_proof=None):
        """proof_svg rows. Returns (ticket, created). write_proof(key, payload) runs inside
        the lock, before the row is committed; if it raises, no row is created."""
        if not valid_key(key): raise QueueError('Invalid idempotency key')
        if not isinstance(payload, bytes) or not 1 <= len(payload) <= MAX_PAYLOAD: raise QueueError('Invalid bounded ticket payload')
        digest = hashlib.sha256(payload).hexdigest()
        with self.lock:
            old = self._row(key)
            if old:
                if not hmac.compare_digest(old['digest'], digest) or old['format'] != PROOF_FORMAT:
                    raise KeyConflict('A ticket key cannot be reused for different artwork')
                return self._safe(old), False
            code = self.block_reason()
            if code: raise Blocked(code)
            if write_proof: write_proof(key, payload)
            now = self.clock()
            with self.db:
                self.db.execute('INSERT INTO tickets (id,digest,payload,status,created,updated,proof,format) VALUES (?,?,?,?,?,?,?,?)',
                                (key, digest, payload, 'proof_ready' if write_proof else 'held_for_qualification', now, now,
                                 1 if write_proof else 0, PROOF_FORMAT))
            return self.get(key), True

    def add_physical(self, key, payload, fmt, auth_deadline):
        """Queue one physical job with an authorization deadline (caller's monotonic clock).
        Returns (ticket, created). An existing identical row is returned untouched."""
        if fmt not in PHYSICAL_FORMATS: raise QueueError('Unsupported physical format')
        if not valid_key(key): raise QueueError('Invalid idempotency key')
        if not isinstance(payload, bytes) or not 1 <= len(payload) <= MAX_PAYLOAD: raise QueueError('Invalid bounded ticket payload')
        if isinstance(auth_deadline, bool) or not isinstance(auth_deadline, (int, float)): raise QueueError('Invalid authorization')
        digest = hashlib.sha256(payload).hexdigest()
        with self.lock:
            old = self._row(key)
            if old:
                if not hmac.compare_digest(old['digest'], digest) or old['format'] != fmt:
                    raise KeyConflict('A ticket key cannot be reused for different artwork')
                return self._safe(old), False
            code = self.block_reason()
            if code: raise Blocked(code)
            if self._other_queued(key): raise Blocked('printer_busy')
            now = self.clock()
            with self.db:
                self.db.execute('INSERT INTO tickets (id,digest,payload,status,created,updated,proof,format,auth_deadline) VALUES (?,?,?,?,?,?,?,?,?)',
                                (key, digest, payload, 'queued', now, now, 0, fmt, float(auth_deadline)))
            return self.get(key), True

    def renew(self, key, digest, fmt, auth_deadline):
        """Identical re-delivery may (re)arm authorization only while definitely unsent and
        the payload is still retained. Returns (ticket, renewed). Never revives
        cancelled/unknown/submitting/printed/presented/removed rows and never changes bytes."""
        with self.lock:
            row = self._row(key)
            if not row: raise NotFound('Unknown ticket')
            if not hmac.compare_digest(row['digest'], digest) or row['format'] != fmt:
                raise KeyConflict('A ticket key cannot be reused for different artwork')
            if row['status'] not in RENEWABLE or not row['payload_len']:
                return self._safe(row), False
            code = self.block_reason()
            if code: raise Blocked(code)
            if self._other_queued(key): raise Blocked('printer_busy')
            with self.db:
                self.db.execute("UPDATE tickets SET status='queued',reason=NULL,auth_deadline=?,updated=? WHERE id=? AND status IN (?,?)",
                                (float(auth_deadline), self.clock(), key, *RENEWABLE))
            return self.get(key), True

    def get(self, key):
        with self.lock:
            row = self._row(key)
            return self._safe(row) if row else None

    def list(self):
        with self.lock: return [self._safe(r) for r in self.db.execute(f'SELECT {_COLS} FROM tickets ORDER BY created DESC LIMIT 100')]

    def block_reason(self):
        """None, 'output_uncertain' (unknown/in flight) or 'presenter_occupied' (lease held,
        or printed/presented without observed removal)."""
        with self.lock:
            if self.db.execute(f'SELECT 1 FROM tickets WHERE status IN ({_in(UNCERTAIN)}) LIMIT 1', UNCERTAIN).fetchone():
                return 'output_uncertain'
            if (self.lease_job() is not None or
                    self.db.execute("SELECT 1 FROM tickets WHERE status IN ('printed','presented') LIMIT 1").fetchone()):
                return 'presenter_occupied'
            return None

    def blocked(self):
        return self.block_reason() is not None

    def lease_job(self):
        with self.lock:
            r = self.db.execute('SELECT job FROM presenter_lease WHERE id=1').fetchone()
            return r[0] if r else None

    def mark_unknown(self, key):
        with self.lock, self.db: self.db.execute("UPDATE tickets SET status='unknown',updated=? WHERE id=?", (self.clock(), key))

    def cancel_unsent(self, key):
        """Cancellation and begin_intent share one lock: whichever commits first wins."""
        with self.lock:
            row = self._row(key)
            if not row: raise NotFound('Unknown ticket')
            if row['status'] not in CANCELLABLE: raise NotCancellable('Cannot cancel an outcome after sending may have begun')
            if row['status'] != 'cancelled':
                now = self.clock()
                with self.db:
                    self.db.execute("UPDATE tickets SET status='cancelled',payload=x'',proof=0,auth_deadline=NULL,purged=COALESCE(purged,?),updated=? WHERE id=?", (now, now, key))
            return self.get(key)

    # --- physical worker interface (printer_worker only) -----------------------
    def next_physical(self, now):
        """Hold expired authorizations, then return (key, digest, payload, format) for the
        oldest queued physical job, or None if nothing is runnable or output is blocked."""
        with self.lock:
            with self.db:
                self.db.execute("UPDATE tickets SET status='held',reason='authorization_expired',auth_deadline=NULL,updated=? "
                                "WHERE status='queued' AND (auth_deadline IS NULL OR auth_deadline<=?)", (self.clock(), now))
            if self.block_reason():
                return None
            r = self.db.execute("SELECT id,digest,payload,format FROM tickets WHERE status='queued' AND length(payload)>0 "
                                "ORDER BY created,id LIMIT 1").fetchone()
            return (r['id'], r['digest'], bytes(r['payload']), r['format']) if r else None

    def begin_intent(self, key, digest, now):
        """Atomic gate before the first ticket byte. True only after 'submitting' and the
        presenter lease are committed (synchronous=FULL). Otherwise the row stays
        definitely unsent: cancelled stays cancelled, queued becomes held(reason)."""
        with self.lock:
            row = self._row(key)
            if not row or row['format'] not in PHYSICAL_FORMATS or row['status'] != 'queued':
                return False
            if not hmac.compare_digest(row['digest'], digest):
                reason = 'digest_mismatch'
            elif not row['payload_len']:
                reason = 'payload_purged'
            elif row['auth_deadline'] is None or not now < row['auth_deadline']:
                reason = 'authorization_expired'
            else:
                reason = self.block_reason()
            ts = self.clock()
            with self.db:
                if reason:
                    self.db.execute("UPDATE tickets SET status='held',reason=?,auth_deadline=NULL,updated=? WHERE id=? AND status='queued'",
                                    (reason, ts, key))
                    return False
                # The payload is released at intent: a submitting row can never be resent.
                self.db.execute("UPDATE tickets SET status='submitting',reason=NULL,auth_deadline=NULL,payload=x'',"
                                "purged=COALESCE(purged,?),updated=? WHERE id=? AND status='queued'", (ts, ts, key))
                self.db.execute('INSERT INTO presenter_lease (id,job,since) VALUES (1,?,?)', (key, ts))
            return True

    def record_evidence(self, key, ev):
        """Durably record streamed transport evidence. Returns True only once committed."""
        if not isinstance(ev, dict): return False
        printed = ev.get('printed_ack') is True
        waiting = ev.get('presenter_waiting') is True
        removed = ev.get('presenter_removed') is True
        unknown_codes = bool(ev.get('unknown_codes'))
        with self.lock:
            row = self._row(key)
            if not row or self.lease_job() != key:
                return False
            st = row['status']
            if st not in ('submitting', 'printed', 'presented', 'removed', 'unknown'):
                return False
            if st == 'unknown' or unknown_codes:
                new, reason = 'unknown', ('unknown_status' if unknown_codes else row['reason'])
            else:
                cand = 'removed' if removed else 'presented' if waiting else 'printed' if printed else st
                new = cand if _RANK[cand] > _RANK[st] else st
                reason = row['reason']
            with self.db:
                self.db.execute('UPDATE tickets SET status=?,reason=?,ev_printed=MAX(ev_printed,?),ev_presented=MAX(ev_presented,?),'
                                'ev_removed=MAX(ev_removed,?),updated=? WHERE id=?',
                                (new, reason, int(printed), int(waiting or removed), int(removed and new != 'unknown'),
                                 self.clock(), key))
            return True

    def finish(self, key, result):
        """Record a TicketResult. Only a 'removed' outcome for the exact lease holder
        releases the lease. Anything unexpected after intent becomes unknown."""
        outcome = getattr(result, 'outcome', None)
        reason = _reason(getattr(result, 'reason', None))
        with self.lock:
            row = self._row(key)
            if not row: return None
            st, now = row['status'], self.clock()
            with self.db:
                if st == 'queued':
                    if outcome == 'refused' and getattr(result, 'definitely_no_ticket_bytes', False) is True:
                        self.db.execute("UPDATE tickets SET status='held',reason=?,auth_deadline=NULL,updated=? WHERE id=?", (reason, now, key))
                    else:   # bytes without a committed intent should be impossible: fail closed
                        self.db.execute("UPDATE tickets SET status='unknown',reason='intent_not_recorded',auth_deadline=NULL,updated=? WHERE id=?", (now, key))
                elif st in ('submitting', 'printed', 'presented', 'removed', 'unknown'):
                    flags = (int(getattr(result, 'printed_ack', False) is True), int(getattr(result, 'presented', False) is True))
                    if st != 'unknown' and outcome == 'removed' and getattr(result, 'lease_releasable', False) is True:
                        new = 'removed'
                    elif st != 'unknown' and outcome in ('printed', 'presented'):
                        new = outcome if _RANK[outcome] > _RANK[st] else st
                        if new == 'removed': new = 'presented'   # removal must come with a removed outcome
                    else:
                        new = 'unknown'
                    self.db.execute('UPDATE tickets SET status=?,reason=?,ev_printed=MAX(ev_printed,?),ev_presented=MAX(ev_presented,?),'
                                    'ev_removed=MAX(ev_removed,?),updated=? WHERE id=?',
                                    (new, reason, *flags, int(new == 'removed'), now, key))
                    if new == 'removed':
                        self.db.execute('DELETE FROM presenter_lease WHERE id=1 AND job=?', (key,))
                # held/cancelled: intent was refused and already recorded; nothing to change.
            return self.get(key)

    def hold(self, key, reason):
        """Definite refusal before intent (e.g. session could not open)."""
        with self.lock, self.db:
            self.db.execute("UPDATE tickets SET status='held',reason=?,auth_deadline=NULL,updated=? WHERE id=? AND status='queued'",
                            (_reason(reason), self.clock(), key))

    def worker_failure(self, key):
        """Unexpected exception around a session: unsent stays unsent, anything after intent is unknown."""
        with self.lock, self.db:
            now = self.clock()
            self.db.execute("UPDATE tickets SET status='held',reason='worker_exception',auth_deadline=NULL,updated=? WHERE id=? AND status='queued'", (now, key))
            self.db.execute(f"UPDATE tickets SET status='unknown',reason='worker_exception',updated=? WHERE id=? AND status IN ({_in(IN_FLIGHT)})",
                            (now, key, *IN_FLIGHT))

    # --- retention -------------------------------------------------------------
    def purge_payloads(self, max_age):
        """Drop payloads (and mark proofs gone) for tickets at least max_age old. Queued
        physical jobs losing their payload become held('payload_purged'). Status/digest
        tombstones, uncertainty and the presenter lease are untouched. Returns keys
        whose proof artifact must be deleted by the caller."""
        now = self.clock(); cutoff = now - max_age
        with self.lock, self.db:
            keys = [r[0] for r in self.db.execute('SELECT id FROM tickets WHERE created<=? AND proof=1', (cutoff,))]
            self.db.execute("UPDATE tickets SET status='held',reason='payload_purged',auth_deadline=NULL,updated=? WHERE status='queued' AND created<=?", (now, cutoff))
            self.db.execute("UPDATE tickets SET payload=x'',proof=0,purged=COALESCE(purged,?) WHERE created<=? AND (length(payload)>0 OR proof=1)", (now, cutoff))
            return keys

    def delete_expired_payloads(self, max_age=86400):
        # Keep nonpersonal idempotency tombstones and uncertain status; only payload expires.
        return self.purge_payloads(max_age)

    # --- anonymous input outbox ------------------------------------------------
    def record_input(self, key, kind):
        """Returns (event, created). A repeated id never creates a second event."""
        if not valid_key(key): raise QueueError('Invalid input id')
        if kind not in INPUT_KINDS: raise QueueError('Invalid input kind')
        with self.lock:
            row = self.db.execute('SELECT * FROM inputs WHERE id=?', (key,)).fetchone()
            if row:
                if row['kind'] != kind: raise KeyConflict('An input id cannot be reused for a different kind')
                return self._event(row), False
            with self.db:
                self.db.execute('INSERT INTO inputs (id,kind,created) VALUES (?,?,?)', (key, kind, self.clock()))
            return self._event(self.db.execute('SELECT * FROM inputs WHERE id=?', (key,)).fetchone()), True

    def events_after(self, after, max_age=10, limit=100):
        with self.lock:
            rows = self.db.execute('SELECT * FROM inputs WHERE seq>? AND created>=? ORDER BY seq LIMIT ?',
                                   (int(after), self.clock() - max_age, int(limit))).fetchall()
            last = self.db.execute('SELECT COALESCE(MAX(seq),0) FROM inputs').fetchone()[0]
            return [self._event(r) for r in rows], last

    def expire_inputs(self, max_age=86400):
        with self.lock, self.db: self.db.execute('DELETE FROM inputs WHERE created<?', (self.clock() - max_age,))

    def clear_inputs(self):
        # Sequence numbers keep increasing (AUTOINCREMENT), so pollers never see reuse.
        with self.lock, self.db: self.db.execute('DELETE FROM inputs')

    def close(self): self.db.close()

    def _row(self, key):
        return self.db.execute(f'SELECT {_COLS} FROM tickets WHERE id=?', (key,)).fetchone()

    def _other_queued(self, key):
        return self.db.execute(f"SELECT 1 FROM tickets WHERE status='queued' AND id<>? AND format IN ({_in(PHYSICAL_FORMATS)}) LIMIT 1",
                               (key, *PHYSICAL_FORMATS)).fetchone() is not None

    @staticmethod
    def _safe(r):
        """Nonpersonal view: never the payload, never anything derived from artwork content."""
        d = {k: r[k] for k in ['id', 'digest', 'status', 'created', 'updated']}
        d['proof_available'] = bool(r['proof']); d['payload_retained'] = bool(r['payload_len'])
        d['format'] = r['format']; d['reason'] = r['reason']
        d['evidence'] = {'printed_ack': bool(r['ev_printed']), 'presented': bool(r['ev_presented']),
                         'removed': bool(r['ev_removed'])}
        return d

    @staticmethod
    def _event(r):
        return {'type': 'input', 'seq': r['seq'], 'id': r['id'], 'kind': r['kind'], 'created': r['created']}
