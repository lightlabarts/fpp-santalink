"""Private, volatile display-readiness heartbeat for the SantaLink mailbox HDMI (candidate).

The native video controller (native_video.py) publishes a tiny packet in RAM while its
session is live, the VM stream is advancing, the coordinator is fresh, and a recent receiver
preview passed the content check. device_service.py reads it and reports display_ready.

Fail closed: anything missing, stale, malformed, redirected, wrongly owned, on a non-tmpfs
mount, from another boot, or from a process that is not the exact installed native_video.py
worker for this exact data folder reads as NOT ready.

Location (fixed, Linux RAM only):  /dev/shm/fpp-santalink-video-<euid>/health.json
  directory 0700 owned by the worker user, file 0600, atomically replaced, never fsynced.

Packet (JSON, at most 4096 bytes), exactly these keys:
  version 1, pid, data (exact absolute plugin data dir), boot_id, mono (CLOCK_MONOTONIC
  seconds), qualified (bool), phase ('live').
No names, transcripts, URLs, settings or secrets. No calendar clock is used for freshness.

Importing this module performs no I/O. A heartbeat proves nothing about the physical HDMI
picture; the human 'display_qualified' flag in the private native-video profile still gates
qualified=True.
"""
import json, math, os, re, secrets, stat, time
from pathlib import Path

VERSION = 1
SHM_ROOT = '/dev/shm'
DIR_PREFIX = 'fpp-santalink-video-'
FILE_NAME = 'health.json'
MAX_BYTES = 4096
MAX_AGE_S = 3.0
PHASES = ('live',)
KEYS = frozenset(('version', 'pid', 'data', 'boot_id', 'mono', 'qualified', 'phase'))
MOUNTINFO_PATH = '/proc/self/mountinfo'
BOOT_ID_PATH = '/proc/sys/kernel/random/boot_id'
PROC_ROOT = '/proc'
SCRIPT_NAME = 'native_video.py'
_BOOT_RE = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')
_TMP_PREFIX = '.health.'
_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)
_CLOEXEC = getattr(os, 'O_CLOEXEC', 0)
_DIRECTORY = getattr(os, 'O_DIRECTORY', 0)

# Fixed reader status codes. Nothing else is ever reported.
OK = 'ok'
CODES = ('ok', 'not_qualified', 'absent', 'stale', 'future', 'boot_changed', 'malformed', 'oversize',
         'symlink', 'wrong_owner', 'bad_mode', 'not_tmpfs', 'bad_pid', 'wrong_process', 'wrong_data',
         'bad_data_dir', 'unavailable')


class HealthError(RuntimeError):
    """str() is always a fixed code."""


class Env:
    """Platform hooks. Production always uses Env() with no arguments: the fixed /dev/shm,
    /proc paths, CLOCK_MONOTONIC, the real euid/pid and the installed sibling native_video.py.
    Tests pass explicit temporary paths and fakes; nothing here is read from configuration."""

    def __init__(self, *, shm_root=SHM_ROOT, mountinfo=MOUNTINFO_PATH, boot_id_path=BOOT_ID_PATH,
                 proc_root=PROC_ROOT, monotonic=time.monotonic, euid=os.geteuid, pid=os.getpid, script=None):
        self.shm_root, self.mountinfo, self.boot_id_path = str(shm_root), str(mountinfo), str(boot_id_path)
        self.proc_root, self.monotonic, self.euid, self.pid = str(proc_root), monotonic, euid, pid
        self._script = script

    def script(self):
        # Resolved lazily so that importing the module touches no file system.
        if self._script is None:
            self._script = str(Path(__file__).resolve().parent / SCRIPT_NAME)
        return str(self._script)

    def dir_path(self):
        return os.path.join(self.shm_root, DIR_PREFIX + str(int(self.euid())))


# ---- small bounded readers -------------------------------------------------------------
def _read_small(path, limit):
    fd = os.open(path, os.O_RDONLY | _CLOEXEC)
    try:
        out = b''
        while len(out) <= limit:
            chunk = os.read(fd, limit + 1 - len(out))
            if not chunk:
                break
            out += chunk
        return out
    finally:
        os.close(fd)


def _unescape_mount(field):
    return (field.replace('\\040', ' ').replace('\\011', '\t').replace('\\012', '\n')
            .replace('\\134', '\\'))


def shm_is_tmpfs(env):
    """True only when the mount covering env.shm_root, as listed in mountinfo, is tmpfs."""
    try:
        raw = _read_small(env.mountinfo, 1_048_576)
    except OSError:
        return False
    if len(raw) > 1_048_576:
        return False
    root = os.path.normpath(env.shm_root)
    best, best_fs = -1, None
    for line in raw.decode('utf-8', 'replace').splitlines():
        left, sep, right = line.partition(' - ')
        parts, rparts = left.split(), right.split()
        if not sep or len(parts) < 5 or not rparts:
            continue
        mp = os.path.normpath(_unescape_mount(parts[4]))
        if root == mp or root.startswith(mp.rstrip('/') + '/'):
            if len(mp) >= best:          # longest match wins; a later mount on the same point shadows
                best, best_fs = len(mp), rparts[0]
    return best_fs == 'tmpfs'


def current_boot_id(env):
    raw = _read_small(env.boot_id_path, 64).decode('ascii', 'replace').strip()
    if not _BOOT_RE.fullmatch(raw):
        raise HealthError('boot_id_unavailable')
    return raw


def _valid_data_dir(data_dir):
    return (isinstance(data_dir, str) and 1 < len(data_dir) <= 1024 and os.path.isabs(data_dir)
            and '\0' not in data_dir and os.path.normpath(data_dir) == data_dir)


def _open_dir(env, *, create=False):
    """Open our RAM directory with O_NOFOLLOW and verify owner, mode and type on the fd."""
    root_st = os.lstat(env.shm_root)
    if stat.S_ISLNK(root_st.st_mode):
        raise HealthError('symlink')
    if not stat.S_ISDIR(root_st.st_mode):
        raise HealthError('unavailable')
    if not shm_is_tmpfs(env):
        raise HealthError('not_tmpfs')
    path = env.dir_path()
    if create:
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise HealthError('absent') from None
    if stat.S_ISLNK(st.st_mode):
        raise HealthError('symlink')
    if not stat.S_ISDIR(st.st_mode):
        raise HealthError('malformed')
    fd = os.open(path, os.O_RDONLY | _DIRECTORY | _NOFOLLOW | _CLOEXEC)
    try:
        fst = os.fstat(fd)
        if (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino) or not stat.S_ISDIR(fst.st_mode):
            raise HealthError('symlink')
        if fst.st_uid != int(env.euid()):
            raise HealthError('wrong_owner')
        if stat.S_IMODE(fst.st_mode) != 0o700:
            raise HealthError('bad_mode')
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read_packet(dfd, env):
    """Return (packet, raw size) from the open directory, or raise HealthError(code)."""
    try:
        fd = os.open(FILE_NAME, os.O_RDONLY | _NOFOLLOW | _CLOEXEC, dir_fd=dfd)
    except FileNotFoundError:
        raise HealthError('absent') from None
    except OSError:
        # ELOOP from O_NOFOLLOW on a symlink, or anything else: never followed
        try:
            if stat.S_ISLNK(os.lstat(FILE_NAME, dir_fd=dfd).st_mode):
                raise HealthError('symlink') from None
        except FileNotFoundError:
            raise HealthError('absent') from None
        raise HealthError('unavailable') from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise HealthError('malformed')
        if st.st_uid != int(env.euid()):
            raise HealthError('wrong_owner')
        if stat.S_IMODE(st.st_mode) != 0o600 or st.st_nlink != 1:
            raise HealthError('bad_mode')
        if st.st_size > MAX_BYTES:
            raise HealthError('oversize')
        raw = os.read(fd, MAX_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > MAX_BYTES:
        raise HealthError('oversize')
    return parse_packet(raw)


def parse_packet(raw):
    def pairs(items):
        d = {}
        for k, v in items:
            if k in d:
                raise ValueError('dup')
            d[k] = v
        return d

    def const(_c):
        raise ValueError('nonfinite')
    if not isinstance(raw, (bytes, bytearray)) or len(raw) > MAX_BYTES:
        raise HealthError('oversize')
    try:
        p = json.loads(bytes(raw).decode('utf-8'), object_pairs_hook=pairs, parse_constant=const)
    except (UnicodeDecodeError, ValueError):
        raise HealthError('malformed') from None
    if not isinstance(p, dict) or set(p) != KEYS:
        raise HealthError('malformed')
    if (type(p['version']) is not int or p['version'] != VERSION or type(p['pid']) is not int
            or not 1 < p['pid'] < 2 ** 31 or not _valid_data_dir(p['data'])
            or not isinstance(p['boot_id'], str) or not _BOOT_RE.fullmatch(p['boot_id'])
            or type(p['mono']) not in (int, float) or not math.isfinite(p['mono'])
            or type(p['qualified']) is not bool or p['phase'] not in PHASES):
        raise HealthError('malformed')
    return p


def _cmdline(env, pid):
    base = os.path.join(env.proc_root, str(pid))
    try:
        st = os.lstat(base)
    except OSError:
        raise HealthError('bad_pid') from None
    if st.st_uid != int(env.euid()):
        raise HealthError('wrong_process')
    try:
        raw = _read_small(os.path.join(base, 'cmdline'), 65536)
    except OSError:
        raise HealthError('bad_pid') from None
    if not raw or len(raw) > 65536:
        raise HealthError('wrong_process')
    return [a.decode('utf-8', 'replace') for a in raw.split(b'\0') if a]


def verify_worker(env, pid, data_dir, *, qualified):
    """The pid must be running EXACTLY the installed sibling native_video.py with
    '--data <data_dir>' in a write mode. pid existence alone is never trusted."""
    args = _cmdline(env, pid)
    script = env.script()
    if args[1:].count(script) != 1:
        raise HealthError('wrong_process')
    tail = args[args.index(script, 1) + 1:]
    if tail.count('--data') != 1 or tail.index('--data') + 1 >= len(tail):
        raise HealthError('wrong_process')
    if tail[tail.index('--data') + 1] != data_dir:
        raise HealthError('wrong_data')
    modes = [a for a in tail if a in ('--activate', '--bench-seconds', '--reconcile', '--stop')]
    if modes not in (['--activate'], ['--bench-seconds']):
        raise HealthError('wrong_process')
    if qualified and modes != ['--activate']:
        raise HealthError('wrong_process')


# ---- reader (device_service) -----------------------------------------------------------
def read_status(data_dir, *, env=None):
    """Never raises. Returns {'display_ready': bool, 'code': fixed code, 'age_s': float|None}."""
    env = env or Env()
    out = {'display_ready': False, 'code': 'unavailable', 'age_s': None}
    if not _valid_data_dir(data_dir):
        out['code'] = 'bad_data_dir'
        return out
    try:
        dfd = _open_dir(env)
        try:
            p = _read_packet(dfd, env)
        finally:
            os.close(dfd)
        if p['boot_id'] != current_boot_id(env):
            raise HealthError('boot_changed')
        if p['data'] != data_dir:
            raise HealthError('wrong_data')
        age = env.monotonic() - p['mono']
        if not math.isfinite(age):
            raise HealthError('malformed')
        if age < 0:
            raise HealthError('future')
        out['age_s'] = round(age, 1)
        if age > MAX_AGE_S:
            raise HealthError('stale')
        verify_worker(env, p['pid'], data_dir, qualified=p['qualified'])
        if p['qualified'] is not True:
            out['code'] = 'not_qualified'
            return out
        out.update(display_ready=True, code=OK)
        return out
    except HealthError as e:
        code = str(e)
        out['code'] = code if code in CODES else 'unavailable'
        out['display_ready'] = False
        return out
    except Exception:
        out.update(display_ready=False, code='unavailable')
        return out


# ---- writer (native_video controller, explicit write modes only) -----------------------
class HealthPublisher:
    """Constructed only by the native_video CLI in an explicit write mode. The constructor may
    create the private RAM directory; publish() atomically replaces health.json without fsync;
    clear() removes the packet only when it is this process's own packet for this data dir."""

    def __init__(self, data_dir, *, env=None, create=True):
        self.env = env or Env()
        data_dir = str(data_dir)
        if not _valid_data_dir(data_dir):
            raise HealthError('bad_data_dir')
        self.data_dir = data_dir
        os.close(_open_dir(self.env, create=create))     # validates tmpfs, owner, mode now
        self._boot = current_boot_id(self.env)

    def _own(self, p):
        return p['pid'] == int(self.env.pid()) and p['data'] == self.data_dir

    def publish(self, *, qualified, phase='live'):
        if type(qualified) is not bool or phase not in PHASES:
            raise HealthError('bad_packet')
        packet = {'version': VERSION, 'pid': int(self.env.pid()), 'data': self.data_dir, 'boot_id': self._boot,
                  'mono': float(self.env.monotonic()), 'qualified': qualified, 'phase': phase}
        raw = json.dumps(packet, sort_keys=True, separators=(',', ':')).encode()
        if len(raw) > MAX_BYTES:
            raise HealthError('oversize')
        dfd = _open_dir(self.env)
        try:
            self._refuse_foreign_live(dfd)
            tmp = '%s%d.%s.tmp' % (_TMP_PREFIX, packet['pid'], secrets.token_hex(4))
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC, 0o600, dir_fd=dfd)
            try:
                try:
                    os.fchmod(fd, 0o600)
                    view = memoryview(raw)
                    while view:
                        view = view[os.write(fd, view):]
                finally:
                    os.close(fd)
                os.replace(tmp, FILE_NAME, src_dir_fd=dfd, dst_dir_fd=dfd)   # no fsync: RAM only
            except BaseException:
                try:
                    os.unlink(tmp, dir_fd=dfd)
                except OSError:
                    pass
                raise
        finally:
            os.close(dfd)

    def _refuse_foreign_live(self, dfd):
        try:
            p = _read_packet(dfd, self.env)
        except HealthError:
            return              # absent or unusable: not a live foreign heartbeat
        if self._own(p):
            return
        try:
            fresh = (p['boot_id'] == self._boot and 0 <= self.env.monotonic() - p['mono'] <= MAX_AGE_S)
            if fresh:
                verify_worker(self.env, p['pid'], p['data'], qualified=p['qualified'])
                raise HealthError('foreign_live_packet')
        except HealthError as e:
            if str(e) == 'foreign_live_packet':
                raise

    def clear(self):
        """Remove only this process's own packet (and own temp files). Returns True if removed."""
        dfd = _open_dir(self.env)
        try:
            removed = False
            try:
                p = _read_packet(dfd, self.env)
            except HealthError:
                p = None
            if p is not None and self._own(p):
                os.unlink(FILE_NAME, dir_fd=dfd)
                removed = True
            mine = '%s%d.' % (_TMP_PREFIX, int(self.env.pid()))
            for name in os.listdir(dfd):
                if name.startswith(mine) and name.endswith('.tmp'):
                    try:
                        os.unlink(name, dir_fd=dfd)
                    except OSError:
                        pass
            return removed
        finally:
            os.close(dfd)
