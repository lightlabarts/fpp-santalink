#!/usr/bin/env python3
"""Read-only plan; explicit qualified activation owns a PID/lock for FPP lifecycle cleanup."""
import argparse,fcntl,json,os,signal,subprocess,time,sys
from pathlib import Path
from playback import PlaybackProfile,FppPlayback,PlaybackUncertain,PlaybackError
HERE=Path(__file__).resolve()
PID='playback.pid';LOCK='playback.lock'

def _argv(pid):
 p=Path(f'/proc/{pid}/cmdline')
 if Path('/proc/self').exists():
  try:return [x.decode(errors='replace') for x in p.read_bytes().split(b'\0') if x]
  except OSError:return None
 try:r=subprocess.run(['ps','-p',str(pid),'-o','command='],capture_output=True,text=True,timeout=3);return r.stdout.strip()
 except (OSError,subprocess.SubprocessError):return None

def verified(pid,data):
 args=_argv(pid)
 if isinstance(args,list):return str(HERE) in args and '--data' in args[:-1] and args[args.index('--data')+1]==str(data)
 return isinstance(args,str) and str(HERE) in args and '--data '+str(data) in args

def stop(data):
 data=Path(data).resolve();record=data/PID
 if record.is_symlink():raise PlaybackError('redirected_playback_pid')
 if not record.exists():return 0
 try:pid=json.loads(record.read_text())['pid']
 except (ValueError,KeyError,OSError):raise PlaybackError('unverified_playback_pid') from None
 if type(pid)is not int or pid<=1 or not verified(pid,data):raise PlaybackError('unverified_playback_pid')
 os.kill(pid,signal.SIGTERM)
 for _ in range(80):
  if not record.exists():return 0
  time.sleep(.1)
 # Never SIGKILL or signal a reused PID; leave evidence for operator inspection.
 raise PlaybackError('playback_stop_not_confirmed')

def main():
 p=argparse.ArgumentParser();p.add_argument('--config',type=Path);p.add_argument('--data',type=Path);p.add_argument('--base',default='http://127.0.0.1');p.add_argument('--activate',action='store_true');p.add_argument('--stop',action='store_true');a=p.parse_args()
 if a.stop:
  if not a.data or a.activate:p.error('--stop needs --data and excludes --activate')
  return stop(a.data)
 if not a.config:p.error('--config is required')
 if a.activate and a.data and (sys.argv[0]!=str(HERE) or '--data' not in sys.argv or sys.argv[sys.argv.index('--data')+1]!=str(a.data.resolve())):
  os.execv(sys.executable,[sys.executable,str(HERE),'--config',str(a.config.resolve()),'--data',str(a.data.resolve()),'--base',a.base,'--activate'])
 cfg=json.loads(a.config.read_text());player=FppPlayback(PlaybackProfile(**cfg),base=a.base,activate=a.activate)
 if not a.activate:print(json.dumps(player.plan(),indent=2));return 0
 if not a.data:p.error('Activation requires explicit --data for lifecycle ownership')
 data=a.data.resolve()
 if not data.is_dir() or a.data.is_symlink():p.error('Use existing own private data directory')
 if a.config.is_symlink() or a.config.stat().st_mode&0o077:p.error('Activation profile must be a private regular file')
 lock=data/LOCK;record=data/PID
 if lock.is_symlink() or record.is_symlink():p.error('Playback ownership paths cannot be symlinks')
 fd=os.open(lock,os.O_RDWR|os.O_CREAT,0o600)
 try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
 except BlockingIOError:os.close(fd);p.error('Own playback worker is already running')
 stopping=False
 def request_stop(*_):
  nonlocal stopping;stopping=True
 signal.signal(signal.SIGTERM,request_stop);signal.signal(signal.SIGINT,request_stop)
 record.write_text(json.dumps({'pid':os.getpid()})+'\n');record.chmod(0o600)
 try:
  try:player.start()
  except PlaybackUncertain:pass
  while not stopping:player.tick();time.sleep(.5)
 finally:
  try:player.stop()
  finally:record.unlink(missing_ok=True);os.close(fd)
 return 0
if __name__=='__main__':
 try:raise SystemExit(main())
 except PlaybackError as e:raise SystemExit(str(e))
