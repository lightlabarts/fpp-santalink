#!/usr/bin/env python3
"""Own-data lifecycle only. No host restarts, global config, packages, GPIO or USB writes.

install    prepare private data (disabled by default, token 0600, dir 0700, stable instance id)
start      launch the loopback worker only if own settings say enabled (or explicit --proof)
stop       signal the worker only after verifying the PID is this exact worker
status     JSON summary, no secrets
uninstall  stop own worker; remove own data unless FPP_PLUGIN_REINSTALL=1 or uncertain jobs exist
"""
import argparse, fcntl, json, os, shutil, signal, subprocess, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import device_service as ds                      # noqa: E402
from ticket_queue import uncertain_count         # noqa: E402

NAME = ds.NAME
SERVICE = HERE / 'device_service.py'


def data_dir(media):
    # Never let a plugin-owned path redirect lifecycle operations outside media.
    base = Path(media).resolve()
    parent = base / 'plugindata'
    own = parent / NAME
    if parent.is_symlink() or own.is_symlink():
        raise ValueError('Plugin data paths must not be symlinks')
    result = own.resolve()
    if not result.is_relative_to(base):
        raise ValueError('Plugin data must remain inside the configured media directory')
    return result


def _say(msg, logdir=None):
    print(msg)
    if logdir:
        ds.setup_logging(logdir); ds.log.info('pluginctl: %s', msg)


def _chown_own(data, media):
    """Installs run as root; hand our own data to the media owner so the worker can
    drop root and FPP's PHP (web user) can read the private token."""
    if os.geteuid() != 0: return
    st = media.stat()
    if st.st_uid == 0: return
    for root, dirs, files in os.walk(data, followlinks=False):
        for n in [root] + [os.path.join(root, x) for x in dirs + files]:
            os.chown(n, st.st_uid, st.st_gid, follow_symlinks=False)


def _chown_log(data, logdir):
    """Our single log may have been created by a root hook; let the worker append to it."""
    if os.geteuid() != 0 or not logdir: return
    st = data.stat(); lf = Path(logdir) / f'plugin-{NAME}.log'
    if st.st_uid != 0 and lf.is_file() and not lf.is_symlink(): os.chown(lf, st.st_uid, st.st_gid)


def lock_held(data):
    """True if a worker holds the data-dir lock (probe with a shared lock, released at once)."""
    lf = data / ds.LOCK_FILE
    if not lf.exists(): return False
    fd = os.open(lf, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


def read_pid(data):
    try:
        pid = json.loads((data / ds.PID_FILE).read_text()).get('pid')
        return pid if isinstance(pid, int) and pid > 1 else None
    except (OSError, ValueError, AttributeError):
        return None


def _argv(pid):
    proc = Path(f'/proc/{pid}/cmdline')
    if Path('/proc/self').exists():
        try: return [a.decode('utf-8', 'replace') for a in proc.read_bytes().split(b'\0') if a]
        except OSError: return None
    try:   # portable fallback (macOS dev hosts): argv joined by spaces
        out = subprocess.run(['ps', '-p', str(pid), '-o', 'command='], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() or None


def is_our_worker(pid, data):
    argv = _argv(pid)
    if not argv: return False
    if isinstance(argv, list):
        return (str(SERVICE) in argv and '--data' in argv[:-1]
                and argv[argv.index('--data') + 1] == str(data))
    return f'{SERVICE} --data {data}' in argv


def start(data, proof, proof_dir, logdir):
    try: cfg = ds.load_config(data)
    except ds.ConfigError as e:
        _say(f'not started: {e}', logdir); return 1
    if not cfg['enabled'] and not proof:
        _say('disabled in own settings; worker not started', logdir); return 0
    if lock_held(data):
        _say('worker already running', logdir); return 0
    cmd = [sys.executable, '-I', str(SERVICE), '--data', str(data)]
    if proof:
        cmd.append('--proof')
        if proof_dir: cmd += ['--proof-dir', str(proof_dir.resolve())]
    env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'LANG': 'C.UTF-8'}
    if logdir: env['LOGDIR'] = str(logdir); _chown_log(data, logdir)
    subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     close_fds=True, start_new_session=True, cwd=str(data), env=env)
    for _ in range(20):           # brief, bounded: hooks must not block fppd
        if lock_held(data): break
        time.sleep(0.1)
    _say(f'worker launch requested mode={"proof" if proof else "qualification_hold"} running={lock_held(data)}', logdir)
    return 0


def stop(data, logdir=None):
    pid_path = data / ds.PID_FILE
    if not lock_held(data):
        if pid_path.exists(): pid_path.unlink()   # stale: never signal on a stale PID
        _say('worker not running', logdir); return 0
    pid = read_pid(data)
    if pid is None or not is_our_worker(pid, data):
        _say('worker lock is held but its PID could not be verified; not signalling anything', logdir); return 1
    os.kill(pid, signal.SIGTERM)
    for _ in range(50):
        if not lock_held(data): break
        time.sleep(0.1)
    else:
        if is_our_worker(pid, data): os.kill(pid, signal.SIGKILL)
    _say('worker stopped', logdir)
    return 0


def status(data):
    try: cfg = ds.load_config(data); enabled = cfg['enabled']
    except ds.ConfigError: enabled = False
    try: uncertain = uncertain_count(data / ds.DB_NAME)
    except Exception: uncertain = None
    running = lock_held(data) if data.exists() else False
    mode = None
    if running:   # the worker records its selected mode; bench mode is only ever chosen on its own CLI
        try: mode = json.loads((data / ds.PID_FILE).read_text()).get('mode')
        except (OSError, ValueError, AttributeError): mode = None
    bench = mode == ds.MODE_BENCH
    print(json.dumps({'installed': (data / ds.SETTINGS).exists(), 'enabled': enabled, 'running': running,
                      'mode': mode if mode in (ds.MODE_HOLD, ds.MODE_PROOF, ds.MODE_BENCH) else None,
                      'real_printing': bench, 'transport': 'usb_bench' if bench else 'disabled', 'uncertain_jobs': uncertain,
                      'qualification': 'operator_profile_bench_mode' if bench else 'printer_not_connected_or_calibrated'}))
    return 0


def uninstall(data, logdir):
    if data.exists() and stop(data, logdir) != 0:
        print('Uninstall stopped: own worker could not be verified/stopped; private data retained.'); return 1
    if os.environ.get('FPP_PLUGIN_REINSTALL') == '1':
        print('Reinstall: private queue, token and instance id preserved.'); return 0
    if not data.exists():
        print('No own plugin data present.'); return 0
    try: n = uncertain_count(data / ds.DB_NAME)
    except Exception: n = -1
    if n != 0:
        print(f'UNINSTALL INCOMPLETE: {data} retained because {"an unreadable queue" if n < 0 else f"{n} ticket(s) with uncertain output"} '
              'must be resolved by a person before deleting evidence. Remove that directory manually once resolved.')
        return 2
    shutil.rmtree(data); print('Own plugin data removed.')
    return 0


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('action', choices=['install', 'uninstall', 'status', 'start', 'stop'])
    p.add_argument('--media', type=Path, required=True)
    p.add_argument('--logdir', type=Path, default=os.environ.get('LOGDIR') or None)
    p.add_argument('--proof', action='store_true', help='start only: explicit local SVG rehearsal, never paper')
    p.add_argument('--proof-dir', type=Path, help='start --proof only: empty or dedicated directory for SVG proofs')
    a = p.parse_args()
    if a.proof_dir and not (a.action == 'start' and a.proof): p.error('--proof-dir requires start --proof')
    media = a.media.resolve(); data = data_dir(media)
    if a.action == 'install':
        ds.initialize_config(data)
        (data / 'proofs').mkdir(mode=0o700, exist_ok=True)
        _chown_own(data, media)
        print('SantaLink own data prepared (disabled); no service, port, printer or FPP configuration changed.')
        return 0
    if a.action == 'start': return start(data, a.proof, a.proof_dir, a.logdir)
    if a.action == 'stop': return stop(data, a.logdir)
    if a.action == 'uninstall': return uninstall(data, a.logdir)
    return status(data)


if __name__ == '__main__':
    raise SystemExit(main())
