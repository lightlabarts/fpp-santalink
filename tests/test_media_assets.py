import sys,unittest,tempfile,json
from pathlib import Path
from unittest import mock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import media_assets as assets
ROOT=Path(__file__).resolve().parents[2]/'qa'
class AssetsTests(unittest.TestCase):
 def setUp(self):
  import os
  base=Path(os.environ.get('SANTALINK_QA_DIR',ROOT));base.mkdir(parents=True,exist_ok=True)
  self.tmp=tempfile.TemporaryDirectory(dir=base);self.addCleanup(self.tmp.cleanup);self.media=Path(self.tmp.name)/'media'
 def test_install_idempotent_and_reinstall_preserves(self):
  assets.install(self.media);target=self.media/'videos'/assets.FILENAME;first=target.stat().st_mtime_ns;assets.install(self.media);self.assertEqual(first,target.stat().st_mtime_ns)
  with mock.patch.dict('os.environ',{'FPP_PLUGIN_REINSTALL':'1'}):assets.uninstall(self.media)
  self.assertTrue(target.exists());assets.uninstall(self.media);self.assertFalse(target.exists())
 def test_unowned_content_is_never_overwritten_or_deleted(self):
  target=self.media/'videos'/assets.FILENAME;target.parent.mkdir(parents=True);target.write_bytes(b'user-customized-media')
  with self.assertRaises(assets.AssetError):assets.install(self.media)
  assets.uninstall(self.media);self.assertEqual(target.read_bytes(),b'user-customized-media')
 def test_media_symlink_is_rejected(self):
  self.media.mkdir();other=Path(self.tmp.name)/'other';other.mkdir();(self.media/'videos').symlink_to(other,target_is_directory=True)
  with self.assertRaises(assets.AssetError):assets.install(self.media)
  self.assertEqual(list(other.iterdir()),[])
