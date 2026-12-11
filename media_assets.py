#!/usr/bin/env python3
"""Install/remove only the plugin's digest-identified, silent neutral fallback.
Never changes a playlist, pin, player, setting or an existing unowned media file.
"""
import argparse,hashlib,json,os,shutil
from pathlib import Path
HERE=Path(__file__).resolve().parent
FILENAME='SantaLink-Welcome.mp4'
class AssetError(RuntimeError):pass

def digest(p):return hashlib.sha256(p.read_bytes()).hexdigest()
def verify():
 manifest=json.loads((HERE/'assets/manifest.json').read_text());expected=manifest.get(FILENAME)
 if not isinstance(expected,str) or len(expected)!=64 or digest(HERE/'assets'/FILENAME)!=expected:raise AssetError('fallback_digest_mismatch')
 return expected

def paths(media):
 base=Path(media).resolve();videos=base/'videos';data=base/'plugindata/fpp-santalink'
 if any(p.is_symlink() for p in [videos,base/'plugindata',data]):raise AssetError('redirected_media_or_data_path')
 return base,videos,data

def install(media):
 expected=verify();base,videos,data=paths(media);videos.mkdir(parents=True,exist_ok=True);data.mkdir(parents=True,exist_ok=True)
 record=data/'owned-media.json'
 if record.is_symlink():raise AssetError('redirected_ownership_record')
 old=json.loads(record.read_text()) if record.exists() else {};target=videos/FILENAME
 if target.is_symlink():raise AssetError('redirected_fallback_path')
 if target.exists() and digest(target) not in (expected,old.get(FILENAME)):raise AssetError('unowned_media_conflict')
 if not target.exists() or digest(target)!=expected:
  tmp=videos/('.'+FILENAME+'.part')
  if tmp.exists():raise AssetError('unfinished_media_copy_needs_review')
  with tmp.open('xb') as f:
   f.write((HERE/'assets'/FILENAME).read_bytes());f.flush();os.fsync(f.fileno())
  tmp.chmod(0o644);tmp.replace(target)
 record.write_text(json.dumps({FILENAME:expected})+'\n');record.chmod(0o600)
 if os.geteuid()==0:
  owner=base.stat()
  for p in [target,record]:os.chown(p,owner.st_uid,owner.st_gid)
 return {'installed':True,'existing_media_changed':False,'playback_started':False}

def uninstall(media):
 if os.environ.get('FPP_PLUGIN_REINSTALL')=='1':return {'retained_for_reinstall':True}
 base,videos,data=paths(media);record=data/'owned-media.json';target=videos/FILENAME
 if record.is_symlink():raise AssetError('redirected_ownership_record')
 # pluginctl may have removed own data first; only the immutable shipped asset is
 # removable in that case. A customized replacement is never deleted.
 expected=verify();old=json.loads(record.read_text()) if record.exists() else {FILENAME:expected}
 removed=False
 if target.is_file() and not target.is_symlink() and old.get(FILENAME)==digest(target):target.unlink();removed=True
 if record.exists():record.unlink()
 return {'own_fallback_removed':removed}

def main():
 p=argparse.ArgumentParser();p.add_argument('action',choices=['verify','install','uninstall']);p.add_argument('--media',type=Path);a=p.parse_args()
 if a.action=='verify':print(json.dumps({'verified':bool(verify())}));return
 if not a.media:p.error('--media required')
 print(json.dumps(install(a.media) if a.action=='install' else uninstall(a.media)))
if __name__=='__main__':main()
