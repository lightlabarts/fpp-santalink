"""Fake-only tests for fpp-santalink/video_health.py and DeviceApp.status display fields.

Everything runs inside a private temporary directory: a fake shm root, a fake mountinfo file
that declares (or denies) tmpfs, a fake boot_id file and a fake /proc tree with cmdline
files. No real /dev/shm, /proc, process, service, network or device is touched, and no PID is
ever signalled. Intended for the Linux test host; these tests make no claim about Mac SMB
file-mode behaviour and skip where POSIX dir_fd/O_NOFOLLOW support is missing.
"""
import builtins, importlib.util, json, math, os, secrets, shutil, stat, sys, tempfile, types, unittest
from pathlib import Path
from unittest import mock

PLUGIN = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location('video_health', PLUGIN / 'video_health.py')
vh = importlib.util.module_from_spec(_spec)
sys.modules['video_health'] = vh
_spec.loader.exec_module(vh)

BOOT = '0123abcd-4567-89ab-cdef-0123456789ab'
OTHER_BOOT = 'ffffffff-4567-89ab-cdef-0123456789ab'
SCRIPT = '/opt/fpp/plugins/fpp-santalink/native_video.py'
DATA = '/home/fpp/media/plugindata/fpp-santalink'
POSIX_OK = (os.name == 'posix' and hasattr(os, 'O_NOFOLLOW') and os.open in os.supports_dir_fd
            and os.rename in os.supports_dir_fd)


@unittest.skipUnless(POSIX_OK, 'needs POSIX dir_fd and O_NOFOLLOW (Linux test host)')
class Harness(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.shm = self.tmp / 'shm'
        self.shm.mkdir()
        self.proc = self.tmp / 'proc'
        self.proc.mkdir()
        self.mountinfo = self.tmp / 'mountinfo'
        self.boot = self.tmp / 'boot_id'
        self.boot.write_text(BOOT + '\n')
        self.set_mount('tmpfs')
        self.t = 500.0
        self.fake_proc(4242, ['--activate'])

    # -- fixtures --
    def set_mount(self, fs, shadow=None):
        mp = str(self.shm).replace(' ', '\\040')
        lines = ['22 1 8:2 / / rw,relatime shared:1 - ext4 /dev/root rw',
                 '36 22 0:31 / %s rw,nosuid,nodev shared:5 - %s %s rw' % (mp, fs, fs)]
        if shadow:
            lines.append('37 36 0:32 / %s rw shared:6 - %s %s rw' % (mp, shadow, shadow))
        self.mountinfo.write_text('\n'.join(lines) + '\n')

    def env(self, pid=4242, euid=None):
        return vh.Env(shm_root=self.shm, mountinfo=self.mountinfo, boot_id_path=self.boot, proc_root=self.proc,
                      monotonic=lambda: self.t, euid=euid or os.geteuid, pid=lambda: pid, script=SCRIPT)

    def fake_proc(self, pid, mode_args, data=DATA, script=SCRIPT):
        d = self.proc / str(pid)
        d.mkdir(exist_ok=True)
        argv = ['/usr/bin/python3', script, '--profile', '/x/profile.json', '--data', data,
                '--base', 'http://127.0.0.1'] + mode_args
        (d / 'cmdline').write_bytes(b'\0'.join(a.encode() for a in argv) + b'\0')

    def hdir(self, uid=None):
        return self.shm / ('fpp-santalink-video-%d' % (uid if uid is not None else os.geteuid()))

    def hfile(self):
        return self.hdir() / 'health.json'

    def publisher(self, pid=4242, create=True):
        return vh.HealthPublisher(DATA, env=self.env(pid), create=create)

    def read(self, data=DATA, **kw):
        return vh.read_status(data, env=self.env(pid=9999, **kw))

    def packet(self, **over):
        p = {'version': 1, 'pid': 4242, 'data': DATA, 'boot_id': BOOT, 'mono': self.t,
             'qualified': True, 'phase': 'live'}
        p.update(over)
        return p

    def write_raw(self, raw, mode=0o600):
        d = self.hdir()
        d.mkdir(mode=0o700, exist_ok=True)
        os.chmod(d, 0o700)
        f = d / 'health.json'
        if f.exists() or f.is_symlink():
            f.unlink()
        f.write_bytes(raw if isinstance(raw, bytes) else json.dumps(raw).encode())
        os.chmod(f, mode)

    def assertNotReady(self, code, **kw):
        r = self.read(**kw)
        self.assertFalse(r['display_ready'], r)
        self.assertEqual(r['code'], code, r)
        return r


class GoodPacket(Harness):
    def test_good_qualified_packet_is_ready(self):
        self.publisher().publish(qualified=True)
        self.assertEqual(self.read(), {'display_ready': True, 'code': 'ok', 'age_s': 0.0})
        st_d, st_f = os.lstat(self.hdir()), os.lstat(self.hfile())
        self.assertEqual(stat.S_IMODE(st_d.st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(st_f.st_mode), 0o600)
        raw = self.hfile().read_bytes()
        self.assertLessEqual(len(raw), vh.MAX_BYTES)
        self.assertEqual(set(json.loads(raw)), vh.KEYS)
        for private in (b'http', b'profile', b'127.0.0.1', b'live.ts'):
            self.assertNotIn(private, raw)

    def test_age_boundary_is_three_seconds_monotonic(self):
        self.publisher().publish(qualified=True)
        self.t += 3.0
        self.assertTrue(self.read()['display_ready'])
        self.t += 0.05
        self.assertNotReady('stale')

    def test_bench_packet_is_never_ready(self):
        self.fake_proc(4242, ['--bench-seconds', '5'])
        self.publisher().publish(qualified=False)
        self.assertNotReady('not_qualified')

    def test_qualified_claim_from_bench_process_is_refused(self):
        self.fake_proc(4242, ['--bench-seconds', '5'])
        self.publisher().publish(qualified=True)
        self.assertNotReady('wrong_process')

    def test_publish_never_fsyncs(self):
        with mock.patch.object(vh.os, 'fsync', side_effect=AssertionError('fsync')):
            self.publisher().publish(qualified=True)
        self.assertTrue(self.read()['display_ready'])

    def test_republish_replaces_atomically_and_leaves_no_temp(self):
        p = self.publisher()
        for _ in range(5):
            p.publish(qualified=True)
            self.t += 0.5
        self.assertEqual(sorted(os.listdir(self.hdir())), ['health.json'])

    def test_default_env_targets_fixed_paths_and_sibling_script(self):
        e = vh.Env()
        self.assertEqual((e.shm_root, e.mountinfo, e.boot_id_path, e.proc_root),
                         ('/dev/shm', '/proc/self/mountinfo', '/proc/sys/kernel/random/boot_id', '/proc'))
        self.assertEqual(e.script(), str((PLUGIN / 'native_video.py').resolve()))
        self.assertEqual(e.dir_path(), '/dev/shm/fpp-santalink-video-%d' % os.geteuid())


class FreshnessAndIdentity(Harness):
    def test_stale_future_and_boot_change(self):
        self.publisher().publish(qualified=True)
        self.t += 10
        self.assertNotReady('stale')
        self.t -= 11
        self.assertNotReady('future')
        self.t += 1
        self.boot.write_text(OTHER_BOOT + '\n')
        self.assertNotReady('boot_changed')

    def test_wrong_script_data_or_pid(self):
        self.publisher().publish(qualified=True)
        self.fake_proc(4242, ['--activate'], script='/tmp/evil/native_video.py')
        self.assertNotReady('wrong_process')
        self.fake_proc(4242, ['--activate'], data='/home/fpp/media/plugindata/other')
        self.assertNotReady('wrong_data')
        self.fake_proc(4242, ['--activate'])
        self.assertNotReady('wrong_data', data='/home/fpp/media/plugindata/other')
        self.fake_proc(4242, ['--reconcile'])
        self.assertNotReady('wrong_process')
        shutil.rmtree(self.proc / '4242')
        self.assertNotReady('bad_pid')

    def test_pid_existence_alone_is_not_trusted(self):
        self.publisher().publish(qualified=True)
        (self.proc / '4242' / 'cmdline').write_bytes(b'/usr/bin/sleep\x00600\x00')
        self.assertNotReady('wrong_process')
        (self.proc / '4242' / 'cmdline').write_bytes(b'')
        self.assertNotReady('wrong_process')

    def test_relative_or_unnormalized_reader_data_dir(self):
        self.publisher().publish(qualified=True)
        for bad in ('relative/data', DATA + '/', DATA + '/../fpp-santalink', '', None):
            with self.subTest(bad=bad):
                self.assertNotReady('bad_data_dir', data=bad)


class FileShapeTests(Harness):
    def test_unknown_key_wrong_type_and_garbage(self):
        cases = [self.packet(extra=1), self.packet(qualified='true'), self.packet(version=2),
                 self.packet(pid=1), self.packet(pid=True), self.packet(phase='bench'),
                 self.packet(data='relative'), self.packet(boot_id='nope'), b'not json',
                 b'{"version":1,"version":1}', b'[1,2,3]']
        for c in cases:
            with self.subTest(c=c):
                self.write_raw(c)
                self.assertNotReady('malformed')
        raw = json.dumps(self.packet()).replace(str(self.t), 'NaN').encode()
        self.write_raw(raw)
        self.assertNotReady('malformed')

    def test_oversized_file(self):
        self.write_raw(b'{' + b' ' * (vh.MAX_BYTES + 10) + b'}')
        self.assertNotReady('oversize')

    def test_redirected_file_and_directory(self):
        real = self.tmp / 'elsewhere.json'
        real.write_text(json.dumps(self.packet()))
        os.chmod(real, 0o600)
        self.hdir().mkdir(mode=0o700)
        os.symlink(real, self.hfile())
        self.assertNotReady('symlink')
        shutil.rmtree(self.hdir())
        target = self.tmp / 'realdir'
        target.mkdir(mode=0o700)
        shutil.copy(real, target / 'health.json')
        os.chmod(target / 'health.json', 0o600)
        os.symlink(target, self.hdir())
        self.assertNotReady('symlink')

    def test_not_a_regular_file_and_hardlink(self):
        self.hdir().mkdir(mode=0o700)
        self.hfile().mkdir()
        self.assertNotReady('malformed')
        self.hfile().rmdir()
        self.write_raw(self.packet())
        os.link(self.hfile(), self.hdir() / 'second')
        self.assertNotReady('bad_mode')

    def test_bad_permissions(self):
        self.publisher().publish(qualified=True)
        os.chmod(self.hfile(), 0o644)
        self.assertNotReady('bad_mode')
        os.chmod(self.hfile(), 0o600)
        os.chmod(self.hdir(), 0o755)
        self.assertNotReady('bad_mode')

    def test_wrong_owner(self):
        fake_uid = os.geteuid() + 4000
        d = self.hdir(fake_uid)          # created by us, so owned by the real euid
        d.mkdir(mode=0o700)
        self.assertNotReady('wrong_owner', euid=lambda: fake_uid)

    def test_missing_directory_reads_absent_and_reader_never_creates(self):
        self.assertNotReady('absent')
        self.assertFalse(self.hdir().exists())
        with self.assertRaises(vh.HealthError):
            self.publisher(create=False)
        self.assertFalse(self.hdir().exists())


class MountTests(Harness):
    def test_non_tmpfs_is_refused_by_reader_and_writer(self):
        self.publisher().publish(qualified=True)
        self.set_mount('ext4')
        self.assertNotReady('not_tmpfs')
        with self.assertRaises(vh.HealthError) as cm:
            self.publisher()
        self.assertEqual(str(cm.exception), 'not_tmpfs')

    def test_shadowing_disk_mount_and_missing_mountinfo(self):
        self.publisher().publish(qualified=True)
        self.set_mount('tmpfs', shadow='xfs')
        self.assertNotReady('not_tmpfs')
        self.mountinfo.unlink()
        self.assertNotReady('not_tmpfs')

    def test_symlinked_shm_root_is_refused(self):
        self.publisher().publish(qualified=True)
        moved = self.tmp / 'shm-real'
        self.shm.rename(moved)
        os.symlink(moved, self.shm)
        self.assertNotReady('symlink')


class OwnershipOfPackets(Harness):
    def test_clean_stop_removes_only_own_packet(self):
        p = self.publisher()
        p.publish(qualified=True)
        self.assertTrue(p.clear())
        self.assertFalse(self.hfile().exists())
        self.assertFalse(p.clear())          # idempotent
        self.assertNotReady('absent')

    def test_foreign_live_packet_is_preserved_and_never_overwritten(self):
        self.publisher(4242).publish(qualified=True)
        before = self.hfile().read_bytes()
        self.fake_proc(7777, ['--activate'])
        other = self.publisher(7777)
        self.assertFalse(other.clear())
        with self.assertRaises(vh.HealthError) as cm:
            other.publish(qualified=True)
        self.assertEqual(str(cm.exception), 'foreign_live_packet')
        self.assertEqual(self.hfile().read_bytes(), before)
        self.assertTrue(self.read()['display_ready'])

    def test_other_data_dir_packet_is_not_cleared(self):
        self.publisher(4242).publish(qualified=True)
        same_pid_other_data = vh.HealthPublisher('/home/fpp/media/plugindata/other', env=self.env(4242))
        self.assertFalse(same_pid_other_data.clear())
        self.assertTrue(self.hfile().exists())

    def test_stale_or_dead_foreign_packet_may_be_replaced(self):
        self.publisher(4242).publish(qualified=True)
        shutil.rmtree(self.proc / '4242')        # writer gone: fresh-looking packet, dead pid
        self.fake_proc(7777, ['--activate'])
        self.publisher(7777).publish(qualified=True)
        self.assertEqual(json.loads(self.hfile().read_bytes())['pid'], 7777)

    def test_clear_removes_own_leftover_temp_files_only(self):
        p = self.publisher(4242)
        p.publish(qualified=True)
        (self.hdir() / '.health.4242.dead.tmp').write_bytes(b'x')
        (self.hdir() / '.health.7777.live.tmp').write_bytes(b'x')
        p.clear()
        self.assertEqual(sorted(os.listdir(self.hdir())), ['.health.7777.live.tmp'])


class ImportHasNoIO(unittest.TestCase):
    def test_module_body_performs_no_file_io(self):
        src = (PLUGIN / 'video_health.py').read_text()
        code = compile(src, str(PLUGIN / 'video_health.py'), 'exec')
        mod = types.ModuleType('video_health_probe')
        mod.__file__ = str(PLUGIN / 'video_health.py')
        boom = mock.Mock(side_effect=AssertionError('I/O at import'))
        with mock.patch.object(os, 'open', boom), mock.patch.object(os, 'lstat', boom), \
                mock.patch.object(os, 'stat', boom), mock.patch.object(os, 'mkdir', boom), \
                mock.patch.object(os, 'listdir', boom), mock.patch.object(os, 'replace', boom), \
                mock.patch.object(os, 'unlink', boom), mock.patch.object(builtins, 'open', boom), \
                mock.patch.object(Path, 'resolve', boom):
            exec(code, mod.__dict__)
        boom.assert_not_called()


class DeviceAppDisplayStatus(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(PLUGIN))
        self.addCleanup(lambda: sys.path.remove(str(PLUGIN)) if str(PLUGIN) in sys.path else None)
        import device_service as ds
        self.ds = ds
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.data = self.tmp / 'data'
        ds.initialize_config(self.data)

    def app(self, reader=None):
        a = self.ds.DeviceApp(self.data, self.tmp / 'proofs', display_reader=reader)
        self.addCleanup(a.close)
        return a

    def test_default_is_not_ready_and_existing_fields_preserved(self):
        st = self.app().status()
        self.assertFalse(st['display_ready'])
        self.assertIn(st['display_status']['code'], vh.CODES)
        for key in ('mode', 'real_printing', 'blocked', 'tickets', 'instance_id'):
            self.assertIn(key, st)
        self.assertEqual((st['mode'], st['real_printing']), ('qualification_hold', False))
        self.assertNotIn('printer', st)

    def test_ready_reader_only_adds_display_fields(self):
        seen = []

        def reader(data_dir):
            seen.append(data_dir)
            return {'display_ready': True, 'code': 'ok', 'age_s': 0.4}
        st = self.app(reader).status()
        self.assertEqual(seen, [str(self.data.resolve())])
        self.assertIs(st['display_ready'], True)
        self.assertEqual(st['display_status'], {'code': 'ok', 'age_s': 0.4})
        self.assertEqual((st['mode'], st['real_printing']), ('qualification_hold', False))

    def test_misbehaving_reader_fails_closed(self):
        def boom(_d):
            raise RuntimeError('SECRET path /home/fpp')
        cases = [(boom, 'unavailable'), (lambda d: None, 'unavailable'),
                 (lambda d: {'display_ready': True, 'code': 'stale', 'age_s': 9.0}, 'stale'),
                 (lambda d: {'display_ready': 'yes', 'code': 'ok', 'age_s': 0}, 'ok'),
                 (lambda d: {'display_ready': True, 'code': 'Porch Cam', 'age_s': 0}, 'unavailable')]
        for reader, code in cases:
            with self.subTest(code=code):
                a = self.ds.DeviceApp(self.data, self.tmp / 'proofs', display_reader=reader)
                try:
                    st = a.status()
                finally:
                    a.close()
                self.assertIs(st['display_ready'], False)
                self.assertEqual(st['display_status']['code'], code)
                self.assertNotIn('SECRET', json.dumps(st))
                self.assertNotIn('Porch', json.dumps(st))

    def test_nonsense_age_is_dropped(self):
        for age in (math.nan, -1, 1e9, 'x'):
            with self.subTest(age=age):
                st = self.app(lambda d, a=age: {'display_ready': False, 'code': 'stale', 'age_s': a}).status()
                self.assertIsNone(st['display_status']['age_s'])


if __name__ == '__main__':
    unittest.main()
