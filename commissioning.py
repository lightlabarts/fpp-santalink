#!/usr/bin/env python3
"""Read-only BOCA connection inventory. Never opens USB, sends bytes or starts FPP."""
import argparse,json,platform,sys
from pathlib import Path

def inventory(sys_root=Path('/sys'),dev_root=Path('/dev')):
 devices=[]
 for entry in sorted((sys_root/'class/usbmisc').glob('lp*')):
  if not entry.name[2:].isdigit():continue
  path=(entry/'device').resolve();identity={}
  for parent in [path,*list(path.parents)[:7]]:
   if (parent/'idVendor').is_file() and (parent/'idProduct').is_file():
    for key,name in [('vendor_id','idVendor'),('product_id','idProduct'),('serial','serial'),('manufacturer','manufacturer'),('product','product')]:
     try:identity[key]=(parent/name).read_text(errors='replace').strip()[:128]
     except OSError:identity[key]=None
    break
  devices.append({'device_path':str(dev_root/'usb'/entry.name),'device_node_exists':(dev_root/'usb'/entry.name).exists(),**identity,'qualification_complete':False})
 return {'host':platform.system(),'python':sys.version.split()[0],'usb_printer_nodes':devices,'usb_opened':False,'bytes_sent':0,'printer_profile_qualified':False,'required_next':['Confirm self-test firmware and DPI','Measure loaded stock width/length and feed orientation','Qualify configured status mode and presenter waiting/removal','Review printed artwork alignment before public use']}

def main():
 p=argparse.ArgumentParser();p.add_argument('--output',type=Path);a=p.parse_args();v=inventory()
 if a.output:
  # Explicit private diagnostic file only, never a live printer profile.
  import os
  fd=os.open(a.output,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
  with os.fdopen(fd,'w') as f:json.dump(v,f,indent=2);f.write('\n')
 else:print(json.dumps(v,indent=2))
if __name__=='__main__':main()
