import unittest,sys,tempfile,json,os
from pathlib import Path
from unittest import mock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import playbackctl as ctl
from playback import PlaybackError
class PlaybackLifecycle(unittest.TestCase):
 def setUp(self):
  root=Path(os.environ.get('SANTALINK_QA_DIR',Path(__file__).resolve().parents[2]/'qa'));root.mkdir(parents=True,exist_ok=True)
  self.tmp=tempfile.TemporaryDirectory(dir=root);self.addCleanup(self.tmp.cleanup);self.data=Path(self.tmp.name).resolve()
 def test_absent_pid_has_no_side_effect(self):
  with mock.patch.object(ctl.os,'kill') as kill:self.assertEqual(ctl.stop(self.data),0);kill.assert_not_called()
 def test_unrelated_process_is_never_signalled(self):
  (self.data/ctl.PID).write_text(json.dumps({'pid':os.getpid()}))
  with mock.patch.object(ctl,'_argv',return_value=['python','unrelated.py']),mock.patch.object(ctl.os,'kill') as kill:
   with self.assertRaises(PlaybackError):ctl.stop(self.data)
   kill.assert_not_called()
 def test_verification_requires_exact_worker_and_data_argument(self):
  with mock.patch.object(ctl,'_argv',return_value=['python',str(ctl.HERE),'--data',str(self.data)]):self.assertTrue(ctl.verified(7,self.data))
  with mock.patch.object(ctl,'_argv',return_value=['python',str(ctl.HERE),'--data',str(self.data)+'-other']):self.assertFalse(ctl.verified(7,self.data))

class ActualPlaybackProcess(unittest.TestCase):
 def test_relative_launch_is_canonicalized_and_stopped_by_lifecycle(self):
  import subprocess,time
  from test_playback import PlaybackTests
  fixture=PlaybackTests('test_default_plan_performs_no_mutations');fixture.setUp();self.addCleanup(fixture.tearDown)
  root=Path(os.environ.get('SANTALINK_QA_DIR',Path(__file__).resolve().parents[2]/'qa'));root.mkdir(parents=True,exist_ok=True)
  with tempfile.TemporaryDirectory(dir=root) as tmp:
   data=Path(tmp).resolve();profile=data/'playback.json';profile.write_text(json.dumps({'stream_url':fixture.base+'/live.ts','enabled':True,'display_takeover_qualified':True,'silent_assets_verified':True}));profile.chmod(0o600)
   child=subprocess.Popen([sys.executable,'playbackctl.py','--config',str(profile),'--data',str(data),'--base',fixture.base,'--activate'],cwd=ctl.HERE.parent,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
   try:
    until=time.monotonic()+10
    while time.monotonic()<until and not(data/ctl.PID).exists() and child.poll() is None:time.sleep(.1)
    self.assertTrue((data/ctl.PID).exists());self.assertTrue(ctl.verified(child.pid,data))
    # Wait for the exact playback readback, avoiding a stop during initial POST.
    until=time.monotonic()+5
    while time.monotonic()<until and not fixture.posts:time.sleep(.1)
    time.sleep(.7)
    self.assertEqual(ctl.stop(data),0);child.wait(timeout=5)
    self.assertEqual(child.returncode,0);self.assertFalse((data/ctl.PID).exists())
    self.assertEqual(fixture.slotstatus,'idle')
   finally:
    if child.poll() is None:child.terminate()
    child.communicate(timeout=5)
