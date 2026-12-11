#!/usr/bin/env python3
"""Read-only plan by default; explicit --activate allows only qualified own-slot playback."""
import argparse,json,signal,time
from pathlib import Path
from playback import PlaybackProfile,FppPlayback,PlaybackUncertain

def main():
 p=argparse.ArgumentParser();p.add_argument('--config',type=Path,required=True);p.add_argument('--base',default='http://127.0.0.1');p.add_argument('--activate',action='store_true');a=p.parse_args()
 cfg=json.loads(a.config.read_text());player=FppPlayback(PlaybackProfile(**cfg),base=a.base,activate=a.activate)
 if not a.activate:print(json.dumps(player.plan(),indent=2));return
 try:player.start()
 except PlaybackUncertain:pass
 try:
  while True:player.tick();time.sleep(.5)
 except KeyboardInterrupt:player.stop()
if __name__=='__main__':main()
