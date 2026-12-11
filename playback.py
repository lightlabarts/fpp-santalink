"""Opt-in FPP playback adapter. Default operation is a read-only activation plan.

No GPIO, Santa, volume-setting, playlist, firmware or global video-config writes.
Actual playback requires both an explicitly qualified private profile and activate=True.
FPP retains HDMI ownership. Physical decoding/latency/fallback must be bench-tested.
"""
from __future__ import annotations
import json,ipaddress,re,time,urllib.parse,urllib.request,urllib.error
from dataclasses import dataclass

class PlaybackError(RuntimeError):pass
class PlaybackUncertain(PlaybackError):pass
@dataclass(frozen=True)
class PlaybackProfile:
 stream_url:str
 fallback_media:str='SantaLink-Welcome.mp4'
 slot:int=2
 video_output:str='HDMI-A-1'
 enabled:bool=False
 display_takeover_qualified:bool=False
 silent_assets_verified:bool=False
 def validate(self):
  u=urllib.parse.urlsplit(self.stream_url)
  if u.scheme!='http' or u.username or u.password or u.query or u.fragment or u.path!='/live.ts':raise PlaybackError('invalid_stream_url')
  try:ip=ipaddress.ip_address(u.hostname)
  except ValueError:raise PlaybackError('use_explicit_stream_host_ip') from None
  if not (ip.is_private or ip.is_loopback) or ip.is_unspecified or ip.is_multicast:raise PlaybackError('invalid_stream_host')
  if not re.fullmatch(r'SantaLink-[A-Za-z0-9_-]{1,64}\.mp4',self.fallback_media):raise PlaybackError('invalid_own_fallback')
  if type(self.slot)is not int or self.slot not in (2,3,4,5):raise PlaybackError('dedicated_background_slot_required')
  if self.video_output not in ('HDMI-A-1','HDMI-A-2'):raise PlaybackError('explicit_hdmi_output_required')
 @property
 def health_url(self):
  u=urllib.parse.urlsplit(self.stream_url);return urllib.parse.urlunsplit((u.scheme,u.netloc,'/health','',''))

class FppPlayback:
 def __init__(self,profile,*,base='http://127.0.0.1',activate=False,clock=time.monotonic):
  profile.validate();u=urllib.parse.urlsplit(base)
  if u.scheme!='http' or u.hostname not in ('127.0.0.1','localhost','::1') or u.path not in ('','/') or u.query or u.fragment or u.username:raise PlaybackError('fpp_must_be_loopback')
  self.profile=profile;self.base=base.rstrip('/');self.activate=activate is True;self.clock=clock
  self.mode='inactive';self.owned_media=None;self.pending=None;self.bad_since=None;self.good=0;self.last_frame=None;self.last_frame_at=None;self.last_fault=None
 def _request(self,path,data=None,*,url=None):
  req=urllib.request.Request(url or self.base+path,data=json.dumps(data).encode() if data is not None else None,headers={'Content-Type':'application/json','Accept':'application/json'},method='POST' if data is not None else 'GET')
  try:
   with urllib.request.urlopen(req,timeout=2) as r:
    raw=r.read(262145)
    if len(raw)>262144:raise ValueError('oversize')
    return {'accepted_http':True} if data is not None else json.loads(raw)
  except urllib.error.HTTPError as e:
   e.close()
   if data is not None:raise PlaybackUncertain('fpp_command_outcome_unknown') from None
   raise PlaybackError('readback_unavailable') from None
  except Exception:
   if data is not None:raise PlaybackUncertain('fpp_command_outcome_unknown') from None
   raise PlaybackError('readback_unavailable') from None
 def status(self):return self._request('/api/fppd/status')
 def _slot(self,status):
  slots=status.get('streamSlots',[])
  return next((x for x in slots if x.get('slot')==self.profile.slot),None)
 def plan(self):
  commands=self._request('/api/commands');names={c.get('name') for c in commands} if isinstance(commands,list) else set()
  outputs=self._request('/api/options/PlaylistVideoOutput');state=self.status();slot=self._slot(state)
  return {'required_commands_available':{'Play Media','Stop Media Slot'}.issubset(names),'output_available':self.profile.video_output in outputs,'slot_idle':bool(slot and slot.get('status')=='idle'),'slot':self.profile.slot,'current_slot_media':slot.get('mediaFilename') if slot else None,'proposed_stream':self.profile.stream_url,'fallback_media':self.profile.fallback_media,'writes_performed':False,'activation_enabled':self.activate and self.profile.enabled and self.profile.display_takeover_qualified and self.profile.silent_assets_verified}
 def _require_activation(self):
  p=self.profile
  if not(self.activate and p.enabled is True and p.display_takeover_qualified is True and p.silent_assets_verified is True):raise PlaybackError('playback_not_qualified_or_activated')
 def _play(self,media,state=None):
  self._require_activation();state=state or self.status();slot=self._slot(state)
  if not slot:raise PlaybackError('slot_readback_missing')
  current=slot.get('mediaFilename','')
  if slot.get('status')!='idle' and (not self.owned_media or current!=self.owned_media):raise PlaybackError('slot_owned_by_another_player')
  if self.pending:raise PlaybackUncertain('unresolved_playback_command')
  self.pending=media
  self._request('/api/command/Play%20Media',[media,'100','0',str(self.profile.slot),self.profile.video_output,'false'])
  # HTTP success is not visual success. Require exact ownership readback before later writes.
  self.mode='awaiting_readback'
 def start(self):
  self._require_activation();report=self.plan()
  if not(report['required_commands_available'] and report['output_available'] and report['slot_idle']):raise PlaybackError('activation_preflight_failed')
  self._play(self.profile.stream_url)
  return {'state':self.mode,'physical_playback_verified':False}
 def _resolve(self,state):
  slot=self._slot(state)
  if not slot:raise PlaybackError('slot_readback_missing')
  if self.pending:
   if slot.get('status')=='playing' and slot.get('mediaFilename')==self.pending:
    self.owned_media=self.pending;self.pending=None;self.mode='stream' if self.owned_media==self.profile.stream_url else 'fallback'
   else:raise PlaybackUncertain('waiting_for_exact_playback_readback')
  elif slot.get('status')!='idle' and self.owned_media and slot.get('mediaFilename')!=self.owned_media:
   self.mode='ownership_lost';raise PlaybackError('slot_owned_by_another_player')
  return slot
 def _healthy(self):
  value=self._request('',url=self.profile.health_url);now=self.clock();frames=value.get('frames')
  if value.get('encoderRunning') is not True or value.get('coordinatorFresh') is not True or type(frames)is not int or frames<1:return False
  if frames!=self.last_frame:self.last_frame=frames;self.last_frame_at=now
  return self.last_frame_at is not None and now-self.last_frame_at<2
 def tick(self):
  self._require_activation();now=self.clock()
  if self.mode in ('ownership_lost','stopped','stopping'):return {'mode':self.mode,'fault':'explicit_reactivation_required','pending_command':bool(self.pending),'physical_playback_verified':False}
  try:
   state=self.status();slot=self._resolve(state)
   try:healthy=self._healthy()
   except PlaybackError:healthy=False
   if healthy:
    self.bad_since=None;self.good+=1
    if (self.mode=='fallback' and self.good>=3) or (slot.get('status')=='idle' and self.owned_media):self._play(self.profile.stream_url,state)
   else:
    self.good=0
    if self.bad_since is None:self.bad_since=now
    if now-self.bad_since>=3 and self.owned_media and (self.mode!='fallback' or slot.get('status')=='idle'):self._play(self.profile.fallback_media,state)
   self.last_fault=None
  except PlaybackError as e:self.last_fault=str(e)
  return {'mode':self.mode,'fault':self.last_fault,'pending_command':bool(self.pending),'physical_playback_verified':False}
 def stop(self):
  self._require_activation();state=self.status();slot=self._resolve(state)
  if self.owned_media and slot.get('status')=='playing' and slot.get('mediaFilename')==self.owned_media:
   self.mode='stopping'
   self._request('/api/command/Stop%20Media%20Slot',[str(self.profile.slot)])
   after=self._slot(self.status())
   if not after or after.get('status')!='idle':raise PlaybackUncertain('stop_not_confirmed')
  self.mode='stopped';self.owned_media=None
