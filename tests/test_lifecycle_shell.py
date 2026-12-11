"""Execute actual hooks against FPP's Bash/legacy-variable contract, no devices.
The old POSIX shell/stub-common harness missed the real FPP10.5 install failure.
"""
import os,shutil,subprocess,tempfile,unittest,sys
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
HOOKS=('fpp_install.sh','fpp_upgrade.sh','fpp_uninstall.sh','postStart.sh','preStop.sh')
class LifecycleShellTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory(prefix='santalink-shell-');self.addCleanup(self.tmp.cleanup);self.base=Path(self.tmp.name)
  self.fake=self.base/'fake fpp';(self.fake/'scripts').mkdir(parents=True)
  self.plugin=self.base/'own plugin';(self.plugin/'scripts').mkdir(parents=True)
  self.bin=self.base/'bin';self.bin.mkdir();self.calls=self.base/'calls'
  # FPP's common is Bash, and its callers must not impose nounset on legacy optional environment.
  (self.fake/'scripts/common').write_text('''#!/bin/bash
legacy_optional="${FPP_MAY_BE_UNSET}"
values=(first second)
while IFS= read -r line; do :; done < <(printf '%s\\n' "${values[0]}")
MEDIADIR="$FPP_TEST_MEDIA"
LOGDIR="$FPP_TEST_LOGS"
python3() { printf '%s\\0' "$@" >> "$FPP_TEST_COMMAND_LOG"; }
''')
  self.env={**os.environ,'FPPDIR':str(self.fake),'FPP_TEST_BIN':str(self.bin),'FPP_TEST_MEDIA':str(self.base/'own media'),'FPP_TEST_LOGS':str(self.base/'own logs'),'FPP_TEST_COMMAND_LOG':str(self.calls)}
  self.env.pop('FPP_MAY_BE_UNSET',None)
  (self.base/'own media').mkdir()
 def check_hook(self,name):
  hook=self.plugin/'scripts'/name;shutil.copyfile(ROOT/'scripts'/name,hook);hook.chmod(0o755)
  r=subprocess.run([str(hook)],env=self.env,capture_output=True,text=True,timeout=10)
  self.assertEqual(r.returncode,0,r.stderr)
  args=self.calls.read_bytes().split(b'\0');self.assertIn(str(self.base/'own media').encode(),args) if name not in ('preStop.sh',) else self.assertTrue(args)
  self.assertTrue(any(b'pluginctl.py' in a for a in args),name)
 def check_callback(self,event):
  shutil.copyfile(ROOT/'callbacks.py',self.plugin/'callbacks.py')
  for hook in ('postStart.sh','preStop.sh'):shutil.copyfile(ROOT/'scripts'/hook,self.plugin/'scripts'/hook)
  r=subprocess.run([sys.executable,str(self.plugin/'callbacks.py'),'--type','lifecycle',event],env=self.env,capture_output=True,text=True,timeout=10)
  self.assertEqual(r.returncode,0,r.stderr)
  self.assertIn(b'pluginctl.py',self.calls.read_bytes())
 def test_missing_or_empty_media_directory_refuses_stop_and_uninstall(self):
  for value in ('', 'relative', str(self.base/'unmounted')):
   for name in ('preStop.sh','fpp_upgrade.sh','fpp_uninstall.sh'):
    self.calls.unlink(missing_ok=True)
    hook=self.plugin/'scripts'/name;shutil.copyfile(ROOT/'scripts'/name,hook);hook.chmod(0o755)
    r=subprocess.run([str(hook)],env={**self.env,'FPP_TEST_MEDIA':value},capture_output=True,text=True,timeout=10)
    self.assertNotEqual(r.returncode,0,(name,value))
    self.assertFalse(self.calls.exists(),name)
 def test_native_stop_failure_prevents_upgrade_or_uninstall(self):
  common=self.fake/'scripts/common'
  common.write_text(common.read_text()+"\npython3() { printf '%s\\0' \"$@\" >> \"$FPP_TEST_COMMAND_LOG\"; case \"$1\" in */native_video.py) return 7;; esac; }\n")
  for name in ('preStop.sh','fpp_upgrade.sh','fpp_uninstall.sh'):
   self.calls.unlink(missing_ok=True)
   hook=self.plugin/'scripts'/name;shutil.copyfile(ROOT/'scripts'/name,hook);hook.chmod(0o755)
   r=subprocess.run([str(hook)],env=self.env,capture_output=True,text=True,timeout=10)
   self.assertEqual(r.returncode,7,name)
   self.assertNotIn(b'pluginctl.py',self.calls.read_bytes(),name)
   self.assertNotIn(b'playbackctl.py',self.calls.read_bytes(),name)
 def test_startup_callback_invokes_bash_hook(self):self.check_callback('startup')
 def test_shutdown_callback_invokes_bash_hook(self):self.check_callback('shutdown')
 def test_install_with_bash_common(self):self.check_hook('fpp_install.sh')
 def test_upgrade_with_bash_common(self):self.check_hook('fpp_upgrade.sh')
 def test_uninstall_with_bash_common(self):self.check_hook('fpp_uninstall.sh')
 def test_start_with_bash_common(self):self.check_hook('postStart.sh')
 def test_stop_with_bash_common(self):self.check_hook('preStop.sh')
if __name__=='__main__':unittest.main()


class ReservedApiFilenameTests(unittest.TestCase):
    def test_gateway_does_not_use_fpp_autoload_entrypoint(self):
        root = Path(__file__).resolve().parents[1]
        self.assertFalse((root / "api.php").exists(), "FPP automatically includes api.php on every core request")
        self.assertTrue((root / "gateway.php").is_file())
