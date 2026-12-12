"""Fake-only tests for fpp-santalink/native_video.py.

No network, device, FPP or HDMI. FakeFpp mirrors the pipewire.php shapes that were read from
source: computed node names, groups/apply rewriting all five sink settings, and HDMI members
skipped for unknown connectors. Passing these tests proves controller logic only. It says
NOTHING about the physical HDMI picture, decoder memory or the real FPP 10.5 build.
"""
import copy, importlib.util, json, re, shutil, sys, tempfile, unittest
from pathlib import Path

_spec = importlib.util.spec_from_file_location('native_video', Path(__file__).resolve().parents[1] / 'native_video.py')
m = importlib.util.module_from_spec(_spec)
sys.modules['native_video'] = m
_spec.loader.exec_module(m)

URL = 'http://10.9.6.85:3472/live.ts'
HEALTH = 'http://10.9.6.85:3472/health'
MEDIA = m.EXPECTED_SLOT1_MEDIA
GOOD = b'\xff\xd8 GOOD frame'
BLACK = b'\xff\xd8 BLACK placeholder'
SRC, GRP = m.SRC, m.GRP
COMPUTED = ('pipeWireNodeName', 'audioPipeWireNodeName')
OWN_NODE = 'fpp_video_src_9001_santalink_live'


def slug(n):
    return re.sub(r'[^a-zA-Z0-9_]', '_', n.lower())


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class FakeFpp:
    def __init__(self, clock):
        self.clock = clock
        self.calls = []
        self.sources = {'videoInputSources': [{'id': 3, 'name': 'Porch Cam', 'enabled': True, 'type': 'rtspsrc',
                                               'uri': 'rtsp://192.168.1.5/x', 'vendorKey': {'k': [1, 2]}}],
                        'topLevelUnknown': {'keep': True}}
        self.groups = {'videoOutputGroups': [{'id': 1, 'name': 'Matrix RTP', 'enabled': True,
                                              'members': [{'type': 'rtp', 'address': '239.0.0.1', 'port': 5004}],
                                              'streamSlots': [3], 'customKey': 'keep'}],
                       'otherTop': [1]}
        self.original_sources = copy.deepcopy(self.sources)
        self.original_groups = copy.deepcopy(self.groups)
        self.settings = {'PipeWireVideoSinkName': 'hand_set_sink', 'PipeWireVideoSinkName_3': 'fpp_video_bus'}
        self.connectors = {'HDMI-A-1'}
        self.playlist, self.repeat, self.status_name = 'Standby', 1, 'playing'
        self.slot = {i: {'slot': i, 'status': 'idle', 'mediaFilename': ''} for i in range(1, 6)}
        self.slot[1] = {'slot': 1, 'status': 'playing', 'mediaFilename': MEDIA}
        self.preview = GOOD
        self.encoder = True
        self.coordinator_fresh = True
        self.unset_as_empty_list = False
        self.frozen = None
        self.live_sources = set()
        self.consumers = []
        self.fail = {}
        self.hook = None

    # -- helpers --
    def _enter(self, method, path, body):
        self.calls.append((method, path, copy.deepcopy(body), self.clock()))
        if self.hook:
            self.hook(method, path, body)
        q = self.fail.get((method, path))
        if q:
            raise q.pop(0)

    def writes(self):
        return [c for c in self.calls if c[0] in ('POST', 'PUT')]

    def own_group_present(self):
        return any(g.get('name') == 'SantaLink-HDMI' for g in self.groups['videoOutputGroups'])

    def freeze(self):
        self.frozen = int(self.clock() * 20)

    def status(self):
        return {'fppd': 'running', 'status_name': self.status_name,
                'current_playlist': {'playlist': self.playlist, 'type': '', 'index': '0', 'count': '0'},
                'repeat_mode': self.repeat, 'streamSlots': [dict(self.slot[i]) for i in range(1, 6)]}

    # -- client interface --
    def get_json(self, path):
        self._enter('GET', path, None)
        if path == '/api/system/status':
            return self.status()
        if path == SRC:
            d = copy.deepcopy(self.sources)
            for e in d['videoInputSources']:
                if 'id' in e:
                    e['pipeWireNodeName'] = 'fpp_video_src_%d_%s' % (e['id'], slug(e.get('name', 'source')))
                    e['audioPipeWireNodeName'] = 'fpp_audio_src_%d_%s' % (e['id'], slug(e.get('name', 'source')))
            return d
        if path == GRP:
            return copy.deepcopy(self.groups)
        if path.startswith('/api/settings/'):
            k = path.rsplit('/', 1)[1]
            if self.unset_as_empty_list and k not in self.settings:
                return []
            out = {'name': k, 'type': 'text'}
            if k in self.settings:
                out['value'] = self.settings[k]
            return out
        raise m.HttpFailure('http_404')

    def post_json(self, path, body):
        self._enter('POST', path, body)
        if path == SRC:
            self.sources = copy.deepcopy(body)
            return {'status': 'OK'}
        if path == SRC + '/apply':
            out = []
            self.live_sources = set()
            for e in self.sources['videoInputSources']:
                e['pipeWireNodeName'] = 'fpp_video_src_%d_%s' % (e['id'], slug(e.get('name', 'source')))
                e['audioPipeWireNodeName'] = 'fpp_audio_src_%d_%s' % (e['id'], slug(e.get('name', 'source')))
                enabled = bool(e.get('enabled', True))
                if enabled:
                    self.live_sources.add(e['id'])
                out.append({'id': e['id'], 'type': e.get('type'), 'enabled': enabled,
                            'pipeWireNodeName': e['pipeWireNodeName']})
            return {'status': 'OK', 'sources': out}
        if path == GRP:
            self.groups = copy.deepcopy(body)
            return {'status': 'OK'}
        if path == GRP + '/apply':
            enabled = [g for g in self.groups['videoOutputGroups'] if g.get('enabled') and g.get('members')]
            consumers, slots, unrestricted = [], set(), False
            for g in enabled:
                g['pipeWireNodeName'] = 'fpp_video_group_%d_%s' % (g['id'], slug(g.get('name', 'group')))
                for mem in g['members']:
                    if mem.get('type') == 'hdmi' and mem.get('connector') not in self.connectors:
                        continue          # pipewire.php: unknown connector -> silently skipped
                    c = {'groupId': g['id'], 'type': mem['type']}
                    if g.get('videoSource'):
                        c['sourceNode'] = g['videoSource']
                    if mem['type'] == 'hdmi':
                        c['connector'] = mem['connector']
                    consumers.append(c)
                if g.get('streamSlots'):
                    slots.update(g['streamSlots'])
                else:
                    unrestricted = True
            for s, k in enumerate(m.SINK_KEYS, 1):
                self.settings[k] = 'fpp_video_bus' if enabled and (unrestricted or s in slots) else ''
            self.consumers = consumers
            return {'status': 'OK', 'consumers': consumers}
        if path == '/api/command/Stop%20Now':
            self.playlist, self.status_name = '', 'idle'
            self.slot[1] = {'slot': 1, 'status': 'idle', 'mediaFilename': ''}
            return {}
        if path == '/api/command/Start%20Playlist':
            self.playlist, self.status_name = body[0], 'playing'
            self.repeat = 1 if body[1] == 'true' else 0
            if body[0] == 'Standby':
                self.slot[1] = {'slot': 1, 'status': 'playing', 'mediaFilename': MEDIA}
            return {}
        raise m.HttpFailure('http_404')

    def put_text(self, path, text):
        self._enter('PUT', path, text)
        self.settings[path.rsplit('/', 1)[1]] = text
        return {'status': 'OK'}

    def get_bytes(self, path, limit):
        self._enter('GET', path, None)
        sid = int(path[len(SRC) + 1:].split('/')[0])
        if sid not in self.live_sources:
            raise m.HttpFailure('http_503')
        return self.preview

    def get_health(self, url):
        self.calls.append(('HEALTH', url, None, self.clock()))
        assert url == HEALTH
        return {'encoderRunning': self.encoder, 'coordinatorFresh': self.coordinator_fresh,
                'frames': self.frozen if self.frozen is not None else int(self.clock() * 20)}


def strip(doc, key):
    d = copy.deepcopy(doc)
    for e in d[key]:
        for c in COMPUTED:
            e.pop(c, None)
    return d


class Base(unittest.TestCase):
    def make(self, fake=None, validator=lambda raw: b'GOOD' in raw, **prof):
        self.clock = Clock()
        self.fake = fake or FakeFpp(self.clock)
        self.data = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.data)
        profile = m.NativeVideoProfile(stream_url=URL, **prof)
        self.ctl = m.NativeVideoController(profile, self.fake, data_dir=self.data, preview_validator=validator,
                                           clock=self.clock, sleep=self.clock.sleep)
        return self.ctl

    def state_text(self):
        return (Path(self.data) / m.STATE_FILE).read_text()

    def assert_original_restored(self, repeat=1):
        f = self.fake
        self.assertEqual((f.playlist, f.status_name, f.repeat), ('Standby', 'playing', repeat))
        self.assertEqual(f.slot[1]['mediaFilename'], MEDIA)

    def assert_shared_config_preserved(self):
        f = self.fake
        self.assertEqual(strip(f.sources, 'videoInputSources'), f.original_sources)
        g = copy.deepcopy(f.groups)
        for e in g['videoOutputGroups']:
            e.pop('pipeWireNodeName', None)   # added by FPP's own apply; documented difference
        self.assertEqual(g, f.original_groups)


class ProfileTests(unittest.TestCase):
    def test_valid_profile_and_health_url(self):
        p = m.NativeVideoProfile(stream_url=URL)
        p.validate()
        self.assertEqual(p.health_url, HEALTH)
        self.assertFalse(p.activation_qualified)

    def test_rejects_unsafe_profiles(self):
        bad = [dict(stream_url='http://8.8.8.8:3472/live.ts'), dict(stream_url='http://10.9.6.85:8080/live.ts'),
               dict(stream_url='http://vm.local:3472/live.ts'), dict(stream_url='https://10.9.6.85:3472/live.ts'),
               dict(stream_url='http://127.0.0.1:3472/live.ts'), dict(stream_url='http://u:p@10.9.6.85:3472/live.ts'),
               dict(stream_url='http://10.9.6.85:3472/live.ts?t=1'), dict(stream_url='http://10.9.6.85:x/live.ts'),
               dict(stream_url=URL, source_name='Other'), dict(stream_url=URL, group_name='Hdmi'),
               dict(stream_url=URL, connector='HDMI-A-2'), dict(stream_url=URL, startup_deadline_s=31),
               dict(stream_url=URL, stale_after_s=5), dict(stream_url=URL, enabled='yes'),
               dict(stream_url=URL, source_name='SantaLink-X', group_name='SantaLink_X')]
        for kw in bad:
            with self.subTest(kw=kw), self.assertRaises(m.NativeVideoError):
                m.NativeVideoProfile(**kw).validate()

    def test_profile_mapping_rejects_unknown_keys(self):
        with self.assertRaises(m.NativeVideoError):
            m.NativeVideoProfile.from_mapping({'stream_url': URL, 'token': 'x'})

    def test_real_client_refuses_non_loopback_and_unconfigured_health(self):
        with self.assertRaises(m.NativeVideoError):
            m.UrllibFppClient('http://10.9.2.251', health_url=HEALTH)
        c = m.UrllibFppClient('http://127.0.0.1', health_url=HEALTH)
        with self.assertRaises(m.NativeVideoError):
            c.get_health('http://10.9.6.85:3472/other')
        with self.assertRaises(m.NativeVideoError):
            c.get_json('/etc/passwd')

    def test_gray_stddev_matches_bench_threshold(self):
        self.assertEqual(m.gray_stddev(bytes(576)), 0.0)
        self.assertAlmostEqual(m.gray_stddev(bytes([0, 255] * 288)), 127.5)
        self.assertLess(m.gray_stddev(bytes([16] * 570 + [20] * 6)), 8)

    def test_poll_faster_than_2hz_rejected(self):
        with self.assertRaises(m.NativeVideoError):
            m.NativeVideoController(m.NativeVideoProfile(stream_url=URL), object(), poll_interval=0.1)


class PlanAndRefusalTests(Base):
    def test_plan_is_get_only_and_does_not_leak_other_names(self):
        r = self.make().plan()
        self.assertTrue(r['ready_for_session'], r)
        self.assertFalse(r['writes_performed'])
        self.assertEqual(self.fake.writes(), [])
        self.assertFalse(r['physical_display_verified'])
        text = json.dumps(r)
        for private in ('Porch Cam', 'Matrix RTP', 'hand_set_sink', '10.9.6.85'):
            self.assertNotIn(private, text)

    def test_unset_settings_php_empty_array_is_accepted(self):
        ctl = self.make()
        self.fake.settings.clear()
        self.fake.unset_as_empty_list = True
        self.assertTrue(ctl.plan()['ready_for_session'])
        r = ctl.run(mode='bench', bench_seconds=2)
        self.assertEqual(r['phase'], 'clean', r)
        self.assert_original_restored()

    def test_primary_sink_is_enabled_for_persistent_consumer(self):
        ctl = self.make()
        seen = []
        def stop():
            if self.fake.own_group_present():
                seen.append(self.fake.settings.get('PipeWireVideoSinkName'))
                return True
            return False
        r = ctl.run(mode='bench', bench_seconds=5, should_stop=stop)
        self.assertEqual(seen, ['fpp_video_bus'])
        self.assertEqual(m.OWN_STREAM_SLOTS, [1])
        self.assertEqual(r['phase'], 'clean', r)
        self.assert_original_restored()

    def test_stale_coordinator_is_not_healthy_video(self):
        ctl = self.make()
        self.fake.coordinator_fresh = False
        self.assertFalse(ctl.plan()['ready_for_session'])
        self.assertEqual(self.fake.writes(), [])

    def test_rejects_foreign_slot_without_any_write(self):
        ctl = self.make()
        self.fake.slot[3] = {'slot': 3, 'status': 'playing', 'mediaFilename': 'other.mp4'}
        self.assertIn('foreign_slot_busy', ctl.plan()['problems'])
        r = ctl.run(mode='bench', bench_seconds=5)
        self.assertIn('foreign_slot_busy', r['refused'])
        self.assertEqual(self.fake.writes(), [])
        self.assertFalse((Path(self.data) / m.STATE_FILE).exists())

    def test_rejects_foreign_playlist_and_slot1_file(self):
        for mutate, code in ((lambda f: setattr(f, 'playlist', 'Show'), 'original_playlist_mismatch'),
                             (lambda f: f.slot[1].update(mediaFilename='other.mp4'), 'slot1_media_mismatch')):
            with self.subTest(code=code):
                ctl = self.make()
                mutate(self.fake)
                r = ctl.run(mode='bench', bench_seconds=5)
                self.assertIn(code, r['refused'])
                self.assertEqual(self.fake.writes(), [])

    def test_rejects_existing_santalink_entry_or_connector_conflict(self):
        ctl = self.make()
        self.fake.sources['videoInputSources'].append({'id': 4, 'name': 'SantaLink-Old', 'type': 'urisrc'})
        self.fake.groups['videoOutputGroups'].append({'id': 2, 'name': 'Wall', 'enabled': True,
                                                      'members': [{'type': 'hdmi', 'connector': 'HDMI-A-1'}]})
        p = ctl.plan()['problems']
        self.assertIn('santalink_source_already_present', p)
        self.assertIn('connector_used_by_other_group', p)
        self.assertIn('santalink_source_already_present', ctl.run(mode='bench', bench_seconds=5)['refused'])
        self.assertEqual(self.fake.writes(), [])

    def test_unhealthy_stream_refused_before_stopping_standby(self):
        ctl = self.make()
        self.fake.encoder = False
        self.assertIn('stream_not_healthy', ctl.run(mode='bench', bench_seconds=5)['refused'])
        self.assertEqual(self.fake.writes(), [])

    def test_activation_and_bench_guards(self):
        ctl = self.make()
        with self.assertRaises(m.NativeVideoError):
            ctl.run(mode='activate', activate=True)          # flags not set in profile
        for secs in (0, 61, None, 5.0):
            with self.assertRaises(m.NativeVideoError):
                ctl.run(mode='bench', bench_seconds=secs)
        q = self.make(enabled=True, display_qualified=True, neutral_fallback_qualified=True)
        with self.assertRaises(m.NativeVideoError):
            q.run(mode='activate', activate=False)
        nov = self.make(validator=None)
        with self.assertRaises(m.NativeVideoError):
            nov.run(mode='bench', bench_seconds=5)
        self.assertEqual(self.fake.calls, [])

    def test_unreconciled_state_refuses_new_session(self):
        ctl = self.make()
        (Path(self.data) / m.STATE_FILE).write_text(json.dumps({'version': 1, 'phase': 'live'}))
        with self.assertRaises(m.NativeVideoError):
            ctl.run(mode='bench', bench_seconds=5)
        self.assertIn('unreconciled_previous_session', ctl.plan()['problems'])
        self.assertEqual(self.fake.writes(), [])


class SessionTests(Base):
    def test_bench_call_shapes_cleanup_order_and_repeat_restore(self):
        ctl = self.make()
        r = ctl.run(mode='bench', bench_seconds=5)
        self.assertEqual(r['end_reason'], 'bench_deadline', r)
        self.assertEqual(r['phase'], 'clean', r)
        self.assertFalse(r['physical_display_verified'])
        self.assert_original_restored(1)
        self.assert_shared_config_preserved()
        w = self.fake.writes()
        paths = [c[1] for c in w]
        self.assertEqual(w[0][1:3], ('/api/command/Stop%20Now', []))
        src_post = [c[2] for c in w if c[1] == SRC][0]
        self.assertEqual(src_post['topLevelUnknown'], {'keep': True})
        self.assertEqual(src_post['videoInputSources'][-1],
                         {'id': 9001, 'name': 'SantaLink-Live', 'enabled': True, 'type': 'urisrc', 'uri': URL,
                          'bufferSec': 0.5, 'width': 1280, 'height': 720, 'framerate': 20, 'audioEnabled': False})
        grp_post = [c[2] for c in w if c[1] == GRP][0]
        self.assertEqual(grp_post['otherTop'], [1])
        self.assertEqual(grp_post['videoOutputGroups'][-1],
                         {'id': 9001, 'name': 'SantaLink-HDMI', 'enabled': True, 'videoSource': OWN_NODE,
                          'members': [{'type': 'hdmi', 'connector': 'HDMI-A-1', 'scaling': 'fit'}],
                          'streamSlots': [1]})
        self.assertTrue(all(c[2] == {} for c in w if c[1].endswith('/apply')))
        start = [c for c in w if c[1] == '/api/command/Start%20Playlist']
        self.assertEqual([c[2] for c in start], [['Standby', 'true', 'false', 'false']])
        # group removed and applied before source removal, and both before Standby restarts
        grp_writes = [i for i, p in enumerate(paths) if p == GRP]
        src_writes = [i for i, p in enumerate(paths) if p == SRC]
        restart = paths.index('/api/command/Start%20Playlist')
        self.assertLess(grp_writes[1], src_writes[1])
        self.assertLess(src_writes[1], restart)
        # the hand-set slot-1 sink value was wiped by FPP's apply and restored by PUT
        self.assertEqual(self.fake.settings['PipeWireVideoSinkName'], 'hand_set_sink')
        self.assertIn(('PUT', '/api/settings/PipeWireVideoSinkName', 'hand_set_sink'),
                      [c[:3] for c in w])
        self.assertIn('sink_setting_5_was_unset_now_empty', r['notes'])
        self.assertEqual(self.fake.settings['PipeWireVideoSinkName_3'], 'fpp_video_bus')
        self.assertEqual(ctl.load_state()['phase'], 'clean')
        health = [c for c in self.fake.calls if c[0] == 'HEALTH']
        self.assertLessEqual(len(health), 2 * (self.clock.t - 1000.0) + 5)   # <= ~2 Hz

    def test_repeat_false_is_restored_exactly(self):
        ctl = self.make()
        self.fake.repeat = 0
        r = ctl.run(mode='bench', bench_seconds=3)
        self.assertEqual(r['phase'], 'clean', r)
        self.assert_original_restored(0)
        self.assertIn(['Standby', 'false', 'false', 'false'],
                      [c[2] for c in self.fake.writes() if c[1] == '/api/command/Start%20Playlist'])

    def test_black_preview_never_adds_hdmi_consumer(self):
        ctl = self.make()
        self.fake.preview = BLACK
        r = ctl.run(mode='bench', bench_seconds=10)
        self.assertEqual(r['end_reason'], 'startup_deadline_exceeded')
        self.assertNotIn(GRP, [c[1] for c in self.fake.writes()])
        self.assertNotIn(GRP + '/apply', [c[1] for c in self.fake.writes()])
        self.assertEqual(r['phase'], 'clean')
        self.assertLessEqual(self.clock.t - 1000.0, 30 + 12)   # bounded startup, then the bounded restore wait
        self.assert_original_restored()
        self.assert_shared_config_preserved()

    def test_partial_group_apply_failure_cleans_up_and_restores(self):
        ctl = self.make()
        self.fake.fail[('POST', GRP + '/apply')] = [m.HttpFailure('http_500')]
        r = ctl.run(mode='bench', bench_seconds=5)
        self.assertEqual(r['end_reason'], 'http_500')
        self.assertEqual(r['phase'], 'clean', r)
        self.assert_original_restored()
        self.assert_shared_config_preserved()
        self.assertEqual(self.fake.settings['PipeWireVideoSinkName'], 'hand_set_sink')

    def test_unknown_connector_skipped_by_apply_is_detected(self):
        ctl = self.make()
        self.fake.connectors = set()
        r = ctl.run(mode='bench', bench_seconds=5)
        self.assertEqual(r['end_reason'], 'hdmi_consumer_not_configured')
        self.assertEqual(r['phase'], 'clean', r)
        self.assert_original_restored()

    def test_frame_freeze_outage_returns_original_and_holds(self):
        ctl = self.make()

        def stop():
            if self.fake.own_group_present() and self.fake.frozen is None:
                self.fake.freeze()
                self.frozen_at = self.clock.t
            return False
        r = ctl.run(mode='bench', bench_seconds=60, should_stop=stop)
        self.assertEqual(r['end_reason'], 'stream_stale')
        self.assertEqual(r['phase'], 'clean', r)
        self.assert_original_restored()
        restart = [c[3] for c in self.fake.writes() if c[1] == '/api/command/Start%20Playlist'][0]
        self.assertLessEqual(restart - self.frozen_at, 5.0)
        self.assertEqual(len([c for c in self.fake.writes() if c[1] == SRC]), 2)   # no auto re-add

    def test_encoder_false_ends_session(self):
        ctl = self.make()

        def stop():
            if self.fake.own_group_present():
                self.fake.encoder = False
            return False
        r = ctl.run(mode='bench', bench_seconds=60, should_stop=stop)
        self.assertEqual(r['end_reason'], 'encoder_stopped')
        self.assert_original_restored()

    def test_concurrent_settings_change_is_preserved(self):
        ctl = self.make()
        done = []

        def stop():
            if self.fake.own_group_present() and not done:
                self.fake.settings['PipeWireVideoSinkName_4'] = 'their_sink'
                done.append(1)
            return False
        r = ctl.run(mode='bench', bench_seconds=5, should_stop=stop)
        self.assertEqual(r['phase'], 'clean', r)
        self.assertEqual(self.fake.settings['PipeWireVideoSinkName_4'], 'their_sink')
        self.assertEqual(self.fake.settings['PipeWireVideoSinkName'], 'hand_set_sink')

    def test_concurrent_config_change_aborts_before_our_write(self):
        ctl = self.make()

        def hook(method, path, body):
            if path == '/api/command/Stop%20Now':
                self.fake.sources['videoInputSources'].append({'id': 7, 'name': 'Someone Else', 'type': 'urisrc'})
        self.fake.hook = hook
        r = ctl.run(mode='bench', bench_seconds=5)
        self.assertEqual(r['end_reason'], 'videoInputSources_changed_concurrently')
        self.assertNotIn(SRC, [c[1] for c in self.fake.writes()])
        self.assertIn('Someone Else', [e['name'] for e in self.fake.sources['videoInputSources']])
        self.assert_original_restored()

    def test_stop_now_failure_is_not_resent_and_original_left_alone(self):
        ctl = self.make()
        self.fake.fail[('POST', '/api/command/Stop%20Now')] = [m.HttpFailure('http_500')]
        r = ctl.run(mode='bench', bench_seconds=5)
        self.assertEqual(r['end_reason'], 'original_stop_unconfirmed')
        self.assertEqual(r['phase'], 'clean')
        paths = [c[1] for c in self.fake.writes()]
        self.assertEqual(paths, ['/api/command/Stop%20Now'])     # no source, no second stop, no restart
        self.assert_original_restored()

    def test_operator_replaced_playlist_is_not_overridden(self):
        ctl = self.make()

        def stop():
            if self.fake.own_group_present() and self.fake.playlist == '':
                self.fake.playlist, self.fake.status_name = 'Other Show', 'playing'
            return False
        r = ctl.run(mode='bench', bench_seconds=30, should_stop=stop)
        self.assertEqual(r['end_reason'], 'foreign_activity')
        self.assertIn('original_playlist_replaced_by_operator', r['uncertain'])
        self.assertEqual(self.fake.playlist, 'Other Show')
        self.assertNotIn('/api/command/Start%20Playlist', [c[1] for c in self.fake.writes()])
        self.assertFalse(self.fake.own_group_present())          # own entries still removed

    def test_ownership_change_refuses_delete_persists_and_blocks_reactivation(self):
        ctl = self.make()

        def stop():
            if self.fake.own_group_present():
                for e in self.fake.sources['videoInputSources']:
                    if e['id'] == 9001:
                        e['uri'] = 'http://10.9.6.99:3472/live.ts'   # someone else edited it
                return True
            return False
        r = ctl.run(mode='bench', bench_seconds=30, should_stop=stop)
        self.assertEqual(r['end_reason'], 'operator_stop')
        self.assertEqual(r['phase'], 'uncertain')
        self.assertIn('videoInputSources_ownership_changed', r['uncertain'])
        self.assertIn(9001, [e['id'] for e in self.fake.sources['videoInputSources']])   # not deleted
        self.assertFalse(self.fake.own_group_present())
        self.assert_original_restored()                          # mailbox never stranded
        with self.assertRaises(m.NativeVideoError):
            ctl.run(mode='bench', bench_seconds=5)
        self.assertEqual(ctl.reconcile()['phase'], 'uncertain')  # still refuses to delete
        self.fake.sources['videoInputSources'] = [e for e in self.fake.sources['videoInputSources'] if e['id'] != 9001]
        rec = ctl.reconcile()                                    # operator removed it by hand
        self.assertEqual(rec['phase'], 'clean', rec)
        self.assertEqual(len([c for c in self.fake.writes() if c[1] == '/api/command/Start%20Playlist']), 1)

    def test_errors_never_carry_private_content(self):
        ctl = self.make()
        seen = []

        def hook(method, path, body):
            if method == 'GET' and path == GRP:
                seen.append(1)
                if len(seen) == 2:
                    raise RuntimeError('SECRET-TOKEN-abc Porch Cam hand_set_sink')
        self.fake.hook = hook
        r = ctl.run(mode='bench', bench_seconds=5)
        self.assertEqual(r['end_reason'], 'internal_error')
        self.assertEqual(r['phase'], 'clean', r)
        self.assert_original_restored()
        out = json.dumps(r)
        for private in ('SECRET', 'Porch Cam', 'hand_set_sink', '10.9.6.85'):
            self.assertNotIn(private, out)
        state = self.state_text()
        for private in ('SECRET', 'Porch Cam', 'Matrix RTP', '10.9.6.85', 'live.ts'):
            self.assertNotIn(private, state)
        self.assertEqual(Path(self.data, m.STATE_FILE).stat().st_mode & 0o077, 0)

    def test_interrupted_bench_still_cleans_up(self):
        ctl = self.make()

        def stop():
            if self.fake.own_group_present():
                raise KeyboardInterrupt
            return False
        with self.assertRaises(KeyboardInterrupt):
            ctl.run(mode='bench', bench_seconds=30, should_stop=stop)
        self.assertFalse(self.fake.own_group_present())
        self.assertNotIn(9001, [e['id'] for e in self.fake.sources['videoInputSources']])
        self.assert_original_restored()
        self.assert_shared_config_preserved()
        self.assertEqual(ctl.load_state()['phase'], 'clean')

    def test_qualified_activation_runs_until_stop(self):
        ctl = self.make(enabled=True, display_qualified=True, neutral_fallback_qualified=True)
        ticks = []

        def stop():
            if self.fake.own_group_present():
                ticks.append(1)
            return len(ticks) > 10
        r = ctl.run(mode='activate', activate=True, should_stop=stop)
        self.assertEqual(r['end_reason'], 'operator_stop')
        self.assertEqual(r['phase'], 'clean', r)
        self.assertFalse(r['physical_display_verified'])
        self.assert_original_restored()


# ---- display readiness heartbeat + live receiver monitoring (fakes only) -------------------
import os  # noqa: E402

ALLOWED_WRITES = {'/api/command/Stop%20Now', SRC, SRC + '/apply', GRP, GRP + '/apply',
                  '/api/command/Start%20Playlist'}


class FakePublisher:
    """Records heartbeat calls into the FakeFpp call log so ordering against network calls
    can be asserted. Writes nothing anywhere."""

    def __init__(self, fake, clock, fail_after=None):
        self.fake, self.clock, self.fail_after = fake, clock, fail_after
        self.events = []
        self.live = False

    def publishes(self):
        return [e for e in self.events if e[0] == 'publish']

    def clears(self):
        return [e for e in self.events if e[0] == 'clear']

    def publish(self, *, qualified, phase):
        if self.fail_after is not None and len(self.publishes()) >= self.fail_after:
            raise OSError('ram writer gone')
        self.events.append(('publish', qualified, self.clock(), phase))
        self.fake.calls.append(('HB', 'publish', qualified, self.clock()))
        self.live = True

    def clear(self):
        self.events.append(('clear', None, self.clock(), None))
        self.fake.calls.append(('HB', 'clear', None, self.clock()))
        self.live = False
        return True


class DisplayHeartbeatTests(Base):
    def attach(self, **kw):
        self.pub = FakePublisher(self.fake, self.clock, **kw)
        self.ctl.health = self.pub
        self.live_at = []
        self.fake.hook = lambda method, path, body: self.live_at.append((method, path, self.pub.live))
        return self.pub

    def assert_never_written_while_heartbeat_live(self):
        bad = [(mth, p) for mth, p, live in self.live_at if live and mth in ('POST', 'PUT')]
        self.assertEqual(bad, [])
        # the first cleanup network request (settings read) comes after our own clear
        calls = self.fake.calls
        last_pub = max(i for i, c in enumerate(calls) if c[:2] == ('HB', 'publish'))
        clear_i = min(i for i, c in enumerate(calls) if i > last_pub and c[:2] == ('HB', 'clear'))
        net_after = [i for i, c in enumerate(calls) if i > last_pub and c[0] in ('GET', 'POST', 'PUT')
                     and c[1].startswith('/api/settings/')]
        if net_after:
            self.assertLess(clear_i, net_after[0])
        self.assertFalse(self.pub.live)

    def assert_only_expected_commands(self):
        paths = [c[1] for c in self.fake.writes()]
        self.assertTrue(set(p for p in paths if not p.startswith('/api/settings/')) <= ALLOWED_WRITES, paths)
        self.assertEqual(paths.count('/api/command/Stop%20Now'), 1)
        self.assertLessEqual(paths.count('/api/command/Start%20Playlist'), 1)
        for p in paths:
            self.assertNotIn('job', p.lower())
            self.assertNotIn('print', p.lower())

    def test_bench_publishes_unqualified_at_most_2hz_and_clears_before_cleanup(self):
        self.make()
        pub = self.attach()
        r = self.ctl.run(mode='bench', bench_seconds=10)
        self.assertEqual(r['end_reason'], 'bench_deadline', r)
        self.assertEqual(r['phase'], 'clean', r)
        self.assertFalse(r['display_heartbeat_qualified'])
        self.assertFalse(r['physical_display_verified'])
        pubs = pub.publishes()
        self.assertGreater(len(pubs), 5)
        self.assertEqual({q for _e, q, _t, _p in pubs}, {False})
        self.assertEqual({ph for *_x, ph in pubs}, {'live'})
        times = [t for _e, _q, t, _p in pubs]
        self.assertTrue(all(b - a >= m.HEARTBEAT_INTERVAL - 1e-9 for a, b in zip(times, times[1:])))
        self.assertEqual(r['display_heartbeat_writes'], len(pubs))
        self.assert_never_written_while_heartbeat_live()
        self.assert_original_restored()
        self.assert_only_expected_commands()

    def test_activate_publishes_qualified_only_with_all_flags_and_clears_on_stop(self):
        self.make(enabled=True, display_qualified=True, neutral_fallback_qualified=True)
        pub = self.attach()
        ticks = []

        def stop():
            if self.fake.own_group_present():
                ticks.append(1)
            return len(ticks) > 12
        r = self.ctl.run(mode='activate', activate=True, should_stop=stop)
        self.assertEqual(r['end_reason'], 'operator_stop', r)
        self.assertTrue(r['display_heartbeat_qualified'])
        self.assertTrue(pub.publishes())
        self.assertEqual({q for _e, q, _t, _p in pub.publishes()}, {True})
        self.assertFalse(r['physical_display_verified'])      # never synthesized
        self.assert_never_written_while_heartbeat_live()
        self.assert_original_restored()

    def test_default_controller_has_no_publisher(self):
        ctl = self.make()
        self.assertIsNone(ctl.health)
        r = ctl.run(mode='bench', bench_seconds=3)
        self.assertEqual(r['display_heartbeat_writes'], 0)
        self.assertEqual(sorted(os.listdir(self.data)), [m.STATE_FILE])

    def test_plan_never_publishes(self):
        self.make()
        pub = self.attach()
        self.ctl.plan()
        self.assertEqual(pub.events, [])

    def test_receiver_black_during_live_falls_back_and_withdraws(self):
        self.make()
        pub = self.attach()
        state = {}

        def stop():
            if self.fake.own_group_present() and 'black' not in state and len(pub.publishes()) >= 3:
                self.fake.preview = BLACK
                state['black'] = self.clock.t
            return False
        r = self.ctl.run(mode='bench', bench_seconds=60, should_stop=stop)
        self.assertEqual(r['end_reason'], 'receiver_content_stale', r)
        self.assertEqual(r['phase'], 'clean', r)
        self.assertTrue(self.fake.encoder)                      # VM side was healthy throughout
        withdraw = [t for e, _q, t, _p in pub.events if e == 'clear' and t >= state['black']][0]
        self.assertLessEqual(withdraw - state['black'], m.RECEIVER_PROBE_INTERVAL + 1e-9)
        self.assertEqual([t for _e, _q, t, _p in pub.publishes() if t >= withdraw], [])
        restart = [c[3] for c in self.fake.writes() if c[1] == '/api/command/Start%20Playlist'][0]
        self.assertLessEqual(restart - state['black'], m.RECEIVER_STALE_S + 2.0)
        self.assert_never_written_while_heartbeat_live()
        self.assert_original_restored()
        self.assert_shared_config_preserved()
        self.assert_only_expected_commands()

    def test_receiver_disconnected_during_live_falls_back(self):
        self.make()
        pub = self.attach()
        state = {}

        def down(path, limit):
            self.fake.calls.append(('GET', path, None, self.clock()))
            raise m.HttpFailure('http_503')

        def stop():
            if self.fake.own_group_present() and 'down' not in state and len(pub.publishes()) >= 2:
                self.fake.get_bytes = down
                state['down'] = self.clock.t
            return False
        r = self.ctl.run(mode='bench', bench_seconds=60, should_stop=stop)
        self.assertEqual(r['end_reason'], 'receiver_content_stale', r)
        self.assertEqual(r['phase'], 'clean', r)
        self.assertFalse(pub.live)
        self.assert_never_written_while_heartbeat_live()
        self.assert_original_restored()

    def test_identical_static_frames_are_not_a_freeze_and_probe_is_1hz(self):
        self.make()
        pub = self.attach()
        r = self.ctl.run(mode='bench', bench_seconds=12)        # preview bytes never change
        self.assertEqual(r['end_reason'], 'bench_deadline', r)
        live_start = [c[3] for c in self.fake.calls if c[0] == 'POST' and c[1] == GRP][0]
        live_end = [c[3] for c in self.fake.calls if c[0] == 'POST' and c[1] == GRP][1]
        probes = [c for c in self.fake.calls if c[0] == 'GET' and '/preview' in c[1]
                  and live_start <= c[3] <= live_end]
        self.assertGreaterEqual(len(probes), 8)
        self.assertLessEqual(len(probes), (live_end - live_start) / m.RECEIVER_PROBE_INTERVAL + 2)
        self.assertTrue(pub.publishes())

    def test_frozen_vm_frames_still_end_session(self):
        self.make()
        pub = self.attach()

        def stop():
            if self.fake.own_group_present() and self.fake.frozen is None and len(pub.publishes()) >= 2:
                self.fake.freeze()
            return False
        r = self.ctl.run(mode='bench', bench_seconds=60, should_stop=stop)
        self.assertEqual(r['end_reason'], 'stream_stale')
        self.assert_never_written_while_heartbeat_live()

    def test_stale_coordinator_ends_session_and_clears(self):
        self.make()
        pub = self.attach()

        def stop():
            if self.fake.own_group_present() and len(pub.publishes()) >= 2:
                self.fake.coordinator_fresh = False
            return False
        r = self.ctl.run(mode='bench', bench_seconds=60, should_stop=stop)
        self.assertEqual(r['end_reason'], 'coordinator_stale')
        self.assert_never_written_while_heartbeat_live()

    def test_slow_validator_does_not_keep_heartbeat_fresh(self):
        def slow(raw):
            if self.fake.own_group_present():
                self.clock.t += m.RECEIVER_STALE_S + 0.5        # probe "took" longer than freshness
            return b'GOOD' in raw
        self.make(validator=slow)
        pub = self.attach()
        r = self.ctl.run(mode='bench', bench_seconds=60)
        self.assertEqual(r['end_reason'], 'receiver_content_stale', r)
        self.assertLessEqual(len(pub.publishes()), 2)
        self.assertFalse(pub.live)
        self.assert_original_restored()

    def test_writer_failure_fails_closed(self):
        self.make(enabled=True, display_qualified=True, neutral_fallback_qualified=True)
        pub = self.attach(fail_after=2)
        r = self.ctl.run(mode='activate', activate=True)
        self.assertEqual(r['end_reason'], 'display_heartbeat_failed', r)
        self.assertEqual(r['phase'], 'clean', r)
        self.assertFalse(pub.live)
        self.assert_original_restored()

    def test_error_mid_session_clears_before_cleanup_network(self):
        self.make()
        pub = self.attach()

        def stop():
            if len(pub.publishes()) >= 3:
                raise KeyboardInterrupt
            return False
        with self.assertRaises(KeyboardInterrupt):
            self.ctl.run(mode='bench', bench_seconds=30, should_stop=stop)
        self.assert_never_written_while_heartbeat_live()
        self.assert_original_restored()
        self.assertEqual(self.ctl.load_state()['phase'], 'clean')

    def test_status_read_failure_withdraws_heartbeat_immediately(self):
        self.make()
        pub = self.attach()
        seen, state = [], {}

        def hook(method, path, body):
            self.live_at.append((method, path, pub.live))
            if pub.live and method == 'GET' and path == '/api/system/status':
                seen.append(1)
                if len(seen) == 3:
                    state['fail'] = self.clock.t
                    raise RuntimeError('SECRET boom')
        self.fake.hook = hook
        r = self.ctl.run(mode='bench', bench_seconds=10)
        self.assertEqual(r['end_reason'], 'bench_deadline', r)    # one transient failure is tolerated
        self.assertEqual(r['phase'], 'clean', r)
        self.assertIn(state['fail'], [t for e, _q, t, _p in pub.events if e == 'clear'])
        self.assertFalse(pub.live)
        self.assertNotIn('SECRET', json.dumps(r))
        self.assert_never_written_while_heartbeat_live()

    def test_reconcile_only_clears_own_and_never_publishes(self):
        ctl = self.make()
        pub = self.attach()
        (Path(self.data) / m.STATE_FILE).write_text(json.dumps({'version': 1, 'phase': 'live'}))
        rec = ctl.reconcile()
        self.assertEqual(rec['phase'], 'clean', rec)
        self.assertEqual(pub.publishes(), [])
        self.assertEqual(len(pub.clears()), 1)


@unittest.skipUnless(os.name == 'posix' and hasattr(os, 'O_NOFOLLOW') and os.open in os.supports_dir_fd,
                     'needs POSIX dir_fd and O_NOFOLLOW (Linux test host)')
class RealHeartbeatIntegration(Base):
    """Real video_health writer + reader against a private fake shm/proc/mountinfo tree."""
    SCRIPT = '/opt/fpp/plugins/fpp-santalink/native_video.py'
    BOOT = '0123abcd-4567-89ab-cdef-0123456789ab'

    def setUp(self):
        spec = importlib.util.spec_from_file_location(
            'video_health_it', Path(__file__).resolve().parents[1] / 'video_health.py')
        self.vh = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.vh)
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        for d in ('shm', 'proc'):
            (self.root / d).mkdir()
        (self.root / 'boot_id').write_text(self.BOOT + '\n')
        (self.root / 'mountinfo').write_text('36 22 0:31 / %s rw - tmpfs tmpfs rw\n'
                                             % str(self.root / 'shm').replace(' ', '\\040'))

    def env_for(self, mode_args, pid=31337):
        d = self.root / 'proc' / str(pid)
        d.mkdir(exist_ok=True)
        argv = ['/usr/bin/python3', self.SCRIPT, '--profile', '/x/p.json', '--data', self.data] + mode_args
        (d / 'cmdline').write_bytes(b'\0'.join(a.encode() for a in argv) + b'\0')
        return self.vh.Env(shm_root=self.root / 'shm', mountinfo=self.root / 'mountinfo',
                           boot_id_path=self.root / 'boot_id', proc_root=self.root / 'proc',
                           monotonic=self.clock, pid=lambda: pid, script=self.SCRIPT)

    def run_with_reads(self, mode, env, **kw):
        self.ctl.health = self.vh.HealthPublisher(self.data, env=env)
        seen = []

        def stop():
            if self.fake.own_group_present():
                seen.append(self.vh.read_status(self.data, env=env))
            return len(seen) > 10
        args = {'activate': True} if mode == 'activate' else {'bench_seconds': 30}
        r = self.ctl.run(mode=mode, should_stop=stop, **args)
        return r, seen

    def test_activate_is_ready_only_while_live(self):
        self.make(enabled=True, display_qualified=True, neutral_fallback_qualified=True)
        env = self.env_for(['--activate'])
        r, seen = self.run_with_reads('activate', env)
        self.assertEqual(r['end_reason'], 'operator_stop', r)
        self.assertTrue(seen[-1]['display_ready'], seen[-1])
        after = self.vh.read_status(self.data, env=env)
        self.assertFalse(after['display_ready'])
        self.assertEqual(after['code'], 'absent')
        self.assert_original_restored()

    def test_bench_is_never_ready(self):
        self.make()
        env = self.env_for(['--bench-seconds', '30'])
        r, seen = self.run_with_reads('bench', env)
        self.assertTrue(seen)
        self.assertFalse(any(s['display_ready'] for s in seen))
        self.assertIn('not_qualified', [s['code'] for s in seen])

    def test_black_receiver_withdraws_real_packet_quickly(self):
        self.make(enabled=True, display_qualified=True, neutral_fallback_qualified=True)
        env = self.env_for(['--activate'])
        self.ctl.health = self.vh.HealthPublisher(self.data, env=env)
        state, reads = {}, []

        def stop():
            if self.fake.own_group_present():
                reads.append((self.clock.t, self.vh.read_status(self.data, env=env)['display_ready']))
                if 'black' not in state and reads[-1][1]:
                    self.fake.preview = BLACK
                    state['black'] = self.clock.t
            return False
        r = self.ctl.run(mode='activate', activate=True, should_stop=stop)
        self.assertEqual(r['end_reason'], 'receiver_content_stale', r)
        late = [ok for t, ok in reads if t >= state['black'] + m.RECEIVER_PROBE_INTERVAL + m.MIN_POLL]
        self.assertFalse(any(late))
        self.assertFalse(self.vh.read_status(self.data, env=env)['display_ready'])
        self.assert_original_restored()


if __name__ == '__main__':
    unittest.main()

class StopOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
    def test_missing_data_is_safe_noop(self):
        self.assertEqual(m.stop_worker(self.data/'absent'), 0)
    def test_clean_or_unused_is_safe_noop(self):
        self.assertEqual(m.stop_worker(self.data), 0)
        (self.data/m.STATE_FILE).write_text(json.dumps({'version':1,'phase':'clean'}))
        self.assertEqual(m.stop_worker(self.data), 0)
    def test_orphan_or_corrupt_journal_blocks_upgrade(self):
        for value in ('{', json.dumps({'version':1,'phase':'live'}), json.dumps({'version':1,'phase':'uncertain'})):
            (self.data/m.STATE_FILE).write_text(value)
            with self.assertRaisesRegex(m.NativeVideoError,'reconciliation_required'):m.stop_worker(self.data)
    def test_held_lock_without_pid_blocks_upgrade(self):
        import os,fcntl
        fd=os.open(self.data/m.LOCK_FILE,os.O_RDWR|os.O_CREAT,0o600)
        try:
            fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            with self.assertRaisesRegex(m.NativeVideoError,'worker_lock_still_held'):m.stop_worker(self.data)
        finally:os.close(fd)
    def test_redirected_state_is_never_treated_as_clean(self):
        (self.data/m.STATE_FILE).symlink_to(self.data/'absent')
        with self.assertRaisesRegex(m.NativeVideoError,'reconciliation_required'):m.stop_worker(self.data)

    def test_stale_pid_with_orphan_journal_requests_reconciliation_without_signal(self):
        from unittest.mock import patch
        (self.data/m.PID_FILE).write_text(json.dumps({'pid':12345}))
        (self.data/m.STATE_FILE).write_text(json.dumps({'version':1,'phase':'live'}))
        with patch.object(m,'_verified',return_value=False), patch.object(m.os,'kill') as kill:
            with self.assertRaisesRegex(m.NativeVideoError,'reconciliation_required'):m.stop_worker(self.data)
            kill.assert_not_called()

class ScreenFpp(FakeFpp):
    experience_mode = 'screen'
    def get_health(self, url):
        return {**super().get_health(url), 'experienceMode': self.experience_mode}
    def post_json(self, path, body):
        result=super().post_json(path, body)
        if path == '/api/command/Start%20Playlist' and body[0]=='SantaLink-Tonight-20261211':
            self.slot[1]={'slot':1,'status':'playing','mediaFilename':'SantaLink-Tonight-Welcome-20261211.mp4'}
        return result

class PrinterFreeNativeTests(Base):
    def make_screen(self, **kw):
        clock=Clock();fake=ScreenFpp(clock)
        ctl=self.make(fake=fake,enabled=True,fallback_playlist='SantaLink-Tonight-20261211',fallback_media='SantaLink-Tonight-Welcome-20261211.mp4',**kw)
        # Base.make supplies its own deterministic clock; share it with the fake.
        fake.clock=self.clock
        fake.playlist='SantaLink-Tonight-20261211';fake.slot[1]['mediaFilename']='SantaLink-Tonight-Welcome-20261211.mp4'
        return ctl
    def test_persistent_screen_never_qualifies_physical_and_restores_welcome(self):
        ctl=self.make_screen();r=ctl.run(mode='screen',should_stop=lambda:self.clock()>1003)
        self.assertEqual(r['phase'],'clean',r);self.assertTrue(r['standby_restored'])
        self.assertFalse(r['display_heartbeat_qualified']);self.assertEqual(self.fake.playlist,'SantaLink-Tonight-20261211')
        self.assertEqual(self.fake.slot[1]['mediaFilename'],'SantaLink-Tonight-Welcome-20261211.mp4')
    def test_screen_refuses_wrong_server_mode_without_takeover(self):
        ctl=self.make_screen();self.fake.experience_mode='physical'
        r=ctl.run(mode='screen',should_stop=lambda:True)
        self.assertFalse(r['writes_performed']);self.assertEqual(self.fake.writes(),[])
    def test_arbitrary_fallback_pair_is_refused(self):
        with self.assertRaisesRegex(m.NativeVideoError,'fallback_pair_not_allowed'):
            m.NativeVideoProfile(stream_url=URL,fallback_playlist='Show',fallback_media='other.mp4').validate()
    def test_screen_requires_explicit_enabled_profile(self):
        ctl=self.make()
        with self.assertRaisesRegex(m.NativeVideoError,'screen_session_not_enabled'):ctl.run(mode='screen')
    def test_screen_source_outage_restores_welcome(self):
        ctl=self.make_screen()
        def stop():
            if self.fake.own_group_present():self.fake.encoder=False
            return False
        r=ctl.run(mode='screen',should_stop=stop)
        self.assertEqual(r['end_reason'],'encoder_stopped');self.assertEqual(r['phase'],'clean');self.assertTrue(r['standby_restored'])
    def test_screen_with_all_optical_flags_never_qualifies_printer(self):
        ctl=self.make_screen(display_qualified=True,neutral_fallback_qualified=True)
        r=ctl.run(mode='screen',should_stop=lambda:self.clock()>1003)
        self.assertFalse(r['display_heartbeat_qualified']);self.assertEqual(r['phase'],'clean')
    def test_mode_switch_during_screen_session_restores_welcome(self):
        ctl=self.make_screen()
        def stop():
            if self.fake.own_group_present():self.fake.experience_mode='physical'
            return False
        r=ctl.run(mode='screen',should_stop=stop)
        self.assertEqual(r['end_reason'],'screen_mode_required');self.assertEqual(r['phase'],'clean');self.assertTrue(r['standby_restored'])
