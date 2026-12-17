"""Simulated tests for watch mode (watch.py and eos_sync --watch).

Announcements are scripted datagrams and time is a fake clock: these are not
hardware results. The SSDP shapes mirror what the EOS 80D sent (2026-12-14),
with placeholder identifiers.
"""
import contextlib
import io
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import eos_sync  # noqa: E402
import watch  # noqa: E402
from fake_camera import FakeCamera  # noqa: E402
from test_eos_sync import TEST_GUID, TEST_NAME, CameraTestCase, sample_objects  # noqa: E402

CAMERA = '192.0.2.10'   # documentation address
OTHER = '192.0.2.99'
UUID = 'uuid:00000000-0000-0000-0000-000000000000'


CANON_NT = 'urn:schemas-canon-com:service:ICPO-SmartPhoneEOSSystemService:1'


def notify(nts, nt='upnp:rootdevice', uuid=UUID):
    lines = ['NOTIFY * HTTP/1.1', 'Host: 239.255.255.250:1900', 'Cache-Control: max-age=1800',
             f'Location: http://{CAMERA}:49152/upnp/CameraDevDesc.xml', f'NT: {nt}', f'NTS: {nts}',
             'Server: Camera OS/1.0 UPnP/1.0 Canon Device Discovery/1.0', f'USN: {uuid}::{nt}', '', '']
    return '\r\n'.join(lines).encode('latin-1')


def wake(port, ip=CAMERA, uuid=UUID):
    """One camera wake as observed: byebye burst, then alive burst, from one source port.

    Each burst names the root device, then Canon's smartphone service (as on the 80D).
    """
    def burst(nts, count):
        return ([(notify(nts, uuid=uuid), (ip, port))] * (count - 1)
                + [(notify(nts, nt=CANON_NT, uuid=uuid), (ip, port))])
    return burst('ssdp:byebye', 3) + burst('ssdp:alive', 4)


class Done(Exception):
    pass


class Script:
    """Fake clock, sleep and recv. Each datagram is delivered at its scheduled time."""

    def __init__(self, events):
        self.now = 1000.0
        self.events = list(events)   # (delay before delivery, packet)
        self.sleeps = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def recv(self, timeout):
        if not self.events:
            raise Done
        delay, packet = self.events.pop(0)
        self.now += delay
        return packet


class WatcherHarness(unittest.TestCase):
    def make(self, events, results=None):
        self.script = Script(events)
        self.results = list(results or [])
        self.sessions, self.uploads, self.logs = [], [], []

        def sync_camera():
            self.sessions.append(self.script.now)
            return self.results.pop(0) if self.results else True

        return watch.Watcher(CAMERA, sync_camera, lambda: self.uploads.append(self.script.now),
                             self.script.recv, clock=self.script.clock, sleep=self.script.sleep,
                             log=self.logs.append)

    def run_watcher(self, watcher, startup_attempt=False):
        with self.assertRaises(Done):
            watcher.run(startup_attempt=startup_attempt)


class ParseTests(unittest.TestCase):
    def test_alive_and_byebye(self):
        self.assertEqual(watch.parse_notify(notify('ssdp:alive')), 'ssdp:alive')
        self.assertEqual(watch.parse_notify(notify('ssdp:byebye')), 'ssdp:byebye')

    def test_bare_newlines_and_case(self):
        self.assertEqual(watch.parse_notify(b'notify * HTTP/1.1\nnts:  SSDP:ALIVE \n\n'), 'ssdp:alive')

    def test_not_a_notify(self):
        self.assertIsNone(watch.parse_notify(b'M-SEARCH * HTTP/1.1\r\nNTS: ssdp:alive\r\n\r\n'))
        self.assertIsNone(watch.parse_notify(b'HTTP/1.1 200 OK\r\nST: upnp:rootdevice\r\n\r\n'))
        self.assertIsNone(watch.parse_notify(b'NOTIFY * HTTP/1.1\r\nNT: x\r\n\r\n'))
        self.assertIsNone(watch.parse_notify(b''))
        self.assertIsNone(watch.parse_notify(os.urandom(64).replace(b'N', b'x')))


class TriggerTests(WatcherHarness):
    def test_one_session_per_wake_after_settle(self):
        w = self.make([(5, p) for p in wake(54934)])
        self.run_watcher(w)
        self.assertEqual(len(self.sessions), 1)
        self.assertEqual(len(self.uploads), 1)
        self.assertIn(watch.SETTLE, self.script.sleeps)

    def test_byebye_alone_and_other_hosts_are_ignored(self):
        events = [(1, (notify('ssdp:byebye'), (CAMERA, 1)))]
        events += [(1, p) for p in wake(40000, ip=OTHER)]
        events += [(1, (b'garbage', (CAMERA, 2)))]
        w = self.make(events)
        self.run_watcher(w)
        self.assertEqual(self.sessions, [])
        self.assertEqual(self.uploads, [])

    def test_repeat_alive_from_the_same_wake_does_not_resync(self):
        # an alive with no byebye before it belongs to the wake already handled
        events = [(1, p) for p in wake(54934)] + [(60, (notify('ssdp:alive'), (CAMERA, 54934)))]
        w = self.make(events)
        self.run_watcher(w)
        self.assertEqual(len(self.sessions), 1)

    def test_alive_after_long_silence_syncs_without_byebye(self):
        # back in range, or the byebye datagrams were lost
        alive = (notify('ssdp:alive'), (CAMERA, 54934))
        events = [(1, p) for p in wake(54934)] + [(watch.STALE + 1, alive), (1, alive)]
        w = self.make(events)
        self.run_watcher(w)
        self.assertEqual(len(self.sessions), 2)
        self.assertEqual(sum('announced itself' in m for m in self.logs), 2)

    def test_silence_rule_still_ignores_the_reannounce_after_a_long_session(self):
        alive = (notify('ssdp:alive'), (CAMERA, 54934))
        w = self.make([(1, p) for p in wake(54934)] + [(15, alive)])
        real = w.sync_camera

        def long_session():   # a big download: the camera is silent while it runs
            self.script.now += watch.STALE * 3
            return real()
        w.sync_camera = long_session
        self.run_watcher(w)
        self.assertEqual(len(self.sessions), 1)
        self.assertTrue(any('re-announced' in m for m in self.logs))

    def test_each_new_wake_syncs_again(self):
        events = []
        for port in (54934, 54935, 54936):
            events += [(60, wake(port)[0])] + [(0.5, p) for p in wake(port)[1:]]
        w = self.make(events)
        self.run_watcher(w)
        self.assertEqual(len(self.sessions), 3)
        self.assertEqual(len(self.uploads), 3)

    def test_wake_during_cooldown_waits_instead_of_dropping(self):
        # after failed attempts a quick new wake is real (no re-announce suppression)
        events = [(1, p) for p in wake(54934)] + [(0, p) for p in wake(54935)]
        w = self.make(events, results=[False] * watch.ATTEMPTS + [True])
        self.run_watcher(w)
        self.assertEqual(len(self.sessions), watch.ATTEMPTS + 1)
        self.assertGreaterEqual(self.sessions[-1] - self.sessions[-2], watch.COOLDOWN)

    def test_reannounce_after_completed_session_does_not_resync(self):
        # hardware 2026-12-14: a new-port alive 11-20 s after every close made watch mode
        # sync again and again (4 sessions in 70 s) before this rule
        for gap in (11, 15, 20):
            with self.subTest(gap=gap):
                events = [(0, p) for p in wake(54912)]
                events += [(gap, wake(54913)[0])] + [(0.1, p) for p in wake(54913)[1:]]
                w = self.make(events)
                self.run_watcher(w)
                self.assertEqual(len(self.sessions), 1)
                self.assertEqual(len(self.uploads), 1)
                self.assertEqual(sum('re-announced' in m for m in self.logs), 1)

    def test_wake_from_the_same_port_syncs(self):
        # hardware 2026-12-14 17:35-17:44: power-on, off/on 31 s after the close and a
        # half-press wake all came from one source port; the old same-port rule ignored them
        events = []
        for delay in (5, 31, 530):
            events += [(delay, wake(54911)[0])] + [(0.1, p) for p in wake(54911)[1:]]
        w = self.make(events)
        self.run_watcher(w)
        self.assertEqual(len(self.sessions), 3)
        self.assertEqual(len(self.uploads), 3)

    def test_power_on_31_s_after_a_close_syncs(self):
        events = [(0, p) for p in wake(54911)]
        events += [(31, wake(54911)[0])] + [(0.1, p) for p in wake(54911)[1:]]
        w = self.make(events)
        self.run_watcher(w)
        self.assertEqual(len(self.sessions), 2)

    def test_only_the_first_wake_after_a_session_can_be_a_reannounce(self):
        # re-announce 11 s after the close, then the user wakes it 5 s later: sync
        events = [(0, p) for p in wake(54912)]
        events += [(11, wake(54913)[0])] + [(0.1, p) for p in wake(54913)[1:]]
        events += [(5, wake(54914)[0])] + [(0.1, p) for p in wake(54914)[1:]]
        w = self.make(events)
        self.run_watcher(w)
        self.assertEqual(len(self.sessions), 2)
        self.assertEqual(sum('re-announced' in m for m in self.logs), 1)

    def test_real_wake_after_reannounce_window_syncs(self):
        # re-announce, camera sleeps (~57 s idle), user wakes it later
        events = [(1, p) for p in wake(54916)]
        events += [(15, wake(54917)[0])] + [(0.1, p) for p in wake(54917)[1:]]
        events += [(120, wake(54918)[0])] + [(0.1, p) for p in wake(54918)[1:]]
        w = self.make(events)
        self.run_watcher(w)
        self.assertEqual(len(self.sessions), 2)

    def test_quick_alive_after_failed_startup_attempt_syncs(self):
        # camera off at startup (attempt times out), user powers it on seconds later
        events = [(5, p) for p in wake(54934)]
        w = self.make(events, results=[False, True])
        self.run_watcher(w, startup_attempt=True)
        self.assertEqual(len(self.sessions), 2)

    def test_reannounce_window_counts_from_the_end_of_the_session(self):
        # the session ends at the last wake packet + SETTLE; the next wake's alive comes
        # after its 3 byebyes, 0.1 s apart
        for offset, sessions in ((-1, 1), (1, 2)):
            with self.subTest(offset=offset):
                events = [(0, p) for p in wake(54934)]
                events += [(watch.REANNOUNCE + offset - 0.3, wake(54935)[0])]
                events += [(0.1, p) for p in wake(54935)[1:]]
                w = self.make(events)
                self.run_watcher(w)
                self.assertEqual(len(self.sessions), sessions)

    def test_failed_session_is_retried_cooldown_apart_then_given_up(self):
        w = self.make([(1, p) for p in wake(54934)], results=[False, False, False, True])
        self.run_watcher(w)
        self.assertEqual(len(self.sessions), watch.ATTEMPTS)
        gaps = [b - a for a, b in zip(self.sessions, self.sessions[1:])]
        self.assertTrue(all(g >= watch.COOLDOWN for g in gaps), gaps)
        self.assertEqual(len(self.uploads), 1)   # pending uploads still proceed
        self.assertTrue(any('not synced' in m for m in self.logs))

    def test_retry_stops_at_first_success(self):
        w = self.make([(1, p) for p in wake(54934)], results=[False, True])
        self.run_watcher(w)
        self.assertEqual(len(self.sessions), 2)

    def test_startup_makes_a_single_attempt(self):
        w = self.make([], results=[False])
        self.run_watcher(w, startup_attempt=True)
        self.assertEqual(len(self.sessions), 1)
        self.assertEqual(len(self.uploads), 1)

    def test_sync_exception_still_sets_cooldown(self):
        script = Script([(1, p) for p in wake(54934)])
        w = watch.Watcher(CAMERA, mock.Mock(side_effect=KeyboardInterrupt), lambda: None,
                          script.recv, clock=script.clock, sleep=script.sleep, log=lambda m: None)
        with self.assertRaises(KeyboardInterrupt):
            w.run(startup_attempt=False)
        self.assertGreater(w.ready_at, script.now)


class LockTests(unittest.TestCase):
    def test_second_instance_is_refused_and_lock_is_released(self):
        with tempfile.TemporaryDirectory() as tmp:
            with watch.InstanceLock(tmp):
                with self.assertRaises(RuntimeError):
                    with watch.InstanceLock(tmp):
                        pass
            with watch.InstanceLock(tmp):   # released after exit
                pass

    def test_cli_refuses_to_run_while_locked(self):
        with tempfile.TemporaryDirectory() as tmp:
            err = io.StringIO()
            argv = ['eos_sync.py', '--ip', '127.0.0.1', '--data-dir', tmp, '--list']
            with watch.InstanceLock(tmp), mock.patch.object(sys, 'argv', argv), \
                    contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as cm:
                eos_sync.main()
            self.assertEqual(cm.exception.code, 1)
            self.assertIn('Another eos_sync process', err.getvalue())


class CliTests(unittest.TestCase):
    def test_watch_rejects_one_shot_options(self):
        for extra in (['--list'], ['--file', 'X.JPG'], ['--upload-only', '--immich-url', 'https://x'],
                      ['--immich-check', '--immich-url', 'https://x']):
            with mock.patch.object(sys, 'argv', ['eos_sync.py', '--ip', '127.0.0.1', '--watch', *extra]), \
                    contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
                eos_sync.main()
            self.assertEqual(cm.exception.code, 2, extra)


class EndToEndTests(CameraTestCase):
    def test_watch_downloads_on_announcement_with_fake_camera(self):
        fake = FakeCamera(sample_objects())
        real = socket.create_connection
        script = Script([(1, p) for p in wake(54934, ip='127.0.0.1')])
        args = self.args()

        def connect(address, *a, **kw):
            return real(('127.0.0.1', fake.port), *a, **kw)

        out = io.StringIO()
        w = watch.Watcher('127.0.0.1', lambda: eos_sync.camera_pass(args), lambda: None, script.recv,
                          clock=script.clock, sleep=script.sleep, log=lambda m: print(m))
        with fake, mock.patch.object(eos_sync.socket, 'create_connection', connect), \
                contextlib.redirect_stdout(out), self.assertRaises(Done):
            w.run(startup_attempt=False)
        self.assertIsNone(fake.error)
        self.assertIn('3 downloaded', out.getvalue())
        self.assertEqual(fake.opcodes[-1], 0x1003)   # session closed
        self.assert_read_only(fake)


class SignalTests(unittest.TestCase):
    def test_sigterm_stops_watch_mode_with_code_130(self):
        """Real process, real (but silent) multicast listener; the camera address is unroutable."""
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, PYTHONUNBUFFERED='1')
            root = Path(__file__).resolve().parent.parent
            proc = subprocess.Popen(
                [sys.executable, str(root / 'eos_sync.py'), '--watch', '--ip', '192.0.2.1',
                 '--data-dir', tmp, '--guid', TEST_GUID, '--name', TEST_NAME, '--output', tmp, '--backlog', 'skip'],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
            try:
                deadline = time.monotonic() + 15
                seen = ''
                while 'Watching for camera' not in seen and time.monotonic() < deadline:
                    line = proc.stdout.readline().decode()
                    if not line:
                        break
                    seen += line
                if 'Watching for camera' not in seen:
                    proc.kill()
                    self.skipTest(f'watch mode could not start here: {seen[-300:]}')
                proc.send_signal(signal.SIGTERM)
                code = proc.wait(timeout=15)
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.stdout.close()
            self.assertEqual(code, 130)


if __name__ == '__main__':
    unittest.main()


class CameraAddressTests(unittest.TestCase):
    """Discovery by announcement (simulated; the 80D's NOTIFY shape with a placeholder uuid)."""

    def headers(self, nts='ssdp:alive', nt=CANON_NT, uuid=UUID):
        return watch.notify_headers(notify(nts, nt=nt, uuid=uuid))

    def test_uuid_is_read_from_the_usn(self):
        self.assertEqual(watch.notify_uuid(self.headers()), UUID[5:])
        self.assertEqual(watch.notify_uuid({'usn': 'uuid:ABC'}), 'abc')
        self.assertIsNone(watch.notify_uuid({'usn': 'urn:x'}))
        self.assertIsNone(watch.notify_uuid({}))

    def test_first_canon_smartphone_camera_is_adopted_and_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            logs = []
            cam = watch.CameraAddress.load(tmp, log=logs.append)
            self.assertIsNone(cam.ip)
            self.assertFalse(cam.match(OTHER, self.headers(nt='upnp:rootdevice', uuid='uuid:a-tv')))
            self.assertFalse(cam.match(CAMERA, self.headers(nt='upnp:rootdevice')))  # not yet known as Canon
            self.assertTrue(cam.match(CAMERA, self.headers()))
            self.assertEqual((cam.ip, cam.uuid), (CAMERA, UUID[5:]))
            again = watch.CameraAddress.load(tmp)
            self.assertEqual((again.ip, again.uuid), (CAMERA, UUID[5:]))
            self.assertTrue(again.match(CAMERA, self.headers(nt='upnp:rootdevice')))
            self.assertFalse(any(UUID[5:] in line for line in logs))

    def test_known_camera_is_followed_to_a_new_address_and_others_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            logs = []
            cam = watch.CameraAddress(CAMERA, UUID[5:], os.path.join(tmp, 'camera.json'), logs.append)
            self.assertFalse(cam.match(CAMERA, self.headers(uuid='uuid:another-camera')))
            self.assertTrue(cam.match('192.0.2.77', self.headers(nt='upnp:rootdevice')))
            self.assertEqual(cam.ip, '192.0.2.77')
            self.assertEqual(logs, ['Camera is now at 192.0.2.77'])
            self.assertEqual(watch.CameraAddress.load(tmp).ip, '192.0.2.77')

    def test_explicit_ip_learns_the_uuid_then_follows_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            cam = watch.CameraAddress.load(tmp, ip=CAMERA)
            self.assertFalse(cam.match(OTHER, self.headers(uuid='uuid:another-camera')))
            self.assertTrue(cam.match(CAMERA, self.headers(nt='upnp:rootdevice')))
            self.assertIsNone(cam.uuid)                 # only the Canon service line teaches the uuid
            self.assertTrue(cam.match(CAMERA, self.headers()))
            self.assertEqual(cam.uuid, UUID[5:])
            self.assertTrue(cam.match('192.0.2.77', self.headers()))
            self.assertEqual(cam.ip, '192.0.2.77')

    def test_invalid_camera_file_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'camera.json').write_text('[1, 2]')
            with self.assertRaises(ValueError):
                watch.CameraAddress.load(tmp)

    def test_watcher_without_address_waits_for_the_first_wake(self):
        script = Script([(1, p) for p in wake(54911)] + [(5, p) for p in wake(54911, ip='192.0.2.77')])
        synced_at = []
        cam = watch.CameraAddress()
        w = watch.Watcher(cam, lambda: synced_at.append((script.now, cam.ip)) or True, lambda: None,
                          script.recv, clock=script.clock, sleep=script.sleep, log=lambda m: None,
                          reannounce=0)
        with self.assertRaises(Done):
            w.run()
        self.assertEqual([ip for _, ip in synced_at], [CAMERA, '192.0.2.77'])   # no startup attempt
