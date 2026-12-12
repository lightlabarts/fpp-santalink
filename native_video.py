#!/usr/bin/env python3
"""FPP-native live video controller for the SantaLink mailbox HDMI (candidate; not yet integrated).

One exclusive owner of a MAILBOX VIDEO session. It never touches Santa, audio, GPIO,
volume, the printer or fppd itself.

How a session works, using only FPP's normal web API:
  1. Read-only preflight. The original playlist must be exactly 'Standby', slot 1 must be
     playing the expected Standby file, and slots 2-5 must be idle. Config shapes must be
     valid, and no SantaLink entry or HDMI-A-1 group may already exist.
  2. StopNow, but only that guarded Standby playlist. Two hardware decoders cannot run at
     once (bench evidence: there is not enough memory).
  3. Read-merge-write ONE own urisrc input source, then call input-sources/apply.
  4. Wait until the preview passes an injected CONTENT validator and the VM health shows
     frames advancing. An HTTP 200 alone proves nothing: the preview can be a black
     placeholder.
  5. Read-merge-write ONE own HDMI video output group (videoSource=<own node>,
     streamSlots=[1]), then call groups/apply.
  6. Hold until stop, the bench deadline, a stream outage, foreign activity, or the receiver's
     own preview failing the content check for more than 3 s (re-probed at most 1 Hz while
     live; VM frame counters alone cannot see a dead Pi decoder). While everything is healthy,
     an optional injected publisher writes a private RAM heartbeat (video_health.py) at most
     2 Hz; qualified=True only in --activate with every profile qualification flag set.
  7. Cleanup always runs, in this order: withdraw our own RAM heartbeat (no network), then own
     group, then own source (each removed only when
     its id, name and fingerprint still match), then the sink settings we touched, then
     restart the exact Standby playlist with the captured repeat flag, but only if the player
     is still idle.

The default is a GET-only plan. The bench mode is explicit and lasts at most 60 s.
Persistent activation additionally needs operator-set qualification flags in the private
profile; this module never sets them itself.

None of this proves anything about the physical HDMI picture. A human must look at the
display.
"""
import argparse, fcntl, hashlib, ipaddress, json, math, os, re, secrets, signal, stat, subprocess, sys, time
import urllib.error, urllib.parse, urllib.request
from dataclasses import dataclass, fields
from pathlib import Path

EXPECTED_PLAYLIST = 'Standby'
EXPECTED_SLOT1_MEDIA = 'Copy of Establishing connection (1).mp4'
CONNECTOR = 'HDMI-A-1'
STREAM_PORT = 3472
OWN_STREAM_SLOTS = [1]
SINK_KEYS = ('PipeWireVideoSinkName',) + tuple(f'PipeWireVideoSinkName_{s}' for s in range(2, 6))
NAME_RE = re.compile(r'SantaLink[A-Za-z0-9_-]{0,48}')
SOURCE_KEYS = ('id', 'name', 'enabled', 'type', 'uri', 'bufferSec', 'width', 'height', 'framerate', 'audioEnabled')
GROUP_KEYS = ('id', 'name', 'enabled', 'videoSource', 'members', 'streamSlots')
STATE_FILE = 'native-video-state.json'
PID_FILE = 'native-video.pid'
LOCK_FILE = 'native-video.lock'
MAX_BENCH_SECONDS = 60
MIN_POLL = 0.5   # at most 2 Hz for any polling loop
RECEIVER_PROBE_INTERVAL = 1.0   # live receiver preview content check: at most 1 Hz
RECEIVER_STALE_S = 3.0          # no valid receiver probe for longer than this ends the session
HEARTBEAT_INTERVAL = MIN_POLL   # RAM heartbeat writes: at most 2 Hz
SRC = '/api/pipewire/video/input-sources'
GRP = '/api/pipewire/video/groups'


class NativeVideoError(RuntimeError):
    """str() is always a fixed code. Never raw bodies, names, settings or URLs."""


class NativeVideoUncertain(NativeVideoError):
    pass


class HttpFailure(NativeVideoError):
    pass


def _fp(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(',', ':')).encode()).hexdigest()[:24]


def _slug(name):
    # pipewire.php: preg_replace('/[^a-zA-Z0-9_]/', '_', strtolower(name))
    return re.sub(r'[^a-zA-Z0-9_]', '_', name.lower())


def source_node_name(source_id, name):
    # pipewire.php: "fpp_video_src_" . id . "_" . slug. This is also the intervideosink
    # channel that VideoInputManager uses.
    return f'fpp_video_src_{source_id}_{_slug(name)}'


def gray_stddev(values):
    values = list(values)
    if not values:
        return 0.0
    mean = sum(values) / len(values)
    return math.sqrt(sum((v - mean) ** 2 for v in values) / len(values))


@dataclass(frozen=True)
class NativeVideoProfile:
    stream_url: str
    source_name: str = 'SantaLink-Live'
    group_name: str = 'SantaLink-HDMI'
    connector: str = CONNECTOR
    width: int = 1280
    height: int = 720
    framerate: int = 20
    buffer_sec: float = 0.5
    startup_deadline_s: float = 30.0
    stale_after_s: float = 3.0
    enabled: bool = False
    display_qualified: bool = False
    neutral_fallback_qualified: bool = False
    fallback_playlist: str = EXPECTED_PLAYLIST
    fallback_media: str = EXPECTED_SLOT1_MEDIA

    @classmethod
    def from_mapping(cls, data):
        if not isinstance(data, dict) or set(data) - {f.name for f in fields(cls)} or 'stream_url' not in data:
            raise NativeVideoError('invalid_profile_keys')
        return cls(**data)

    def validate(self):
        if not isinstance(self.stream_url, str):
            raise NativeVideoError('invalid_stream_url')
        u = urllib.parse.urlsplit(self.stream_url)
        try:
            port = u.port
        except ValueError:
            raise NativeVideoError('invalid_stream_url') from None
        if (u.scheme != 'http' or u.username or u.password or u.query or u.fragment
                or u.path != '/live.ts' or port != STREAM_PORT):
            raise NativeVideoError('invalid_stream_url')
        try:
            ip = ipaddress.ip_address(u.hostname or '')
        except ValueError:
            raise NativeVideoError('stream_host_must_be_ip') from None
        if (ip.version != 4 or not ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_unspecified or ip.is_multicast):
            raise NativeVideoError('stream_host_must_be_private_ipv4')
        for name in (self.source_name, self.group_name):
            if not isinstance(name, str) or not NAME_RE.fullmatch(name):
                raise NativeVideoError('own_names_must_start_with_SantaLink')
        if _slug(self.source_name) == _slug(self.group_name):
            raise NativeVideoError('own_names_must_differ')
        if (self.fallback_playlist, self.fallback_media) not in ((EXPECTED_PLAYLIST, EXPECTED_SLOT1_MEDIA), ('SantaLink-Tonight-20261211', 'SantaLink-Tonight-Welcome-20261211.mp4')):
            raise NativeVideoError('fallback_pair_not_allowed')
        if self.connector != CONNECTOR:
            raise NativeVideoError('connector_must_be_HDMI-A-1')
        if (self.width, self.height) != (1280, 720) or type(self.framerate) is not int or not 1 <= self.framerate <= 30:
            raise NativeVideoError('invalid_video_format')
        for value, lo, hi, code in ((self.buffer_sec, 0.1, 3.0, 'invalid_buffer'),
                                    (self.startup_deadline_s, 5.0, 30.0, 'startup_deadline_out_of_range'),
                                    (self.stale_after_s, 1.0, 3.0, 'stale_threshold_out_of_range')):
            if type(value) not in (int, float) or not lo <= value <= hi:
                raise NativeVideoError(code)
        for flag in (self.enabled, self.display_qualified, self.neutral_fallback_qualified):
            if type(flag) is not bool:
                raise NativeVideoError('qualification_flags_must_be_bool')

    @property
    def health_url(self):
        u = urllib.parse.urlsplit(self.stream_url)
        return urllib.parse.urlunsplit(('http', u.netloc, '/health', '', ''))

    @property
    def activation_qualified(self):
        return self.enabled is True and self.display_qualified is True and self.neutral_fallback_qualified is True


class UrllibFppClient:
    """Loopback FPP API client plus the single fixed VM health URL. Errors carry codes only."""

    def __init__(self, base='http://127.0.0.1', *, health_url, timeout=6.0):
        u = urllib.parse.urlsplit(base)
        if (u.scheme != 'http' or u.hostname not in ('127.0.0.1', 'localhost', '::1') or u.path not in ('', '/')
                or u.query or u.fragment or u.username or u.password):
            raise NativeVideoError('fpp_must_be_loopback')
        self.base = base.rstrip('/')
        self.health_url = health_url
        self.timeout = timeout

    def _open(self, url, *, method='GET', data=None, ctype=None, limit=1_048_576):
        req = urllib.request.Request(url, data=data, method=method,
                                     headers={'Accept': 'application/json', **({'Content-Type': ctype} if ctype else {})})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                raw = r.read(limit + 1)
        except urllib.error.HTTPError as e:
            code = e.code
            e.close()
            raise HttpFailure(f'http_{int(code)}') from None
        except Exception:
            raise HttpFailure('http_unavailable') from None
        if len(raw) > limit:
            raise HttpFailure('http_oversize')
        return raw

    def _path(self, path):
        if not path.startswith('/api/') or '..' in path:
            raise NativeVideoError('invalid_api_path')
        return self.base + path

    @staticmethod
    def _json(raw, *, lenient=False):
        try:
            return json.loads(raw)
        except ValueError:
            if lenient:
                return {}
            raise HttpFailure('http_bad_json') from None

    def get_json(self, path):
        return self._json(self._open(self._path(path)))

    def post_json(self, path, body):
        return self._json(self._open(self._path(path), method='POST', data=json.dumps(body).encode(),
                                     ctype='application/json'), lenient=True)

    def put_text(self, path, text):
        return self._json(self._open(self._path(path), method='PUT', data=text.encode(), ctype='text/plain'),
                          lenient=True)

    def get_bytes(self, path, limit):
        return self._open(self._path(path), limit=limit)

    def get_health(self, url):
        if url != self.health_url:
            raise NativeVideoError('health_url_not_configured')
        return self._json(self._open(url, limit=65536))


class FfmpegGrayValidator:
    """External-worker JPEG content check, mirroring qa/bench_native_video_input.py:
    scale to 32x18 gray and reject when the spatial std-dev < 8. No Pillow, no shell."""

    def __init__(self, ffmpeg, threshold=8.0):
        p = Path(ffmpeg)
        if not p.is_absolute() or not p.is_file() or not os.access(p, os.X_OK):
            raise NativeVideoError('ffmpeg_validator_unavailable')
        self.ffmpeg = str(p)
        self.threshold = threshold

    def __call__(self, raw):
        try:
            r = subprocess.run([self.ffmpeg, '-v', 'error', '-f', 'image2pipe', '-i', 'pipe:0', '-vf',
                                'scale=32:18,format=gray', '-frames:v', '1', '-f', 'rawvideo', 'pipe:1'],
                               input=raw, capture_output=True, timeout=8)
        except (OSError, subprocess.SubprocessError):
            return False
        return r.returncode == 0 and len(r.stdout) == 576 and gray_stddev(r.stdout) >= self.threshold


def _slots(status):
    slots = status.get('streamSlots') if isinstance(status, dict) else None
    if not isinstance(slots, list):
        return None
    return {s['slot']: s for s in slots if isinstance(s, dict) and type(s.get('slot')) is int}


def _playlist(status):
    cp = status.get('current_playlist') if isinstance(status, dict) else None
    return cp.get('playlist') if isinstance(cp, dict) else None


def original_problems(status, playlist=EXPECTED_PLAYLIST, media=EXPECTED_SLOT1_MEDIA):
    """Problems with the guarded original state: Standby playing on slot 1, slots 2-5 idle."""
    if not isinstance(status, dict) or not isinstance(status.get('current_playlist'), dict):
        return ['status_shape']
    p = []
    if _playlist(status) != playlist:
        p.append('original_playlist_mismatch')
    if status.get('status_name') != 'playing':
        p.append('original_not_playing')
    if type(status.get('repeat_mode')) is not int or status.get('repeat_mode') not in (0, 1):
        p.append('repeat_mode_unknown')
    slots = _slots(status)
    if slots is None or any(i not in slots for i in range(1, 6)):
        p.append('slot_readback_missing')
    else:
        if slots[1].get('status') != 'playing' or slots[1].get('mediaFilename') != media:
            p.append('slot1_media_mismatch')
        if any(slots[i].get('status') != 'idle' for i in range(2, 6)):
            p.append('foreign_slot_busy')
    return p


def player_idle(status):
    slots = _slots(status)
    return (isinstance(status, dict) and _playlist(status) == '' and status.get('status_name') == 'idle'
            and slots is not None and all(slots.get(i, {}).get('status') == 'idle' for i in range(1, 6)))


class NativeVideoController:
    def __init__(self, profile, client, *, data_dir=None, preview_validator=None,
                 clock=time.monotonic, sleep=time.sleep, poll_interval=MIN_POLL, health_publisher=None):
        profile.validate()
        if type(poll_interval) not in (int, float) or poll_interval < MIN_POLL:
            raise NativeVideoError('poll_faster_than_2hz')
        self.profile, self.client, self.validator = profile, client, preview_validator
        self.clock, self.sleep, self.poll = clock, sleep, poll_interval
        self.data_dir = Path(data_dir) if data_dir is not None else None
        # Optional display heartbeat writer (video_health.HealthPublisher or a test fake).
        # None (the default) means nothing is ever written to RAM.
        self.health = health_publisher
        self.st = None
        self._frames = self._frame_at = None
        self._advanced = False
        self._qualified = False
        self._rx_ok_at = self._rx_probe_at = None
        self._rx_latest = False
        self._hb_at = None
        self._hb_count = 0

    # ---- private state (own provenance only; never other entries, raw configs or URLs) ----
    def _state_path(self):
        if self.data_dir is None:
            raise NativeVideoError('data_dir_required')
        d = self.data_dir
        if d.is_symlink() or not d.is_dir() or stat.S_IMODE(d.stat().st_mode) & 0o077:
            raise NativeVideoError('data_dir_must_be_private_directory')
        p = d / STATE_FILE
        if p.is_symlink():
            raise NativeVideoError('redirected_state_file')
        return p

    def load_state(self):
        p = self._state_path()
        if not p.exists():
            return None
        try:
            st = json.loads(p.read_text())
        except (OSError, ValueError):
            raise NativeVideoError('unreadable_state_refuse') from None
        if not isinstance(st, dict) or st.get('version') != 1:
            raise NativeVideoError('unreadable_state_refuse')
        return st

    def _save(self):
        p = self._state_path()
        tmp = p.with_name(f'.{STATE_FILE}.{secrets.token_hex(4)}')
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        try:
            os.write(fd, (json.dumps(self.st, indent=1, sort_keys=True) + '\n').encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, p)

    # ---- reads ----
    def _status(self):
        return self.client.get_json('/api/system/status')

    def _setting(self, key):
        d = self.client.get_json('/api/settings/' + key)
        # Unknown unset settings are serialized by FPP/PHP as []; known ones are objects.
        if d == []:
            d = {}
        if not isinstance(d, dict) or ('value' in d and not isinstance(d['value'], str)):
            raise NativeVideoError('settings_shape')
        return {'present': 'value' in d, 'value': d.get('value', '')}

    def _doc(self, path, key):
        d = self.client.get_json(path)
        if not isinstance(d, dict) or not isinstance(d.get(key), list) or not all(isinstance(e, dict) for e in d[key]):
            raise NativeVideoError('config_shape_' + key)
        return d

    def _read_all(self):
        return {'status': self._status(), 'sources': self._doc(SRC, 'videoInputSources'),
                'groups': self._doc(GRP, 'videoOutputGroups'), 'settings': {k: self._setting(k) for k in SINK_KEYS}}

    def _config_problems(self, snap):
        p = []
        for e in snap['sources']['videoInputSources']:
            n = e.get('name')
            if isinstance(n, str) and (n.startswith('SantaLink') or _slug(n) == _slug(self.profile.source_name)):
                p.append('santalink_source_already_present')
        for g in snap['groups']['videoOutputGroups']:
            n = g.get('name')
            if isinstance(n, str) and (n.startswith('SantaLink') or _slug(n) == _slug(self.profile.group_name)):
                p.append('santalink_group_already_present')
            members = g.get('members') if isinstance(g.get('members'), list) else []
            if g.get('enabled') and any(isinstance(m, dict) and m.get('type') == 'hdmi'
                                         and m.get('connector') == self.profile.connector for m in members):
                p.append('connector_used_by_other_group')
        return sorted(set(p))

    def _health_tick(self):
        now = self.clock()
        try:
            h = self.client.get_health(self.profile.health_url)
        except Exception:
            h = None
        if isinstance(h, dict):
            if getattr(self, '_screen_only', False) and h.get('experienceMode') != 'screen':
                return 'screen_mode_required'
            if h.get('encoderRunning') is False:
                return 'encoder_stopped'
            if h.get('coordinatorFresh') is not True:
                return 'coordinator_stale'
            f = h.get('frames')
            if h.get('encoderRunning') is True and type(f) is int and f >= 1 and f != self._frames:
                if self._frames is not None:
                    self._advanced = True
                self._frames, self._frame_at = f, now
        if self._frame_at is None:
            self._frame_at = now
        return 'stream_stale' if now - self._frame_at > self.profile.stale_after_s else None

    def _reset_health(self):
        self._frames = self._frame_at = None
        self._advanced = False

    # ---- plan (GET only) ----
    def plan(self):
        report = {'mode': 'plan', 'writes_performed': False, 'physical_display_verified': False,
                  'proposed': {'source_type': 'urisrc', 'connector': self.profile.connector,
                               'stream_slots': OWN_STREAM_SLOTS, 'stops_original_playlist': self.profile.fallback_playlist},
                  'activation_qualified': self.profile.activation_qualified,
                  'preview_validator_configured': self.validator is not None}
        try:
            snap = self._read_all()
        except NativeVideoError as e:
            report.update(problems=[str(e)], ready_for_session=False)
            return report
        except Exception:
            report.update(problems=['fpp_readback_unavailable'], ready_for_session=False)
            return report
        problems = original_problems(snap['status'], self.profile.fallback_playlist, self.profile.fallback_media) + self._config_problems(snap)
        self._reset_health()
        report['stream_health_ok'] = self._health_tick() is None and self._frames is not None
        if not report['stream_health_ok']:
            problems.append('stream_not_healthy')
        if self.data_dir is not None:
            try:
                st = self.load_state()
                report['previous_session_phase'] = st.get('phase') if st else None
                if st and st.get('phase') != 'clean':
                    problems.append('unreconciled_previous_session')
            except NativeVideoError as e:
                problems.append(str(e))
        report.update(problems=problems, ready_for_session=not problems,
                      other_source_count=len(snap['sources']['videoInputSources']),
                      other_group_count=len(snap['groups']['videoOutputGroups']),
                      sink_settings_present=sum(v['present'] for v in snap['settings'].values()))
        return report

    # ---- session ----
    def run(self, *, mode, bench_seconds=None, activate=False, should_stop=lambda: False):
        if mode == 'bench':
            if type(bench_seconds) is not int or not 1 <= bench_seconds <= MAX_BENCH_SECONDS:
                raise NativeVideoError('bench_seconds_1_to_60_required')
        elif mode == 'screen':
            if self.profile.enabled is not True:
                raise NativeVideoError('screen_session_not_enabled')
        elif mode == 'activate':
            if activate is not True or not self.profile.activation_qualified:
                raise NativeVideoError('activation_not_qualified')
        else:
            raise NativeVideoError('unknown_mode')
        if self.validator is None:
            raise NativeVideoError('preview_content_validator_required')
        prev = self.load_state()
        if prev and prev.get('phase') != 'clean':
            raise NativeVideoError('unreconciled_previous_session')
        self._screen_only = mode == 'screen'
        report = {'mode': mode, 'writes_performed': False, 'physical_display_verified': False}
        try:
            snap = self._read_all()
        except NativeVideoError as e:
            return {**report, 'refused': [str(e)]}
        except Exception:
            return {**report, 'refused': ['fpp_readback_unavailable']}
        problems = original_problems(snap['status'], self.profile.fallback_playlist, self.profile.fallback_media) + self._config_problems(snap)
        self._reset_health()
        if self._health_tick() is not None or self._frames is None:
            problems.append('stream_not_healthy')
        if problems:
            return {**report, 'refused': problems}

        # Human qualification is never synthesized: bench always publishes qualified=False.
        self._qualified = mode == 'activate' and self.profile.activation_qualified is True
        self._rx_ok_at = self._rx_probe_at = self._hb_at = None
        self._rx_latest = False
        self._hb_count = 0
        self.st = {'version': 1, 'session': secrets.token_hex(8), 'mode': mode, 'phase': 'preflight',
                   'original': {'playlist': self.profile.fallback_playlist, 'media': self.profile.fallback_media, 'repeat': snap['status']['repeat_mode'] == 1},
                   'stopped_original': False, 'standby_start_sent': False,
                   'sources_preflight_fp': _fp(snap['sources']), 'groups_preflight_fp': _fp(snap['groups']),
                   'settings_before': snap['settings'], 'uncertain': [], 'notes': []}
        self._save()
        reason = None
        try:
            reason = self._start_and_hold(mode, bench_seconds, should_stop)
        except NativeVideoError as e:
            reason = str(e)
        except Exception:
            reason = 'internal_error'
        finally:
            self._cleanup()
        return {**report, 'writes_performed': True, 'end_reason': reason, 'phase': self.st['phase'],
                'uncertain': list(self.st['uncertain']), 'notes': list(self.st['notes']),
                'own_source_write_attempted': bool(self.st.get('source', {}).get('post_attempted')),
                'own_group_write_attempted': bool(self.st.get('group', {}).get('post_attempted')),
                'standby_restored': bool(self.st.get('original_restored')),
                'display_heartbeat_writes': self._hb_count, 'display_heartbeat_qualified': self._qualified}

    def _cmd(self, name, args):
        self.client.post_json('/api/command/' + urllib.parse.quote(name), args)

    def _wait(self, predicate, seconds):
        end = self.clock() + seconds
        while True:
            try:
                s = self._status()
                if predicate(s):
                    return s
            except Exception:
                pass
            if self.clock() >= end:
                return None
            self.sleep(self.poll)

    def _start_and_hold(self, mode, bench_seconds, should_stop):
        # Re-verify immediately before the only playlist command, then record intent first.
        if original_problems(self._status(), self.profile.fallback_playlist, self.profile.fallback_media):
            raise NativeVideoError('precondition_changed')
        self.st.update(phase='stopping_original', stopped_original=True)
        self._save()
        started = self.clock()
        try:
            self._cmd('Stop Now', [])
        except HttpFailure:
            pass   # outcome unknown: verify by readback, never resend
        if self._wait(player_idle, 6.0) is None:
            raise NativeVideoError('original_stop_unconfirmed')
        deadline = started + self.profile.startup_deadline_s

        node = self._add_source()
        self._reset_health()
        while True:
            if should_stop():
                return 'operator_stop'
            fault = self._health_tick()
            if fault:
                return fault
            if self._advanced:
                t0 = self.clock()
                if self._preview_ok():
                    self._rx_ok_at = self._rx_probe_at = t0
                    self._rx_latest = True
                    break
            if self.clock() >= deadline:
                return 'startup_deadline_exceeded'
            self.sleep(self.poll)
        self._add_group(node)
        self.st['phase'] = 'live'
        self._save()       # the only journal write for the live phase; heartbeats go to RAM only

        end = self.clock() + bench_seconds if mode == 'bench' else None
        status_fail_since = None
        while True:
            if should_stop():
                return 'operator_stop'
            if end is not None and self.clock() >= end:
                return 'bench_deadline'
            fault = self._health_tick()
            if fault:
                return fault
            fault = self._receiver_tick()
            if fault:
                return fault
            status_ok = False
            try:
                s = self._status()
                status_fail_since = None
                slots = _slots(s) or {}
                if _playlist(s) != '' or any(slots.get(i, {}).get('status') != 'idle' for i in range(1, 6)):
                    return 'foreign_activity'
                status_ok = True
            except Exception:
                status_fail_since = status_fail_since or self.clock()
                if self.clock() - status_fail_since > self.profile.stale_after_s:
                    return 'fpp_status_unavailable'
            if status_ok:
                fault = self._maybe_publish()
                if fault:
                    return fault
            elif self._withdraw_heartbeat():
                return 'display_heartbeat_failed'
            self.sleep(self.poll)

    # ---- live receiver content + display heartbeat ----
    def _receiver_tick(self):
        """Re-check the receiver's own preview content at most 1 Hz while live. Identical frames
        are NOT a fault (an idle scene can be legitimately static); only a failed, unavailable
        or black/flat preview counts. Freshness is the probe START time, so a slow validator can
        never extend it."""
        now = self.clock()
        if self._rx_probe_at is None or now - self._rx_probe_at >= RECEIVER_PROBE_INTERVAL:
            self._rx_probe_at = now
            ok = self._preview_ok()
            self._rx_latest = ok
            if ok:
                self._rx_ok_at = now
            elif self._withdraw_heartbeat():
                return 'display_heartbeat_failed'
        if self._rx_ok_at is None or self.clock() - self._rx_ok_at > RECEIVER_STALE_S:
            return 'receiver_content_stale'
        return None

    def _maybe_publish(self):
        if self.health is None:
            return None
        now = self.clock()
        if not self._rx_latest or self._rx_ok_at is None or now - self._rx_ok_at > RECEIVER_STALE_S:
            return None
        if self._hb_at is not None and now - self._hb_at < HEARTBEAT_INTERVAL:
            return None
        try:
            self.health.publish(qualified=self._qualified, phase='live')
        except Exception:
            return 'display_heartbeat_failed'      # fail closed: never live without a good writer
        self._hb_at = now
        self._hb_count += 1
        return None

    def _withdraw_heartbeat(self):
        """Remove only our own RAM packet. Returns True when the writer failed."""
        published, self._hb_at = self._hb_at is not None, None
        if self.health is None or not published:
            return False
        try:
            self.health.clear()
        except Exception:
            return True
        return False

    def _clear_heartbeat(self):
        """Unconditional own-packet clear before any cleanup network request. Never raises."""
        self._hb_at = None
        if self.health is None:
            return
        try:
            self.health.clear()
        except Exception:
            if isinstance(self.st, dict) and isinstance(self.st.get('notes'), list):
                self._note('notes', 'display_heartbeat_clear_failed')

    def _preview_ok(self):
        sid = self.st['source']['id']
        try:
            raw = self.client.get_bytes(f'{SRC}/{sid}/preview?width=320', 2_000_000)
        except Exception:
            return False
        if not isinstance(raw, (bytes, bytearray)) or not raw.startswith(b'\xff\xd8'):
            return False
        try:
            return self.validator(bytes(raw)) is True
        except Exception:
            return False

    def _merge_write(self, path, key, preflight_fp, entry):
        doc = self._doc(path, key)
        if _fp(doc) != preflight_fp:
            raise NativeVideoError(key + '_changed_concurrently')
        others = list(doc[key])
        new = dict(doc)      # top-level unknown keys preserved
        new[key] = others + [entry]
        self.client.post_json(path, new)
        after = self._doc(path, key)
        mine = [e for e in after[key] if e.get('id') == entry['id']]
        rest = [e for e in after[key] if e.get('id') != entry['id']]
        if (len(mine) != 1 or _fp({k: mine[0].get(k) for k in entry}) != _fp(entry) or _fp(rest) != _fp(others)
                or {k: v for k, v in after.items() if k != key} != {k: v for k, v in doc.items() if k != key}):
            raise NativeVideoUncertain(key + '_write_unverified')

    @staticmethod
    def _next_id(entries):
        ids = [e['id'] for e in entries if type(e.get('id')) is int]
        return max(ids + [9000]) + 1

    def _add_source(self):
        p = self.profile
        doc = self._doc(SRC, 'videoInputSources')
        sid = self._next_id(doc['videoInputSources'])
        entry = {'id': sid, 'name': p.source_name, 'enabled': True, 'type': 'urisrc', 'uri': p.stream_url,
                 'bufferSec': p.buffer_sec, 'width': p.width, 'height': p.height, 'framerate': p.framerate,
                 'audioEnabled': False}
        node = source_node_name(sid, p.source_name)
        self.st['phase'] = 'adding_source'
        self.st['source'] = {'id': sid, 'name': p.source_name, 'fp': _fp(entry), 'node': node, 'post_attempted': True}
        self._save()
        self._merge_write(SRC, 'videoInputSources', self.st['sources_preflight_fp'], entry)
        self.st['source']['apply_attempted'] = True
        self._save()
        resp = self.client.post_json(SRC + '/apply', {})
        ok = isinstance(resp, dict) and resp.get('status') == 'OK' and any(
            isinstance(s, dict) and s.get('id') == sid and s.get('enabled') is True and s.get('pipeWireNodeName') == node
            for s in resp.get('sources') or [])
        if not ok:
            raise NativeVideoError('source_apply_unconfirmed')
        return node

    def _add_group(self, node):
        p = self.profile
        doc = self._doc(GRP, 'videoOutputGroups')
        gid = self._next_id(doc['videoOutputGroups'])
        entry = {'id': gid, 'name': p.group_name, 'enabled': True, 'videoSource': node,
                 'members': [{'type': 'hdmi', 'connector': p.connector, 'scaling': 'fit'}],
                 'streamSlots': list(OWN_STREAM_SLOTS)}
        self.st['phase'] = 'adding_group'
        self.st['group'] = {'id': gid, 'name': p.group_name, 'fp': _fp(entry), 'post_attempted': True}
        self._save()
        self._merge_write(GRP, 'videoOutputGroups', self.st['groups_preflight_fp'], entry)
        self.st['group']['apply_attempted'] = True
        self._save()
        resp = self.client.post_json(GRP + '/apply', {})
        # apply silently skips an HDMI member whose connector it does not recognise, so the
        # consumer list must show ours.
        ok = isinstance(resp, dict) and resp.get('status') == 'OK' and any(
            isinstance(c, dict) and c.get('groupId') == gid and c.get('type') == 'hdmi'
            and c.get('connector') == p.connector and c.get('sourceNode') == node for c in resp.get('consumers') or [])
        try:
            self.st['settings_post'] = {k: self._setting(k) for k in SINK_KEYS}
            self._save()
        except Exception:
            pass
        if not ok:
            raise NativeVideoError('hdmi_consumer_not_configured')
        # FPP gates ALL output consumers on the PRIMARY sink setting, even when
        # a group targets a persistent input rather than a media slot.
        if self._setting(SINK_KEYS[0])['value'] != 'fpp_video_bus':
            raise NativeVideoError('primary_video_routing_not_enabled')

    # ---- cleanup / reconcile ----
    def _remove_own(self, path, key, prov, own_keys):
        doc = self._doc(path, key)
        matches = [e for e in doc[key] if e.get('id') == prov['id']]
        if not matches:
            return False
        e = matches[0]
        if len(matches) != 1 or e.get('name') != prov['name'] or _fp({k: e.get(k) for k in own_keys}) != prov['fp']:
            raise NativeVideoUncertain(key + '_ownership_changed')
        others = [x for x in doc[key] if x is not e]
        new = dict(doc)
        new[key] = others
        self.client.post_json(path, new)
        after = self._doc(path, key)
        if any(x.get('id') == prov['id'] for x in after[key]) or _fp(after[key]) != _fp(others):
            raise NativeVideoUncertain(key + '_removal_unverified')
        return True

    def _note(self, bucket, code):
        if code not in self.st[bucket]:
            self.st[bucket].append(code)

    def _cleanup(self):
        self._clear_heartbeat()          # first, before any cleanup network request
        st = self.st
        st['phase'] = 'cleaning'
        self._save()
        g = st.get('group') or {}
        if g.get('post_attempted') and not g.get('removed'):
            pre = None
            try:
                pre = {k: self._setting(k) for k in SINK_KEYS}
            except Exception:
                self._note('uncertain', 'settings_unreadable_before_cleanup')
            removed = False
            try:
                removed = self._remove_own(GRP, 'videoOutputGroups', g, GROUP_KEYS)
                g['removed'] = True
            except NativeVideoError as e:
                self._note('uncertain', str(e))
            except Exception:
                self._note('uncertain', 'group_cleanup_failed')
            self._save()
            if g.get('removed') and (removed or g.get('apply_attempted')):
                try:
                    r = self.client.post_json(GRP + '/apply', {})
                    if not (isinstance(r, dict) and r.get('status') == 'OK'):
                        raise NativeVideoError('x')
                except Exception:
                    self._note('uncertain', 'group_cleanup_apply_unconfirmed')
                if g.get('apply_attempted') and pre is not None:
                    self._restore_settings(pre)
            self._save()
        s = st.get('source') or {}
        if s.get('post_attempted') and not s.get('removed'):
            try:
                removed = self._remove_own(SRC, 'videoInputSources', s, SOURCE_KEYS)
                s['removed'] = True
                if removed or s.get('apply_attempted'):
                    r = self.client.post_json(SRC + '/apply', {})
                    if not (isinstance(r, dict) and r.get('status') == 'OK'):
                        self._note('uncertain', 'source_cleanup_apply_unconfirmed')
            except NativeVideoError as e:
                self._note('uncertain', str(e))
            except Exception:
                self._note('uncertain', 'source_cleanup_failed')
            self._save()
        if st.get('stopped_original') and not st.get('original_restored'):
            self._restore_original()
        st['phase'] = 'uncertain' if st['uncertain'] else 'clean'
        self._save()

    def _restore_settings(self, pre):
        before = self.st['settings_before']
        post = self.st.get('settings_post') or {}
        for i, k in enumerate(SINK_KEYS, 1):
            # Preserve a concurrent change made by someone else during the session; otherwise
            # return to our captured before-value.
            intended = pre[k] if (k in post and pre.get(k) != post[k]) else before[k]
            target = intended['value'] if intended['present'] else ''
            try:
                cur = self._setting(k)
                if cur['value'] == target:
                    if not intended['present'] and cur['present']:
                        self._note('notes', f'sink_setting_{i}_was_unset_now_empty')
                    continue
                self.client.put_text('/api/settings/' + k, target)
                if self._setting(k)['value'] != target:
                    raise NativeVideoError('x')
                if not intended['present']:
                    self._note('notes', f'sink_setting_{i}_was_unset_now_empty')
            except Exception:
                self._note('uncertain', f'sink_setting_{i}_restore_unconfirmed')

    def _restore_original(self):
        st = self.st
        status = None
        for _ in range(3):
            try:
                status = self._status()
                break
            except Exception:
                self.sleep(self.poll)
        if status is None:
            self._note('uncertain', 'standby_restore_status_unknown')
            return
        want_repeat = 1 if st['original']['repeat'] else 0

        def restored(s):
            slots = _slots(s) or {}
            return (_playlist(s) == st['original']['playlist'] and s.get('status_name') == 'playing'
                    and s.get('repeat_mode') == want_repeat
                    and slots.get(1, {}).get('mediaFilename') == st['original'].get('media', EXPECTED_SLOT1_MEDIA))

        if restored(status):
            st['original_restored'] = True
            return
        if not player_idle(status):
            self._note('uncertain', 'original_playlist_replaced_by_operator')   # never override
            return
        if st.get('standby_start_sent'):
            self._note('uncertain', 'standby_restore_already_attempted')         # never blindly repeat
            return
        st['standby_start_sent'] = True
        self._save()
        try:
            self._cmd('Start Playlist', [st['original']['playlist'], 'true' if st['original']['repeat'] else 'false', 'false', 'false'])
        except HttpFailure:
            pass
        if self._wait(restored, 10.0) is not None:
            st['original_restored'] = True
        else:
            self._note('uncertain', 'standby_restore_unconfirmed')

    def reconcile(self):
        st = self.load_state()
        if not st or st.get('phase') == 'clean':
            return {'mode': 'reconcile', 'phase': 'clean', 'writes_performed': False}
        self.st = st
        st['previous_uncertain'] = st.get('uncertain', [])
        st['uncertain'] = []
        st.setdefault('notes', [])
        try:
            self._cleanup()
        except Exception:
            self._note('uncertain', 'reconcile_failed')
            st['phase'] = 'uncertain'
            self._save()
        return {'mode': 'reconcile', 'phase': st['phase'], 'uncertain': list(st['uncertain']),
                'standby_restored': bool(st.get('original_restored')), 'writes_performed': True,
                'physical_display_verified': False}


# ---- CLI: default read-only plan; explicit bench (<=60 s); qualified --activate ----
HERE = Path(__file__).resolve()


def _load_video_health():
    """Import the installed sibling video_health.py by exact path (no sys.path search)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location('santalink_video_health', HERE.parent / 'video_health.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _private_file(path):
    p = Path(path)
    if p.is_symlink() or not p.is_file() or stat.S_IMODE(p.stat().st_mode) & 0o077:
        raise NativeVideoError('profile_must_be_private_regular_file')
    return p


def _argv_of(pid):
    try:
        return [x.decode(errors='replace') for x in Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0') if x]
    except OSError:
        return None


def _verified(pid, data):
    args = _argv_of(pid)
    if not isinstance(args, list) or args.count(str(HERE)) != 1:
        return False
    index = args.index(str(HERE))
    tail = args[index + 1:]
    return (index > 0 and tail.count('--data') == 1 and '--data' in tail[:-1]
            and tail[tail.index('--data') + 1] == str(data)
            and sum(x in tail for x in ('--activate', '--bench-seconds', '--reconcile', '--screen-only')) == 1)


def _assert_clean_shutdown(data):
    """Never let an upgrade discard orphaned native routing provenance."""
    if not data.exists():
        return
    if data.is_symlink() or not data.is_dir():
        raise NativeVideoError('invalid_stop_data_directory')
    lock = data / LOCK_FILE
    if lock.is_symlink():
        raise NativeVideoError('redirected_lock_file')
    fd = None
    try:
        if lock.exists():
            fd = os.open(lock, os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0))
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise NativeVideoError('worker_lock_still_held') from None
        state = data / STATE_FILE
        if state.is_symlink():
            raise NativeVideoError('reconciliation_required')
        if state.exists():
            try:
                st = json.loads(state.read_text())
                clean = isinstance(st, dict) and st.get('version') == 1 and st.get('phase') == 'clean'
            except (OSError, ValueError):
                clean = False
            if not clean:
                raise NativeVideoError('reconciliation_required')
    finally:
        if fd is not None:
            os.close(fd)


def stop_worker(data):
    raw = Path(data)
    if raw.is_symlink():
        raise NativeVideoError('invalid_stop_data_directory')
    data = raw.resolve()
    rec = data / PID_FILE
    if rec.is_symlink():
        raise NativeVideoError('redirected_pid_file')
    if not rec.exists():
        _assert_clean_shutdown(data)
        return 0
    try:
        pid = json.loads(rec.read_text())['pid']
    except (OSError, ValueError, KeyError, TypeError):
        raise NativeVideoError('unverified_pid') from None
    if type(pid) is not int or pid <= 1:
        raise NativeVideoError('unverified_pid')
    if not _verified(pid, data):
        _assert_clean_shutdown(data)  # orphaned routing needs reconciliation; never signal a reused PID
        return 0
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except PermissionError:
        raise NativeVideoError('worker_signal_denied') from None
    #          # never SIGKILL; cleanup needs time to restore Standby
    for _ in range(600):
        if not rec.exists():
            # PID unlink precedes lock close in the worker's finally. Wait for both.
            try:
                _assert_clean_shutdown(data)
                return 0
            except NativeVideoError as e:
                if str(e) != 'worker_lock_still_held':
                    raise
        time.sleep(0.1)
    raise NativeVideoError('worker_stop_not_confirmed')


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--profile', type=Path)
    ap.add_argument('--data', type=Path)
    ap.add_argument('--base', default='http://127.0.0.1')
    ap.add_argument('--ffmpeg', help='absolute ffmpeg path for the preview content check')
    g = ap.add_mutually_exclusive_group()
    g.add_argument('--bench-seconds', type=int)
    g.add_argument('--activate', action='store_true')
    g.add_argument('--screen-only', action='store_true', help='persistent printer-free display; never qualifies physical display readiness')
    g.add_argument('--reconcile', action='store_true')
    g.add_argument('--stop', action='store_true')
    a = ap.parse_args(argv)
    if a.stop:
        if not a.data:
            ap.error('--stop needs --data')
        return stop_worker(a.data)
    if not a.profile:
        ap.error('--profile is required')
    profile = NativeVideoProfile.from_mapping(json.loads(_private_file(a.profile).read_text()))
    profile.validate()
    client = UrllibFppClient(a.base, health_url=profile.health_url)
    validator = FfmpegGrayValidator(a.ffmpeg) if a.ffmpeg else None
    writes = a.bench_seconds is not None or a.activate or a.reconcile or a.screen_only
    if writes and not a.data:
        ap.error('this mode needs an existing private --data directory')
    if writes and argv is None and (sys.argv[0] != str(HERE) or str(a.data) != str(a.data.resolve())):
        # Re-exec with exact absolute paths so --stop can verify the worker's cmdline.
        new = [str(HERE), '--profile', str(a.profile.resolve()), '--data', str(a.data.resolve()), '--base', a.base]
        new += ['--ffmpeg', a.ffmpeg] if a.ffmpeg else []
        new += ['--bench-seconds', str(a.bench_seconds)] if a.bench_seconds is not None else []
        new += ['--activate'] if a.activate else []
        new += ['--screen-only'] if a.screen_only else []
        new += ['--reconcile'] if a.reconcile else []
        os.execv(sys.executable, [sys.executable] + new)
    ctl = NativeVideoController(profile, client, data_dir=a.data, preview_validator=validator)
    if not writes:
        print(json.dumps(ctl.plan(), indent=2))
        return 0
    ctl._state_path()                     # validates the private data directory
    lock, rec = a.data / LOCK_FILE, a.data / PID_FILE
    if lock.is_symlink() or rec.is_symlink():
        raise NativeVideoError('ownership_paths_cannot_be_symlinks')
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise NativeVideoError('own_worker_already_running') from None
    stopping = []
    signal.signal(signal.SIGTERM, lambda *_: stopping.append(1))
    signal.signal(signal.SIGINT, lambda *_: stopping.append(1))
    rfd = os.open(rec, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    os.write(rfd, (json.dumps({'pid': os.getpid()}) + '\n').encode())
    os.close(rfd)
    publisher = None
    try:
        # Only explicit write modes, only after the private data dir, lock and pid record are
        # validated, construct the real RAM heartbeat writer (it may create its own 0700 dir).
        try:
            publisher = None if a.screen_only else _load_video_health().HealthPublisher(str(a.data))
        except Exception:
            publisher = None
            if a.activate:
                raise NativeVideoError('display_heartbeat_unavailable') from None
        ctl.health = publisher
        if a.reconcile:
            out = ctl.reconcile()
        elif a.screen_only:
            out = ctl.run(mode='screen', should_stop=lambda: bool(stopping))
        elif a.activate:
            out = ctl.run(mode='activate', activate=True, should_stop=lambda: bool(stopping))
        else:
            out = ctl.run(mode='bench', bench_seconds=a.bench_seconds, should_stop=lambda: bool(stopping))
        print(json.dumps(out, indent=2))
        return 0 if out.get('phase') == 'clean' and not out.get('refused') else 2
    finally:
        if publisher is not None:
            try:
                publisher.clear()          # own packet only; RAM, no network
            except Exception:
                pass
        rec.unlink(missing_ok=True)
        os.close(fd)


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except NativeVideoError as e:
        raise SystemExit(str(e))
