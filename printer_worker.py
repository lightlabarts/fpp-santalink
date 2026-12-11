"""Background worker: one physical ticket at a time, from ticket_queue to a transport.

Only device_service constructs this, and only in explicit --bench-print mode with an
operator-qualified profile and an enabled transport. It never retries, never resends,
never retracts, and never treats a timeout as an empty presenter.

Per job:
  1. queue.next_physical(): expired authorizations become held; nothing is returned
     while output is uncertain or the presenter lease is held.
  2. transport.open_session(): any exception here is a definite refusal -> held(reason).
  3. session.print_ticket(key, payload, on_intent, on_evidence=...):
       on_intent   -> queue.begin_intent(): atomic check (still queued, not cancelled,
                      authorization unexpired, no uncertainty, no lease) and commit of
                      'submitting' + presenter lease before the first ticket byte.
       on_evidence -> queue.record_evidence(): printed/presented/removed made durable.
  4. queue.finish(result). Refused-before-intent becomes held; the worker then backs
     off and never re-attempts that job until the server explicitly renews it.
Unexpected exceptions: unsent stays held, anything after intent becomes unknown.
Logs carry fixed outcome/reason codes only: no job id, digest, payload or names.
"""
from __future__ import annotations
import hashlib, hmac, logging, threading, time

import usb_transport as ut

log = logging.getLogger('fpp-santalink.worker')   # propagates to the service's own log


class PrinterWorker:
    def __init__(self, queue, transport, *, monotonic=time.monotonic, poll_interval=0.5, refusal_backoff=2.0):
        self.queue, self.transport, self.mono = queue, transport, monotonic
        self.poll_interval = float(poll_interval)
        self.refusal_backoff = float(refusal_backoff)
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = None
        self._run_lock = threading.Lock()   # single physical job at a time, even if run_once is called directly

    # --- lifecycle ---
    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name='santalink-printer', daemon=True)
            self._thread.start()

    def stop(self, timeout=5.0):
        """Stop the loop and ask the transport (when it supports request_stop) to refuse any
        ticket not yet at intent and to end an opt-in removal monitor promptly. Nothing is
        sent, truncated or released: the in-flight job is finished from the evidence seen,
        so a presenter lease stays held and restart recovery marks it unknown."""
        self._stop.set(); self._wake.set()
        request_stop = getattr(self.transport, 'request_stop', None)
        if callable(request_stop):
            try:
                request_stop()
            except Exception as e:   # never a traceback: fixed code only
                log.error('printer transport stop failed %s', type(e).__name__)
        t = self._thread
        if t is not None:
            t.join(timeout)
        return t is None or not t.is_alive()

    def close(self, timeout=5.0):
        return self.stop(timeout)

    def wake(self):
        self._wake.set()

    def _loop(self):
        while not self._stop.is_set():
            try:
                outcome = self.run_once()
            except Exception as e:   # never a traceback: frames could hold payload bytes
                log.error('printer worker error %s', type(e).__name__)
                outcome = 'error'
            if outcome in ('refused', 'error'):
                self._stop.wait(self.refusal_backoff)      # no tight loop on a device refusal
            elif outcome is None:
                self._wake.wait(self.poll_interval); self._wake.clear()

    # --- one job ---
    def run_once(self):
        """Process at most one queued physical job. Returns None (nothing to do) or the
        TicketResult outcome / 'refused' / 'error'."""
        if not self._run_lock.acquire(blocking=False):
            return None
        try:
            return self._run_one()
        finally:
            self._run_lock.release()

    def _run_one(self):
        job = self.queue.next_physical(self.mono())
        if job is None:
            return None
        key, digest, payload, fmt = job
        if fmt != 'fgl_bitmap' or not hmac.compare_digest(hashlib.sha256(payload).hexdigest(), digest):
            self.queue.hold(key, 'payload_integrity')
            log.error('printer job refused reason=payload_integrity')
            return 'refused'
        try:
            session = self.transport.open_session()
        except ut.TransportError as e:
            self.queue.hold(key, e.code)
            log.info('printer session refused reason=%s', e.code)
            return 'refused'
        except Exception as e:
            self.queue.hold(key, 'session_open_failed')
            log.error('printer session refused reason=session_open_failed %s', type(e).__name__)
            return 'refused'

        def on_intent(job_id, sha256_hex):
            if job_id != key or not isinstance(sha256_hex, str) or not hmac.compare_digest(sha256_hex, digest):
                return False
            return self.queue.begin_intent(key, digest, self.mono()) is True

        def on_evidence(ev):
            return self.queue.record_evidence(key, ev) is True

        try:
            with session:
                result = session.print_ticket(key, payload, on_intent, on_evidence=on_evidence)
        except Exception as e:
            self.queue.worker_failure(key)
            log.error('printer session failed %s', type(e).__name__)
            return 'error'
        finally:
            payload = None   # drop our reference; the queue row released it at intent
        self.queue.finish(key, result)
        outcome = getattr(result, 'outcome', None)
        log.info('printer job outcome=%s reason=%s', outcome if outcome in (
            ut.REFUSED, ut.UNKNOWN, ut.PRINTED, ut.PRESENTED, ut.REMOVED) else 'unrecognized',
            getattr(result, 'reason', 'unrecognized') if isinstance(getattr(result, 'reason', None), str) else 'unrecognized')
        return 'refused' if outcome == ut.REFUSED else (outcome or 'error')
