import sys,unittest,threading,json
from pathlib import Path
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from dataclasses import replace
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from playback import PlaybackProfile,FppPlayback,PlaybackError,PlaybackUncertain
class PlaybackTests(unittest.TestCase):
 def setUp(self):
  self.now=100.;self.posts=[];self.media='';self.slotstatus='idle';self.frames=1;self.healthy=True;self.bad_post=False
  parent=self
  class H(BaseHTTPRequestHandler):
   def log_message(self,*a):pass
   def do_GET(self):
    if self.path=='/api/commands':v=[{'name':'Play Media'},{'name':'Stop Media Slot'}]
    elif self.path=='/api/options/PlaylistVideoOutput':v={'HDMI-A-1':'HDMI-A-1'}
    elif self.path=='/api/fppd/status':v={'streamSlots':[{'slot':2,'status':parent.slotstatus,'mediaFilename':parent.media}]}
    else:v={'frames':parent.frames,'encoderRunning':parent.healthy,'coordinatorFresh':parent.healthy}
    self.send_response(200);self.end_headers();self.wfile.write(json.dumps(v).encode())
   def do_POST(self):
    data=json.loads(self.rfile.read(int(self.headers['Content-Length'])));parent.posts.append((self.path,data))
    if parent.bad_post:self.send_response(500);self.end_headers();return
    if 'Play%20Media' in self.path:parent.media=data[0];parent.slotstatus='playing'
    else:parent.media='';parent.slotstatus='idle'
    self.send_response(200);self.end_headers();self.wfile.write(b'{}')
  self.server=ThreadingHTTPServer(('127.0.0.1',0),H);self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start();self.base=f'http://127.0.0.1:{self.server.server_port}'
  self.profile=PlaybackProfile(self.base+'/live.ts',enabled=True,display_takeover_qualified=True,silent_assets_verified=True);self.player=FppPlayback(self.profile,base=self.base,activate=True,clock=lambda:self.now)
 def tearDown(self):self.server.shutdown();self.server.server_close();self.thread.join()
 def test_default_plan_performs_no_mutations(self):
  p=FppPlayback(self.profile,base=self.base);self.assertTrue(p.plan()['slot_idle'])
  with self.assertRaises(PlaybackError):p.start()
  self.assertEqual(self.posts,[])
 def test_activation_refuses_another_owner(self):
  self.media='Existing-Movie.mp4';self.slotstatus='playing'
  with self.assertRaises(PlaybackError):self.player.start()
  self.assertEqual(self.posts,[])
 def test_exact_command_contract_and_ownership(self):
  self.player.start();self.player.tick();self.assertEqual(self.posts[0],('/api/command/Play%20Media',[self.profile.stream_url,'100','0','2','HDMI-A-1','false']));self.assertEqual(self.player.mode,'stream')
  self.media='Somebody-Else.mp4'
  self.player.tick();self.assertEqual(self.player.mode,'ownership_lost')
  with self.assertRaises(PlaybackError):self.player.stop()
  self.assertEqual(len(self.posts),1)
 def test_failure_falls_back_and_recovery_is_debounced(self):
  self.player.start();self.player.tick();self.healthy=False;self.player.tick();self.now+=3.1;self.player.tick();self.assertEqual(self.posts[-1][1][0],self.profile.fallback_media)
  self.player.tick();self.assertEqual(self.player.mode,'fallback');self.healthy=True
  for i in range(3):self.frames+=1;self.now+=.5;self.player.tick()
  self.assertEqual(self.posts[-1][1][0],self.profile.stream_url)
 def test_uncertain_command_is_not_blindly_retried(self):
  self.bad_post=True
  with self.assertRaises(PlaybackUncertain):self.player.start()
  for _ in range(4):self.player.tick()
  self.assertEqual(len(self.posts),1)
 def test_stalled_frames_are_not_healthy(self):
  self.player.start();self.player.tick();self.now+=2.1;self.player.tick();self.now+=3.1;self.player.tick();self.assertEqual(self.posts[-1][1][0],self.profile.fallback_media)
 def test_profiles_reject_foreign_targets_and_old_asset_names(self):
  for p in [replace(self.profile,slot=1),replace(self.profile,stream_url='http://example.com/live.ts'),replace(self.profile,fallback_media='Existing-Movie.mp4')]:
   with self.assertRaises(PlaybackError):FppPlayback(p,base=self.base)
