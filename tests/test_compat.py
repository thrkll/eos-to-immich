"""Compatibility helpers: camera name, Device Busy retry, HEIF, file-type counts,
announced services and the compatibility report. Simulated peers only."""
import contextlib
import io
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import compat  # noqa: E402
import eos_sync  # noqa: E402
import status  # noqa: E402
import watch  # noqa: E402
from fake_camera import FMT_UNDEFINED, FakeCamera, Obj, ptp_name  # noqa: E402
from test_eos_sync import CameraTestCase, sample_objects  # noqa: E402


class CameraNameTests(unittest.TestCase):
    def test_name_is_read_from_init_ack(self):
        body = (7).to_bytes(4, 'little') + bytes(16) + ptp_name('Canon EOS 80D') + (0x10000).to_bytes(4, 'little')
        self.assertEqual(eos_sync.ack_name(body), 'Canon EOS 80D')

    def test_missing_name_is_none(self):
        self.assertIsNone(eos_sync.ack_name(bytes(20)))
        self.assertIsNone(eos_sync.ack_name(bytes(24)))


class SessionTests(CameraTestCase):
    def test_camera_name_and_file_types_are_recorded(self):
        objects = sample_objects()
        objects[0x15] = Obj('IMG_0003.HIF', os.urandom(2000))
        objects[0x16] = Obj('MVI_0004.CRM', os.urandom(500), fmt=FMT_UNDEFINED)
        st = status.Status()
        self.run_sync(FakeCamera(objects), status=st)
        self.assertIn('Connected to Canon EOS Fake (firmware 1.0.0)', self.stdout)
        self.assertIn('Not copied (file type not supported): 1 .crm, 1 .txt', self.stdout)
        self.assertIn('IMG_0003.HIF', ''.join(self.files()))       # HEIF is copied with JPEG
        snap = st.snapshot()
        self.assertEqual(snap['camera']['model'], 'Canon EOS Fake')
        self.assertEqual(snap['card']['capacity'], 64_000_000_000)
        self.assertEqual(snap['card']['free'], 20_000_000_000)
        self.assertEqual(snap['card']['other'], {'.crm': 1, '.txt': 1})
        data = compat.load(self.data)
        self.assertEqual(data['camera_name'], 'FakeEOS')
        self.assertEqual(data['last_session'], 'ok')
        self.assertEqual(data['extensions']['.hif'], 1)
        report = compat.report(self.data)
        self.assertIn('FakeEOS', report)
        self.assertIn('Canon EOS Fake', report)
        self.assertNotIn('FAKESERIAL', report + self.stdout + str(snap) + str(data))
        self.assertNotIn('127.0.0.1', report)
        self.assertNotIn(eos_sync.uuid.UUID(self.args().guid).hex, report.replace('-', ''))

    def test_device_busy_on_open_session_is_retried(self):
        fake = FakeCamera(sample_objects())
        fake.busy = 2
        waits = []
        real_init = eos_sync.Camera.__init__

        def init(camera, *a, **kw):
            real_init(camera, *a, sleep=waits.append)
        with mock.patch.object(eos_sync.Camera, '__init__', init):
            self.run_sync(fake)
        self.assertEqual(waits, [2, 4])
        self.assertEqual([op for op in fake.opcodes if op == 0x1002], [0x1002] * 3)

    def test_device_busy_gives_up_after_bounded_retries(self):
        fake = FakeCamera(sample_objects())
        fake.busy = 10
        waits = []
        real_init = eos_sync.Camera.__init__

        def init(camera, *a, **kw):
            real_init(camera, *a, sleep=waits.append)
        with mock.patch.object(eos_sync.Camera, '__init__', init), \
                self.assertRaisesRegex(RuntimeError, '0x2019'):
            self.run_sync(fake)
        self.assertEqual(waits, list(eos_sync.BUSY_RETRIES))
        self.assertEqual(compat.load(self.data)['last_session'], 'failed')

    def test_camera_without_optional_details_still_syncs(self):
        fake = FakeCamera(sample_objects())
        fake.device = fake.card = None                 # both answer Operation Not Supported
        st = status.Status()
        self.run_sync(fake, status=st)
        self.assertEqual(len(self.files()), 3)
        snap = st.snapshot()
        self.assertEqual(snap['camera']['model'], 'FakeEOS')   # falls back to the connection name
        self.assertIsNone(snap['camera']['firmware'])
        self.assertIsNone(snap['card']['free'])

    def test_card_space_is_not_asked_if_the_camera_does_not_list_it(self):
        fake = FakeCamera(sample_objects())
        fake.device['operations'] = [op for op in fake.device['operations'] if op != 0x1005]
        st = status.Status()
        self.run_sync(fake, status=st)
        self.assertNotIn(0x1005, fake.opcodes)
        self.assertEqual(st.snapshot()['camera']['firmware'], '1.0.0')
        self.assertIsNone(st.snapshot()['card']['free'])

    def test_unknown_card_size_is_left_out(self):
        fake = FakeCamera(sample_objects())
        fake.card = (0xFFFFFFFFFFFFFFFF, 0xFFFFFFFFFFFFFFFF)
        st = status.Status()
        self.run_sync(fake, status=st)
        self.assertIsNone(st.snapshot()['card']['capacity'])

    def test_list_mode_records_nothing(self):
        self.run_sync(FakeCamera(sample_objects()), list=True)
        self.assertFalse(self.data.exists())


def notify(nt, uuid='cam-uuid', nts='ssdp:alive'):
    return (f'NOTIFY * HTTP/1.1\r\nNT: {nt}\r\nNTS: {nts}\r\nUSN: uuid:{uuid}::{nt}\r\n\r\n').encode()


class ServiceTests(unittest.TestCase):
    def test_canon_services_of_our_camera_are_noted_once(self):
        noted = []
        st = status.Status()
        camera = watch.CameraAddress('10.0.0.5', 'cam-uuid')
        packets = [notify('urn:schemas-canon-com:service:ICPO-SmartPhoneEOSSystemService:1'),
                   notify('urn:schemas-canon-com:service:ICPO-CameraConnectedMobileService:1'),
                   notify('urn:schemas-canon-com:service:ICPO-SmartPhoneEOSSystemService:1'),
                   notify('upnp:rootdevice'),
                   notify('urn:schemas-canon-com:service:Other:1', uuid='someone-else')]
        queue = [(p, ('10.0.0.5', 1900)) for p in packets]
        w = watch.Watcher(camera, lambda: True, lambda: True, lambda t: queue.pop(0) if queue else None,
                          clock=lambda: 0.0, sleep=lambda s: None, log=lambda m: None, status=st,
                          on_services=noted.append, settle=0, cooldown=0)
        w.handle_wake = lambda attempts: None
        for _ in packets:
            w.poll(0)
        self.assertEqual(noted, [['ICPO-SmartPhoneEOSSystemService:1'],
                                 ['ICPO-CameraConnectedMobileService:1', 'ICPO-SmartPhoneEOSSystemService:1']])
        self.assertEqual(st.snapshot()['camera']['services'], noted[-1])

    def test_other_service_alone_does_not_adopt_a_camera(self):
        camera = watch.CameraAddress()
        nt = 'urn:schemas-canon-com:service:ICPO-CameraConnectedMobileService:1'
        self.assertFalse(camera.match('10.0.0.5', watch.notify_headers(notify(nt))))


class ReportTests(unittest.TestCase):
    def test_report_without_data_explains(self):
        with mock.patch.object(compat, 'load', return_value={}):
            self.assertIn('No camera session recorded', compat.report('/nonexistent'))

    def test_cli_prints_report(self):
        out = io.StringIO()
        with mock.patch.object(sys, 'argv', ['eos_sync.py', '--compat-report', '--data-dir', '/nonexistent']), \
                contextlib.redirect_stdout(out):
            eos_sync.main()
        self.assertIn('No camera session recorded', out.getvalue())


class ClockTests(unittest.TestCase):
    def test_offset_is_camera_time_minus_utc(self):
        seen = eos_sync.datetime.datetime(2026, 12, 18, 1, 41, 0, tzinfo=eos_sync.datetime.timezone.utc).timestamp()
        self.assertEqual(eos_sync.clock_offset('20261218T015300.0', seen), 720)
        self.assertIsNone(eos_sync.clock_offset('', seen))
        self.assertIsNone(eos_sync.clock_offset(None, seen))


class ConnectClockTests(CameraTestCase):
    """A shot found at connect counts only if the card was fully listed minutes before."""

    def second_session(self, known_ago, ahead_minutes=11):
        import datetime
        objects = sample_objects()
        self.run_sync(FakeCamera(objects))                       # the card is now fully known
        taken = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=30) \
            + datetime.timedelta(minutes=ahead_minutes)
        objects[0x30] = Obj('IMG_0200.JPG', b'x' * 500, date=taken.strftime('%Y%m%dT%H%M%S'))
        st = status.Status()
        self.run_sync(FakeCamera(objects), status=st, card_known_at=eos_sync.time.time() - known_ago)
        return st.snapshot()['camera']['clock_offset']

    def test_shot_that_woke_the_camera_measures_the_clock(self):
        offset = self.second_session(known_ago=90)
        # The shot was taken within the last 90 s; the estimate errs toward zero.
        self.assertGreater(offset, 11 * 60 - 100)
        self.assertLessEqual(offset, 11 * 60 + 5)

    def test_correct_clock_measures_zero(self):
        self.assertEqual(self.second_session(known_ago=90, ahead_minutes=0), 0)

    def test_old_listing_is_not_used(self):
        self.assertIsNone(self.second_session(known_ago=eos_sync.CLOCK_WINDOW + 60))

    def test_wide_window_errs_toward_zero(self):
        import datetime
        utc = datetime.timezone.utc
        at = lambda s: datetime.datetime.strptime(s, '%Y%m%dT%H%M%S').replace(tzinfo=utc).timestamp()
        self.assertEqual(eos_sync.clock_offset('20261218T095600', at('20261218T094329'), at('20261218T094454')), 666)
        self.assertEqual(eos_sync.clock_offset('20261218T094420', at('20261218T094329'), at('20261218T094454')), 0)
        self.assertEqual(eos_sync.clock_offset('20261218T104420', at('20261218T094329'), at('20261218T094454')), 3600)


class RecordingStatus(status.Status):
    """Remembers every waiting count the page could have shown."""

    def __init__(self):
        super().__init__()
        self.waiting = []

    def update(self, section, **fields):
        super().update(section, **fields)
        if section == 'session' and 'queued' in fields:
            snap = self.snapshot()
            self.waiting.append(fields['queued'] + (snap['local'] or {}).get('upload_pending', 0))


class WaitingTests(CameraTestCase):
    def test_new_files_on_the_camera_count_as_waiting_until_copied(self):
        objects = sample_objects()
        self.run_sync(FakeCamera(objects))                 # the card is known; 3 files copied, none uploaded
        for i in range(4):
            objects[0x40 + i] = Obj(f'IMG_05{i:02}.JPG', os.urandom(800))
        st = RecordingStatus()
        eos_sync.refresh_status(self.args(status=st))      # watch mode loads the totals first
        self.run_sync(FakeCamera(objects), status=st)
        # 3 copied earlier and 4 found: 7 waiting all along, whether still on the camera or not.
        self.assertEqual(set(st.waiting), {7})
        self.assertEqual(st.snapshot()['session']['queued'], 0)
        self.assertEqual(st.snapshot()['local']['upload_pending'], 7)

    def test_files_skipped_by_type_are_not_counted(self):
        objects = sample_objects()
        self.run_sync(FakeCamera(objects))
        objects[0x40] = Obj('IMG_0600.JPG', os.urandom(800))
        st = RecordingStatus()
        eos_sync.refresh_status(self.args(status=st))
        self.run_sync(FakeCamera(objects), status=st, include=['raw', 'video'])
        self.assertEqual(max(st.waiting), 3)


class StatsTests(CameraTestCase):
    def test_backed_up_totals_by_type(self):
        from catalog import Catalog
        self.run_sync(FakeCamera(sample_objects()))
        catalog = Catalog(self.data / 'state.sqlite3')
        for row in catalog.pending_uploads():
            catalog.upload_result(row['id'], 'uploaded', 'asset')
        catalog.close()
        args = self.args(status=status.Status())
        eos_sync.refresh_status(args)
        stats = args.status.snapshot()['stats']
        self.assertEqual(stats['files'], 3)
        self.assertEqual(sum(n for _, n in stats['recent']), 3)   # all uploaded just now
        self.assertTrue(all(b % 900 == 0 and b <= time.time() for b, _ in stats['recent']))
        self.assertEqual(stats['kinds'], {'jpeg': 1, 'raw': 1, 'video': 1})
        self.assertEqual(stats['last_capture'], '20261202T080000')


if __name__ == '__main__':
    unittest.main()
