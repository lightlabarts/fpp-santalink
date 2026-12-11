"""FPP named-command adapter. No pin reads/writes: FPP remains GPIO owner."""
import json,os,time,urllib.request,uuid
from pathlib import Path
from device_service import load_config,NAME

def emit(kind):
 if kind not in ('button','letter'):return 2
 media=Path(os.environ.get('MEDIADIR','/home/fpp/media'))
 try:
  cfg=load_config(media/'plugindata'/NAME)
  body=json.dumps({'id':'input-'+uuid.uuid4().hex,'kind':kind}).encode()
  req=urllib.request.Request(f'http://127.0.0.1:{cfg["port"]}/inputs',data=body,headers={'Authorization':'Bearer '+cfg['api_token'],'Content-Type':'application/json'},method='POST')
  with urllib.request.urlopen(req,timeout=1.0) as response:return 0 if response.status in (200,201) else 1
 except Exception:return 1  # no token, request body or visitor text in the error path
