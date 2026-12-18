"""Simulated tests for the status snapshot (status.py and its hooks). Not hardware results."""
import argparse
import socket
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import eos_sync  # noqa: E402
import status  # noqa: E402
import watch  # noqa: E402
from catalog import Catalog  # noqa: E402
from fake_camera import FakeCamera  # noqa: E402
from test_eos_sync import CameraTestCase, sample_objects  # noqa: E402
from test_watch import CAMERA, Script, wake  # noqa: E402


class Clock:
    def __init__(self, now=5000.0):
        self.now = now

    def __call__(self):
        return self.now


class StatusModelTests(unittest.TestCase):
    def test_unknown_is_none_not_zero(self):
        snap = status.Status().snapshot()
        self.assertEqual(snap['camera']['state'], 'unknown')
        self.assertIsNone(snap['camera']['last_seen'])
        self.assertIsNone(snap['card']['objects'])
        self.assertIsNone(snap['card']['media'])
        self.assertFalse(snap['card']['complete'])
        self.assertIsNone(snap['local'])
        self.assertIsNone(snap['transfer'])
        self.assertEqual(snap['events'], [])

    def test_snapshot_is_a_copy(self):
        st = status.Status()
        snap = st.snapshot()
        snap['camera']['state'] = 'changed'
        snap['events'].append('x')
        self.assertEqual(st.snapshot()['camera']['state'], 'unknown')
        self.assertEqual(st.snapshot()['events'], [])

    def test_events_are_bounded_and_newest_first(self):
        st = status.Status()
        for i in range(status.EVENTS + 5):
            st.event(f'e{i}')
        events = st.snapshot()['events']
        self.assertEqual(len(events), status.EVENTS)
        self.assertEqual(events[0]['text'], f'e{status.EVENTS + 4}')
        self.assertEqual(events[-1]['text'], 'e5')

    def test_summary_events_survive_many_details(self):
        st = status.Status()
        st.event('Camera woke up', summary=True)
        for i in range(status.EVENTS * 2):
            st.event(f'Downloaded IMG_{i:04}.JPG')
        snap = st.snapshot()
        self.assertEqual([e['text'] for e in snap['summary']], ['Camera woke up'])
        self.assertTrue(snap['summary'][0]['summary'])
        self.assertNotIn('Camera woke up', [e['text'] for e in snap['events']])   # crowded out there
        for i in range(status.SUMMARY_EVENTS + 3):
            st.event(f's{i}', summary=True)
        self.assertEqual(len(st.snapshot()['summary']), status.SUMMARY_EVENTS)

    def test_progress_is_throttled_but_completion_recorded(self):
        clock = Clock()
        st = status.Status(clock=clock)
        st.transfer_start('IMG_0001.JPG', 1000)
        clock.now += 0.1
        st.transfer_progress(100)                     # too soon: not recorded
        self.assertEqual(st.snapshot()['transfer']['received'], 0)
        clock.now += 0.5
        st.transfer_progress(400)
        transfer = st.snapshot()['transfer']
        self.assertEqual(transfer['received'], 400)
        self.assertAlmostEqual(transfer['speed'], 400 / 0.6)
        clock.now += 0.01
        st.transfer_progress(1000)                    # last chunk always recorded
        self.assertEqual(st.snapshot()['transfer']['received'], 1000)
        st.transfer_end()
        self.assertIsNone(st.snapshot()['transfer'])

    def test_progress_without_transfer_is_ignored(self):
        st = status.Status()
        st.transfer_progress(10)
        self.assertIsNone(st.snapshot()['transfer'])


class CatalogCountTests(unittest.TestCase):
    def test_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            cat = Catalog(Path(tmp) / 'state.sqlite3')
            try:
                self.assertEqual(set(cat.counts().values()), {0})
                keys = [(1, 2, f'IMG_{i}.JPG', 10, '20261215T000000') for i in range(6)]
                for key in keys[:4]:
                    cat.staged(key, f'/x/{key[2]}', 'a' * 64, 'b' * 40)
                cat.failed(keys[4], 'interrupted')
                cat.skip_existing([keys[5]])
                rows = {r['filename']: r['id'] for r in cat.pending_uploads()}
                cat.upload_result(rows['IMG_0.JPG'], 'uploaded', 'id0')
                cat.upload_result(rows['IMG_1.JPG'], 'duplicate', 'id1')
                cat.upload_result(rows['IMG_2.JPG'], 'failed', error='boom')
                self.assertEqual(cat.counts(), {
                    'staged': 4, 'download_incomplete': 1, 'skipped': 1, 'uploaded': 1,
                    'duplicate': 1, 'upload_pending': 2, 'upload_failed': 1})
            finally:
                cat.close()


class SyncStatusTests(CameraTestCase):
    def test_whole_card_session_fills_card_and_session(self):
        st = status.Status()
        self.run_sync(FakeCamera(sample_objects()), status=st)
        snap = st.snapshot()
        self.assertEqual(snap['card']['objects'], 5)
        self.assertEqual(snap['card']['media'], 3)
        self.assertTrue(snap['card']['complete'])
        self.assertIsNotNone(snap['card']['as_of'])
        self.assertEqual(snap['session'], {'downloaded': 3, 'present': 0, 'queued': 0})
        self.assertIsNone(snap['transfer'])
        texts = [e['text'] for e in snap['events']]
        self.assertIn('Camera session finished: 3 downloaded', texts)
        self.assertEqual([e['text'] for e in snap['summary']], ['3 new files from the camera'])
        self.assertTrue(any(t.startswith('Downloaded MVI_0002.MP4') for t in texts))
        # A second session finds everything present and resets the session counts.
        self.run_sync(FakeCamera(sample_objects()), status=st)
        self.assertEqual(st.snapshot()['session'], {'downloaded': 0, 'present': 3, 'queued': 0})
        self.assertEqual(st.snapshot()['summary'][0]['text'], 'No new photos on the camera')

    def test_progress_reaches_the_full_size(self):
        st = status.Status()
        seen = []
        real = st.transfer_progress
        st.transfer_progress = lambda received: (seen.append(received), real(received))
        self.run_sync(FakeCamera(sample_objects()), status=st, file='MVI_0002.MP4')
        self.assertEqual(seen[-1], 300_001)
        self.assertEqual(seen, sorted(seen))

    def test_limited_scan_is_marked_incomplete(self):
        st = status.Status()
        self.run_sync(FakeCamera(sample_objects()), status=st, limit=2)
        self.assertEqual(st.snapshot()['card']['objects'], 5)   # what the camera reported
        self.assertFalse(st.snapshot()['card']['complete'])

    def test_failed_download_clears_transfer_and_logs(self):
        st = status.Status()
        fake = FakeCamera(sample_objects(), faults={(0x1009, 0x13): 'short'})
        with self.assertRaises(ValueError):
            self.run_sync(fake, status=st)
        snap = st.snapshot()
        self.assertIsNone(snap['transfer'])
        self.assertIsNone(snap['card']['objects'])              # no finished scan yet
        self.assertTrue(any('MVI_0002.MP4 stopped' in e['text'] for e in snap['events']))


class PassStatusTests(CameraTestCase):
    def test_camera_pass_failure_and_success(self):
        free = socket.socket()
        free.bind(('127.0.0.1', 0))
        port = free.getsockname()[1]
        free.close()                                            # nothing listens there
        args = self.args(status=status.Status())
        real = socket.create_connection
        with unittest.mock.patch.object(eos_sync.socket, 'create_connection',
                                        lambda a, *x, **k: real(('127.0.0.1', port), *x, **k)), \
                unittest.mock.patch('sys.stderr'):
            self.assertFalse(eos_sync.camera_pass(args))
        snap = args.status.snapshot()
        self.assertEqual(snap['camera']['state'], 'error')
        self.assertIn('refused', snap['camera']['last_error'].lower())
        self.assertIsNotNone(snap['storage']['as_of'])

        fake = FakeCamera(sample_objects())
        with fake, unittest.mock.patch.object(
                eos_sync.socket, 'create_connection',
                lambda a, *x, **k: real(('127.0.0.1', fake.port), *x, **k)), \
                unittest.mock.patch('sys.stdout'):
            self.assertTrue(eos_sync.camera_pass(args))
        snap = args.status.snapshot()
        self.assertEqual(snap['camera']['state'], 'idle')
        self.assertIsNone(snap['camera']['last_error'])
        self.assertIsNotNone(snap['camera']['last_success'])
        self.assertEqual(snap['local']['staged'], 3)
        self.assertEqual(snap['local']['upload_pending'], 3)

    def test_upload_pass_error_is_reported(self):
        key = self.data / 'immich-api-key'
        self.data.mkdir(parents=True)
        key.write_text('placeholder-key\n')
        key.chmod(0o600)
        args = argparse.Namespace(**vars(self.args()), status=status.Status(),
                                  immich_url='http://127.0.0.1:9', immich_key_file=key,
                                  immich_allow_http=True, immich_check=False, immich_day_albums=False)
        with unittest.mock.patch('sys.stderr'), unittest.mock.patch('sys.stdout'), \
                unittest.mock.patch('immich.time.sleep'):
            self.assertFalse(eos_sync.upload_pass(args))
        snap = args.status.snapshot()
        self.assertEqual(snap['immich']['state'], 'error')
        self.assertIsNotNone(snap['immich']['last_error'])
        self.assertNotIn('placeholder-key', str(snap))
        self.assertEqual(len(snap['summary']), 1)
        self.assertIn("Couldn't reach Immich", snap['summary'][0]['text'])


class WatcherStatusTests(unittest.TestCase):
    def make(self, events, results):
        self.script = Script(events)
        self.st = status.Status(clock=lambda: self.script.now + 1e9)
        results = list(results)
        return watch.Watcher(CAMERA, lambda: results.pop(0) if results else True, lambda: None,
                             self.script.recv, clock=self.script.clock, sleep=self.script.sleep,
                             log=lambda m: None, status=self.st)

    def test_byebye_and_alive_set_presence(self):
        w = self.make([(1, p) for p in wake(54934)[:3]], [])
        w.poll()
        self.assertEqual(self.st.snapshot()['camera']['state'], 'asleep')
        self.assertEqual(self.st.snapshot()['camera']['last_seen'], self.script.now + 1e9)
        self.assertIsNone(self.st.snapshot()['camera']['last_alive'])
        self.assertEqual(self.st.snapshot()['camera']['last_byebye'], self.script.now + 1e9)
        w.recv = Script([(0, p) for p in wake(54934)[3:]]).recv
        w.poll()          # the first alive after a byebye is a wake: connecting from the start
        cam = self.st.snapshot()['camera']
        self.assertEqual(cam['state'], 'connecting')
        self.assertEqual(cam['last_wake'], cam['last_alive'])
        self.assertEqual(cam['last_alive'], self.script.now + 1e9 - watch.SETTLE)   # before the settle pause

    def test_cooldown_shows_next_attempt(self):
        seen = []
        w = self.make([(1, p) for p in wake(54934)], [False, True])
        real_sleep = w.sleep

        def sleep(seconds):
            seen.append(dict(self.st.snapshot()['camera']))
            real_sleep(seconds)
        w.sleep = sleep
        with self.assertRaises(Exception):
            w.run(startup_attempt=False)
        self.assertEqual([e['text'] for e in self.st.snapshot()['summary']], ['Camera is on'])
        cooling = [c for c in seen if c['state'] == 'cooldown']
        self.assertTrue(cooling)
        self.assertIsNotNone(cooling[0]['next_attempt'])
        self.assertIsNone(self.st.snapshot()['camera']['next_attempt'])

    def test_missed_wake_is_reported_but_failed_startup_attempt_is_not(self):
        w = self.make([(1, p) for p in wake(54934)], [False] * (watch.ATTEMPTS + 1))
        w.handle_wake(1)                                    # startup: camera simply off
        self.assertEqual(self.st.snapshot()['camera']['state'], 'unknown')
        self.assertEqual(self.st.snapshot()['summary'], [])
        with self.assertRaises(Exception):
            w.run(startup_attempt=False)
        snap = self.st.snapshot()
        self.assertEqual(snap['camera']['state'], 'missed')
        self.assertIn("Couldn't connect to the camera", snap['summary'][0]['text'])


class UploadSummaryTests(CameraTestCase):
    def test_successful_upload_reports_backed_up_count(self):
        from fake_immich import KEY, FakeImmich
        st = status.Status()
        self.run_sync(FakeCamera(sample_objects()), status=st)
        key = self.data / 'immich-api-key'
        key.write_text(KEY + '\n')
        key.chmod(0o600)
        with FakeImmich() as server, unittest.mock.patch('sys.stdout'):
            args = argparse.Namespace(**vars(self.args()), status=st, immich_url=server.url,
                                      immich_key_file=key, immich_allow_http=True,
                                      immich_check=False, immich_day_albums=False)
            self.assertTrue(eos_sync.upload_pass(args))
            self.assertTrue(eos_sync.upload_pass(args))     # nothing left: no new entry
        snap = st.snapshot()
        texts = [e['text'] for e in snap['summary']]
        self.assertEqual(texts[0], '3 files backed up to Immich')
        self.assertEqual(texts.count('3 files backed up to Immich'), 1)
        self.assertEqual(snap['immich']['state'], 'ok')
        self.assertEqual(snap['local']['upload_pending'], 0)


if __name__ == '__main__':
    unittest.main()
