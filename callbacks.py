#!/usr/bin/env python3
"""FPP's documented script lifecycle: --list / --type lifecycle startup|shutdown."""
from pathlib import Path
import subprocess,sys

def main(argv=None):
 args=list(sys.argv[1:] if argv is None else argv)
 if args==['--list']:
  print('lifecycle');return 0
 if args[:2]==['--type','lifecycle'] and len(args)==3:
  hook={'startup':'postStart.sh','shutdown':'preStop.sh'}.get(args[2])
  if hook:return subprocess.run(['/bin/bash',str(Path(__file__).resolve().parent/'scripts'/hook)],check=False).returncode
 return 0
if __name__=='__main__':raise SystemExit(main())
