"""Simulated-peer tests for the hardware-tested eos_sync.py baseline.

These run against tests/fake_camera.py only; they are not hardware results.
"""
import argparse
import contextlib
import errno
import hashlib
import sqlite3
import io
import json
import os
import shutil
import signal
import socket
import struct
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import eos_sync  # noqa: E402
from fake_camera import (FMT_CR2, FMT_DIR, FMT_UNDEFINED, READ_ONLY_OPS,  # noqa: E402
                         FakeCamera, Obj, object_info)

# Placeholder identity: not a real pairing.
TEST_GUID = '00112233-4455-6677-8899-aabbccddeeff'
TEST_NAME = 'EOS-Test'
STORAGE = 0x00020001


def sample_objects():
    return {
        0x10: Obj('', fmt=FMT_DIR, parent=0),
        0x11: Obj('IMG_0001.JPG', os.urandom(1000)),
        0x12: Obj('IMG_0001.CR2', os.urandom(150_000), fmt=FMT_CR2),
        0x13: Obj('MVI_0002.MP4', os.urandom(300_001), fmt=FMT_UNDEFINED, date='20261202T080000'),
        0x14: Obj('NOTES.TXT', b'not media', fmt=FMT_UNDEFINED),
    }


class CameraTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.output = Path(tmp.name) / 'out'
        self.data = Path(tmp.name) / 'data'

    def args(self, **overrides):
        values = dict(ip='127.0.0.1', guid=TEST_GUID, name=TEST_NAME, output=self.output,
                      data_dir=self.data, limit=0, file=None, list=False, min_free_gb=0,
                      photo_format='both', backlog='download')
        values.update(overrides)
        return argparse.Namespace(**values)

    def run_sync(self, fake, **overrides):
        """Run sync() against the fake, redirecting port 15740 to it."""
        real = socket.create_connection

        def connect(address, *a, **kw):
            self.assertEqual(address, ('127.0.0.1', 15740))
            return real(('127.0.0.1', fake.port), *a, **kw)

        out = io.StringIO()
        with fake, mock.patch.object(eos_sync.socket, 'create_connection', connect), \
                contextlib.redirect_stdout(out):
            try:
                eos_sync.sync(self.args(**overrides))
            finally:
                self.stdout = out.getvalue()
        self.assertIsNone(fake.error)
        return out.getvalue()

    def assert_read_only(self, fake):
        self.assertLessEqual(set(fake.opcodes), READ_ONLY_OPS)

    def catalog_rows(self):
        db = sqlite3.connect(str(self.data / 'state.sqlite3'))
        db.row_factory = sqlite3.Row
        try:
            return {r['filename']: dict(r) for r in db.execute('SELECT * FROM assets')}
        finally:
            db.close()

    def files(self):
        if not self.output.exists():
            return {}
        return {p.relative_to(self.output).as_posix(): p.read_bytes()
                for p in self.output.rglob('*') if p.is_file()}


class WireFormatTests(CameraTestCase):
    def test_handshake_and_open_session_bytes_are_unchanged(self):
        fake = FakeCamera({})
        self.run_sync(fake, list=True)
        # InitCommandRequest: GUID as .NET bytes_le, UTF-16LE name + NUL, version 1.0
        self.assertEqual(fake.init_command, bytes.fromhex(
            '2e000000' '01000000'
            '33221100' '5544' '7766' '8899aabbccddeeff'
            + 'EOS-Test\0'.encode('utf-16le').hex() +
            '00000100'))
        # InitEventRequest echoes the connection id from InitCommandAck
        self.assertEqual(fake.init_event, bytes.fromhex('0c000000' '03000000' '07000000'))
        # OpenSession: data phase 1, opcode 0x1002, tx 0, session id 1
        self.assertEqual(fake.raw_ops[0], bytes.fromhex(
            '16000000' '06000000' '01000000' '0210' '00000000' '01000000'))

    def test_operation_sequence_and_transaction_ids(self):
        fake = FakeCamera(sample_objects())
        self.run_sync(fake, list=True)
        self.assertEqual(fake.ops[0], (0x1002, 0, (1,)))
        self.assertEqual(fake.ops[1], (0x1001, 1, ()))                # optional details
        self.assertEqual(fake.ops[2], (0x1004, 2, ()))
        self.assertEqual(fake.ops[3], (0x1005, 3, (STORAGE,)))
        self.assertEqual(fake.ops[4], (0x1004, 4, ()))
        self.assertEqual(fake.ops[5], (0x1007, 5, (STORAGE, 0, 0)))  # unfiltered
        self.assertEqual([tx for _, tx, _ in fake.ops], list(range(len(fake.ops))))
        self.assertEqual(fake.opcodes[-1], 0x1003)
        self.assert_read_only(fake)

    def test_probe_request_is_answered(self):
        fake = FakeCamera(sample_objects(), faults={(0x1004, None): 'probe'})
        self.run_sync(fake, list=True)
        self.assertEqual(set(fake.probe_replies), {14})

    def test_init_fail_is_reported(self):
        fake = FakeCamera({}, reject=True)
        with self.assertRaisesRegex(ConnectionError, 'packet 5, 01000000'):
            self.run_sync(fake)
        self.assertEqual(fake.ops, [])


class DownloadTests(CameraTestCase):
    def test_list_mode_writes_nothing(self):
        fake = FakeCamera(sample_objects())
        out = self.run_sync(fake, list=True)
        self.assertIn('IMG_0001.CR2  150,000 bytes  20261201T101500', out)
        self.assertNotIn('NOTES.TXT', out)
        self.assertNotIn(0x1009, fake.opcodes)
        self.assertFalse(self.output.exists())

    def test_download_saves_exact_originals_and_closes_session(self):
        objects = sample_objects()
        fake = FakeCamera(objects)
        self.run_sync(fake)
        folder = f'{STORAGE:08x}-90000001'
        self.assertEqual(self.files(), {
            f'{folder}/20261201/IMG_0001.JPG': objects[0x11].data,
            f'{folder}/20261201/IMG_0001.CR2': objects[0x12].data,
            f'{folder}/20261202/MVI_0002.MP4': objects[0x13].data,
        })
        self.assertEqual(fake.opcodes[-1], 0x1003)
        self.assert_read_only(fake)

    def test_second_run_skips_existing_files(self):
        objects = sample_objects()
        self.run_sync(FakeCamera(objects))
        fake = FakeCamera(objects)
        out = self.run_sync(fake)
        self.assertNotIn(0x1009, fake.opcodes)
        self.assertIn('0 downloaded, 3 already present', out)

    def test_file_option_downloads_only_that_file(self):
        fake = FakeCamera(sample_objects())
        self.run_sync(fake, file='mvi_0002.mp4')
        self.assertEqual(list(self.files()), [f'{STORAGE:08x}-90000001/20261202/MVI_0002.MP4'])
        self.assertEqual(fake.opcodes.count(0x1009), 1)

    def test_photo_format_selects_jpeg_or_raw_and_keeps_videos(self):
        for choice, photo in (('jpeg', 'IMG_0001.JPG'), ('raw', 'IMG_0001.CR2')):
            with self.subTest(choice=choice):
                shutil.rmtree(self.output, ignore_errors=True)
                shutil.rmtree(self.data, ignore_errors=True)
                fake = FakeCamera(sample_objects())
                self.run_sync(fake, photo_format=choice)
                self.assertEqual(sorted(Path(f).name for f in self.files()),
                                 sorted([photo, 'MVI_0002.MP4']))
                self.assertEqual(fake.opcodes.count(0x1009), 2)
                self.assert_read_only(fake)

    def test_photo_format_does_not_block_an_explicit_file(self):
        fake = FakeCamera(sample_objects())
        self.run_sync(fake, photo_format='jpeg', file='IMG_0001.CR2')
        self.assertEqual([Path(f).name for f in self.files()], ['IMG_0001.CR2'])

    def test_limit_inspects_highest_handles_first(self):
        fake = FakeCamera(sample_objects())
        self.run_sync(fake, list=True, limit=2)
        info = [params[0] for op, _, params in fake.ops if op == 0x1008]
        self.assertEqual(info, [0x14, 0x13])

    def test_missing_file_reports_not_found(self):
        out = self.run_sync(FakeCamera(sample_objects()), file='NOPE.JPG')
        self.assertIn('Requested file not found', out)
        self.assertEqual(self.files(), {})


class FailureTests(CameraTestCase):
    def assert_failed_safely(self, fake, part_name='IMG_0001.CR2'):
        files = self.files()
        names = {Path(p).name for p in files}
        self.assertNotIn(part_name, names, 'incomplete file was published')
        self.assertIn(part_name + '.part', names, 'partial download not retained')
        self.assertNotIn(0x1003, fake.opcodes)
        self.assert_read_only(fake)
        row = self.catalog_rows()[part_name]
        self.assertEqual(row['state'], 'failed')
        self.assertTrue(row['error'])

    def test_short_transfer_keeps_part_file(self):
        fake = FakeCamera(sample_objects(), faults={(0x1009, 0x12): 'short'})
        with self.assertRaisesRegex(ValueError, 'Data length mismatch'):
            self.run_sync(fake)
        self.assert_failed_safely(fake)

    def test_metadata_size_mismatch_keeps_part_file(self):
        objects = sample_objects()
        objects[0x12].info_size += 1
        fake = FakeCamera(objects)
        with self.assertRaisesRegex(ValueError, 'File size mismatch'):
            self.run_sync(fake)
        self.assert_failed_safely(fake)

    def test_connection_drop_mid_transfer_keeps_part_file(self):
        fake = FakeCamera(sample_objects(), faults={(0x1009, 0x12): 'drop'})
        with self.assertRaisesRegex(ConnectionError, 'closed the connection'):
            self.run_sync(fake)
        self.assert_failed_safely(fake)

    def test_camera_out_of_range_mid_transfer_times_out_and_resumes_next_session(self):
        objects = sample_objects()
        fake = FakeCamera(objects, faults={(0x1009, 0x12): 'stall'})
        with mock.patch.object(eos_sync, 'IO_TIMEOUT', 1), self.assertRaises(socket.timeout):
            self.run_sync(fake)
        self.assert_failed_safely(fake)
        out = self.run_sync(FakeCamera(objects))   # back in range
        self.assertEqual(self.catalog_rows()['IMG_0001.CR2']['state'], 'staged')
        self.assertEqual(self.files()[f'{STORAGE:08x}-90000001/20261201/IMG_0001.CR2'],
                         objects[0x12].data)
        self.assertEqual(list(self.output.rglob('*.part')), [])
        self.assertIn('2 downloaded, 1 already present', out)   # the CR2 and the JPEG not reached before

    def test_data_transaction_mismatch_is_rejected(self):
        fake = FakeCamera(sample_objects(), faults={(0x1009, 0x12): 'bad_tx'})
        with self.assertRaisesRegex(ValueError, 'Data transaction mismatch'):
            self.run_sync(fake)
        self.assertNotIn('IMG_0001.CR2', {Path(p).name for p in self.files()})

    def test_error_response_is_raised(self):
        fake = FakeCamera(sample_objects(), faults={(0x1008, 0x12): 'error'})
        with self.assertRaisesRegex(RuntimeError, r'PTP 0x1008: response 0x2002'):
            self.run_sync(fake)

    def test_different_existing_file_is_kept_and_original_saved_beside_it(self):
        objects = sample_objects()
        target = self.output / f'{STORAGE:08x}-90000001' / '20261201' / 'IMG_0001.CR2'
        target.parent.mkdir(parents=True)
        target.write_bytes(b'different')
        out = self.run_sync(FakeCamera(objects))
        self.assertEqual(target.read_bytes(), b'different')
        digest = hashlib.sha256(objects[0x12].data).hexdigest()
        saved = target.with_name(f'IMG_0001~{digest[:8]}.CR2')
        self.assertEqual(saved.read_bytes(), objects[0x12].data)
        self.assertIn('WARNING: a different file already exists', out)
        self.assertEqual(self.catalog_rows()['IMG_0001.CR2']['path'], str(saved.resolve()))

    def test_unsafe_filename_is_rejected(self):
        for name in ('../X.JPG', 'sub/X.JPG', 'A\\B.JPG'):
            with self.subTest(name=name):
                objects = {0x11: Obj(name, b'x')}
                fake = FakeCamera(objects)
                with self.assertRaises(ValueError):
                    self.run_sync(fake)
                self.assertNotIn(0x1009, fake.opcodes)


class StagingTests(CameraTestCase):
    def test_catalog_records_staged_originals_with_sha256(self):
        objects = sample_objects()
        self.run_sync(FakeCamera(objects))
        rows = self.catalog_rows()
        self.assertEqual(set(rows), {'IMG_0001.JPG', 'IMG_0001.CR2', 'MVI_0002.MP4'})
        for handle in (0x11, 0x12, 0x13):
            obj = objects[handle]
            row = rows[obj.name]
            self.assertEqual(row['state'], 'staged')
            self.assertEqual(row['sha256'], hashlib.sha256(obj.data).hexdigest())
            self.assertEqual(Path(row['path']).read_bytes(), obj.data)
            self.assertEqual((row['storage_id'], row['size'], row['capture_date']),
                             (STORAGE, len(obj.data), obj.date))
        self.assertFalse(list(self.output.rglob('*.part')))

    def test_list_mode_creates_no_state(self):
        self.run_sync(FakeCamera(sample_objects()), list=True)
        self.assertFalse(self.data.exists())

    def test_failed_download_is_retried_on_next_run(self):
        objects = sample_objects()
        with self.assertRaises(ConnectionError):
            self.run_sync(FakeCamera(objects, faults={(0x1009, 0x12): 'drop'}))
        out = self.run_sync(FakeCamera(objects))
        self.assertIn('2 downloaded, 1 already present', out)  # MP4 kept from run 1
        self.assertEqual(self.catalog_rows()['IMG_0001.CR2']['state'], 'staged')
        self.assertFalse(list(self.output.rglob('*.part')))

    def test_identical_file_without_record_is_adopted_not_overwritten(self):
        """Covers a crash after publishing but before the catalog update."""
        objects = sample_objects()
        target = self.output / f'{STORAGE:08x}-90000001' / '20261201' / 'IMG_0001.CR2'
        target.parent.mkdir(parents=True)
        target.write_bytes(objects[0x12].data)
        mtime = target.stat().st_mtime_ns
        out = self.run_sync(FakeCamera(objects))
        self.assertIn('Already present (identical content)', out)
        self.assertEqual(target.stat().st_mtime_ns, mtime)
        self.assertEqual(self.catalog_rows()['IMG_0001.CR2']['state'], 'staged')
        self.assertEqual(len(self.files()), 3)

    def test_recorded_file_is_not_downloaded_again_even_if_moved(self):
        objects = sample_objects()
        self.run_sync(FakeCamera(objects))
        for path in list(self.output.rglob('*')):
            if path.is_file():
                path.unlink()
        fake = FakeCamera(objects)
        out = self.run_sync(fake)
        self.assertNotIn(0x1009, fake.opcodes)
        self.assertIn('0 downloaded, 3 already present', out)

    def test_changed_object_with_same_name_is_a_new_asset(self):
        objects = sample_objects()
        self.run_sync(FakeCamera(objects))
        objects[0x11] = Obj('IMG_0001.JPG', os.urandom(1200), date='20261201T101500')
        out = self.run_sync(FakeCamera(objects))
        self.assertIn('1 downloaded, 2 already present', out)
        folder = self.output / f'{STORAGE:08x}-90000001' / '20261201'
        self.assertEqual(len(list(folder.glob('IMG_0001*.JPG'))), 2)

    def test_filesystem_without_hard_links_still_publishes(self):
        objects = sample_objects()
        with mock.patch.object(eos_sync.os, 'link', side_effect=OSError(errno.EPERM, 'no links')):
            self.run_sync(FakeCamera(objects))
        self.assertEqual(sorted(self.files().values()),
                         sorted(objects[h].data for h in (0x11, 0x12, 0x13)))
        self.assertFalse(list(self.output.rglob('*.part')))

    def test_low_disk_space_stops_cleanly_before_downloading(self):
        fake = FakeCamera(sample_objects())
        usage = shutil.disk_usage(tempfile.gettempdir())._replace(free=10_000)
        with mock.patch.object(eos_sync.shutil, 'disk_usage', return_value=usage), \
                self.assertRaisesRegex(OSError, 'Stopped downloading'):
            self.run_sync(fake, min_free_gb=0)
        self.assertNotIn(0x1009, fake.opcodes)
        self.assertEqual(fake.opcodes[-1], 0x1003)  # session still closed gracefully
        self.assertEqual(self.files(), {})

    def test_min_free_margin_is_applied(self):
        fake = FakeCamera(sample_objects())
        usage = shutil.disk_usage(tempfile.gettempdir())._replace(free=3 * 1024 ** 3)
        with mock.patch.object(eos_sync.shutil, 'disk_usage', return_value=usage), \
                self.assertRaisesRegex(OSError, 'less than 3 GiB'):
            self.run_sync(fake, min_free_gb=3)
        self.assertNotIn(0x1009, fake.opcodes)


def many_objects(count=30, first=0x100):
    """`count` JPEGs with distinct names, small data and handles counting up from `first`."""
    return {first + i: Obj(f'IMG_{1000 + i:04d}.JPG', os.urandom(200 + i),
                           date=f'20261210T10{i // 60:02d}{i % 60:02d}')
            for i in range(count)}


class IncrementalScanTests(CameraTestCase):
    """Later sessions use the handle cache; the cache is checked, never trusted blindly."""

    def info_handles(self, fake):
        return [params[0] for op, _, params in fake.ops if op == 0x1008]

    def meta(self, key):
        db = sqlite3.connect(str(self.data / 'state.sqlite3'))
        try:
            row = db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
            return row[0] if row else None
        finally:
            db.close()

    def set_meta(self, key, value):
        db = sqlite3.connect(str(self.data / 'state.sqlite3'))
        with db:
            db.execute('UPDATE meta SET value=? WHERE key=?', (value, key))
        db.close()

    def test_second_session_only_spot_checks_known_handles(self):
        objects = many_objects()
        fake = FakeCamera(objects)
        self.run_sync(fake)
        self.assertEqual(len(self.info_handles(fake)), 30)
        self.assertIsNotNone(self.meta('full_scan'))
        fake = FakeCamera(objects)
        out = self.run_sync(fake)
        checked = self.info_handles(fake)
        self.assertEqual(checked[:8], sorted(objects, reverse=True)[:8])  # newest always checked
        self.assertEqual(len(checked), 16)
        self.assertEqual(len(set(checked)), 16)
        self.assertNotIn(0x1009, fake.opcodes)
        self.assertIn('30 objects (16 inspected, 14 known from earlier sessions)', out)
        self.assert_read_only(fake)

    def test_new_shot_is_inspected_and_downloaded(self):
        objects = many_objects()
        self.run_sync(FakeCamera(objects))
        objects[0x200] = Obj('IMG_2000.JPG', os.urandom(500), date='20261215T090000')
        fake = FakeCamera(objects)
        out = self.run_sync(fake)
        self.assertIn(0x200, self.info_handles(fake))
        self.assertEqual([p[0] for op, _, p in fake.ops if op == 0x1009], [0x200])
        self.assertIn('1 downloaded, 30 already present', out)

    def test_changed_newest_handle_drops_the_cache(self):
        objects = many_objects()
        self.run_sync(FakeCamera(objects))
        top = max(objects)
        objects[top] = Obj('IMG_9999.JPG', os.urandom(400), date='20261215T090000')  # reused handle
        fake = FakeCamera(objects)
        out = self.run_sync(fake)
        self.assertIn(f'Handle 0x{top:08X} now describes a different object', out)
        self.assertEqual(sorted(set(self.info_handles(fake))), sorted(objects))  # everything inspected
        self.assertEqual([p[0] for op, _, p in fake.ops if op == 0x1009], [top])
        self.assertIsNone(self.meta('full_scan'))  # next session inspects everything again
        fake = FakeCamera(objects)
        self.run_sync(fake)
        self.assertEqual(len(self.info_handles(fake)), 30)
        self.assertIsNotNone(self.meta('full_scan'))

    def test_download_never_relies_on_cached_metadata(self):
        objects = many_objects(20)
        objects.update({0x50 + i: Obj(f'IMG_{1000 + i:04d}.CR2', os.urandom(300), fmt=FMT_CR2,
                                       date=f'20261210T1000{i:02d}') for i in range(4)})
        self.run_sync(FakeCamera(objects), photo_format='jpeg')   # CR2s cached, not downloaded
        objects[0x50] = Obj('IMG_7777.CR2', os.urandom(333), fmt=FMT_CR2, date='20261215T090000')
        fake = FakeCamera(objects)
        with mock.patch.object(eos_sync.random, 'sample', lambda seq, k: []):
            out = self.run_sync(fake, limit=0, photo_format='both')
        # The CR2s are old (low handles) and not spot-checked: each download must still be
        # preceded by a fresh inspection, which also notices that 0x50 changed.
        ops = [(op, p[0]) for op, _, p in fake.ops if op in (0x1008, 0x1009)]
        for i, (op, handle) in enumerate(ops):
            if op == 0x1009:
                self.assertEqual(ops[i - 1], (0x1008, handle))
        self.assertIn('Handle 0x00000050 now describes a different object', out)
        self.assertIn('IMG_7777.CR2', self.catalog_rows())
        self.assertIn('4 downloaded', out)

    def test_changed_unchecked_handle_is_caught_before_download(self):
        objects = many_objects(20)
        self.run_sync(FakeCamera(objects), photo_format='raw')    # JPEGs cached, not downloaded
        low = min(objects)
        objects[low] = Obj('IMG_8888.JPG', os.urandom(444), date='20261215T090000')
        fake = FakeCamera(objects)
        with mock.patch.object(eos_sync.random, 'sample', lambda seq, k: []):
            out = self.run_sync(fake)
        self.assertIn(f'Handle 0x{low:08X} now describes a different object', out)
        rows = self.catalog_rows()
        self.assertEqual(rows['IMG_8888.JPG']['state'], 'staged')
        self.assertNotIn(Path(rows['IMG_8888.JPG']['path']).name, ['IMG_1000.JPG'])
        self.assertIsNone(self.meta('full_scan'))

    def test_full_scan_after_a_week(self):
        objects = many_objects()
        self.run_sync(FakeCamera(objects))
        self.set_meta('full_scan', str(eos_sync.time.time() - 8 * 86400))
        fake = FakeCamera(objects)
        self.run_sync(fake)
        self.assertEqual(len(self.info_handles(fake)), 30)

    def test_removed_handles_leave_the_cache(self):
        objects = many_objects()
        self.run_sync(FakeCamera(objects))
        del objects[min(objects)]
        self.run_sync(FakeCamera(objects))
        db = sqlite3.connect(str(self.data / 'state.sqlite3'))
        try:
            cached = {r[0] for r in db.execute('SELECT handle FROM handles')}
        finally:
            db.close()
        self.assertEqual(cached, set(objects))

    def test_swapped_card_is_inspected_in_full(self):
        self.run_sync(FakeCamera(many_objects(30)))
        other = {0x100 + i: Obj(f'IMG_{5000 + i:04d}.JPG', os.urandom(300 + i),
                                date=f'20250101T0800{i:02d}') for i in range(5)}  # reuses handles
        fake = FakeCamera(other)
        with mock.patch.object(eos_sync.random, 'sample', lambda seq, k: []):
            out = self.run_sync(fake)
        self.assertIn('card changed or files deleted', out)
        self.assertEqual(sorted(self.info_handles(fake)), sorted(other))
        self.assertIn('5 downloaded', out)

    def test_deleted_file_triggers_full_inspection_without_downloads(self):
        objects = many_objects(30)
        self.run_sync(FakeCamera(objects))
        del objects[0x105]
        fake = FakeCamera(objects)
        out = self.run_sync(fake)
        self.assertIn('card changed or files deleted', out)
        self.assertEqual(len(self.info_handles(fake)), 29)
        self.assertNotIn(0x1009, fake.opcodes)
        fake = FakeCamera(objects)
        self.run_sync(fake)
        self.assertEqual(len(self.info_handles(fake)), 16)   # cache trusted again

    def test_limited_run_does_not_count_as_full_scan(self):
        self.run_sync(FakeCamera(many_objects()), limit=5)
        self.assertIsNone(self.meta('full_scan'))


class BacklogTests(CameraTestCase):
    """First-run policy: what happens to media already on the card."""

    def test_whole_card_run_needs_a_choice_and_contacts_no_camera(self):
        with mock.patch.object(eos_sync.Camera, 'connect', side_effect=AssertionError('connected')), \
                self.assertRaisesRegex(ValueError, '--backlog skip'):
            eos_sync.sync(self.args(backlog=None))

    def test_list_file_and_limit_runs_need_no_choice(self):
        self.run_sync(FakeCamera(sample_objects()), backlog=None, list=True)
        self.run_sync(FakeCamera(sample_objects()), backlog=None, file='IMG_0001.JPG')
        self.run_sync(FakeCamera(sample_objects()), backlog=None, limit=2)

    def test_skip_records_existing_media_and_downloads_only_newer_shots(self):
        objects = many_objects(10)
        fake = FakeCamera(objects)
        out = self.run_sync(fake, backlog='skip')
        self.assertNotIn(0x1009, fake.opcodes)
        self.assertIn('10 already on the card at setup (not downloaded)', out)
        self.assertEqual({r['state'] for r in self.catalog_rows().values()}, {'skipped'})
        self.assertEqual(self.files(), {})
        objects[0x300] = Obj('IMG_3000.JPG', os.urandom(600), date='20261215T090000')
        fake = FakeCamera(objects)
        out = self.run_sync(fake, backlog=None)   # the choice is remembered
        self.assertEqual([p[0] for op, _, p in fake.ops if op == 0x1009], [0x300])
        self.assertEqual([Path(f).name for f in self.files()], ['IMG_3000.JPG'])
        self.assertIn('1 downloaded', out)

    def test_download_later_fetches_what_was_skipped(self):
        objects = many_objects(10)
        self.run_sync(FakeCamera(objects), backlog='skip')
        out = self.run_sync(FakeCamera(objects), backlog='download')
        self.assertIn('10 downloaded', out)
        self.assertEqual({r['state'] for r in self.catalog_rows().values()}, {'staged'})

    def test_skip_keeps_already_downloaded_originals(self):
        objects = many_objects(10)
        self.run_sync(FakeCamera(objects), limit=3, backlog=None)
        self.run_sync(FakeCamera(objects), backlog='skip')
        states = sorted(r['state'] for r in self.catalog_rows().values())
        self.assertEqual(states, ['skipped'] * 7 + ['staged'] * 3)

    def test_interrupted_baseline_is_not_marked_complete(self):
        objects = many_objects(10)
        self.run_sync(FakeCamera(objects), backlog='skip', limit=4)
        with mock.patch.object(eos_sync.Camera, 'connect', side_effect=AssertionError('connected')), \
                self.assertRaises(ValueError):
            eos_sync.sync(self.args(backlog=None))


class ParserTests(unittest.TestCase):
    def test_uints(self):
        self.assertEqual(eos_sync.uints(struct.pack('<III', 2, 5, 6)), (5, 6))
        with self.assertRaises(ValueError):
            eos_sync.uints(struct.pack('<II', 2, 5))

    def test_ptp_string(self):
        data = b'\x03' + 'AB\0'.encode('utf-16le')
        self.assertEqual(eos_sync.ptp_string(data, 0), ('AB', 7))
        self.assertEqual(eos_sync.ptp_string(b'\x00', 0), ('', 1))
        with self.assertRaises(ValueError):
            eos_sync.ptp_string(b'\x05AB', 0)

    def test_metadata(self):
        info = object_info(STORAGE, FMT_CR2, 123456, 0x90000002, 'IMG_9999.CR2', '20261231T235959')
        self.assertEqual(eos_sync.metadata(info),
                         ('IMG_9999.CR2', 123456, 0x90000002, '20261231T235959'))


class IdentityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name) / 'data'
        self.path = self.data / 'identity.json'

    def load(self, *args):
        with contextlib.redirect_stdout(io.StringIO()):
            return eos_sync.load_identity(self.data, *args)

    def test_first_run_creates_random_identity(self):
        guid, name = self.load()
        self.assertEqual(str(uuid.UUID(guid)), guid)
        self.assertEqual(name, 'EOS-Immich')
        self.assertEqual(json.loads(self.path.read_text()), {'guid': guid, 'name': name})
        self.assertEqual([p.name for p in self.data.iterdir()], ['identity.json'])  # no temp left
        if os.name == 'posix':
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_first_run_saves_existing_pairing(self):
        self.assertEqual(self.load(TEST_GUID.upper(), 'EOS-Old'), (TEST_GUID, 'EOS-Old'))
        self.assertEqual(self.load(), (TEST_GUID, 'EOS-Old'))

    def test_later_runs_reuse_saved_identity(self):
        first = self.load()
        self.assertEqual(self.load(), first)
        self.assertEqual(self.load(first[0], first[1]), first)  # matching override is fine

    def test_conflicting_override_is_refused_and_file_kept(self):
        self.load(TEST_GUID, 'EOS-Old')
        before = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, '--guid differs'):
            self.load('ffffffff-4455-6677-8899-aabbccddeeff')
        with self.assertRaisesRegex(ValueError, '--name differs'):
            self.load(None, 'Other')
        self.assertEqual(self.path.read_bytes(), before)

    def test_invalid_input_creates_nothing(self):
        for guid, name in (('not-a-guid', None), (None, ''), (None, 'a\0b')):
            with self.subTest(guid=guid, name=name), self.assertRaises(ValueError):
                self.load(guid, name)
        self.assertFalse(self.path.exists())

    def test_corrupt_identity_file_is_reported_not_replaced(self):
        self.data.mkdir()
        for content in ('{', '[]', '{"guid": "x", "name": "n"}', '{"name": "n"}',
                        '{"guid": "%s", "name": ""}' % TEST_GUID):
            with self.subTest(content=content):
                self.path.write_text(content)
                with self.assertRaises(ValueError):
                    self.load()
                self.assertEqual(self.path.read_text(), content)


class CliTests(CameraTestCase):
    def run_main(self, fake, *argv):
        real = socket.create_connection

        def connect(address, *a, **kw):
            return real(('127.0.0.1', fake.port), *a, **kw)

        out = io.StringIO()
        with fake, mock.patch.object(eos_sync.socket, 'create_connection', connect), \
                mock.patch.object(sys, 'argv', ['eos_sync.py', *argv]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                eos_sync.main()
            except SystemExit as exc:
                return exc.code, out.getvalue()
        return 0, out.getvalue()

    def announcements(self, *packets):
        """Patch the SSDP listener: deliver packets in order, then time out."""
        queue = list(packets)
        listener = mock.Mock()
        return (mock.patch.object(eos_sync.watch, 'open_listener', return_value=listener),
                mock.patch.object(eos_sync.watch, 'receiver',
                                  return_value=lambda timeout: queue.pop(0) if queue else None),
                mock.patch.object(eos_sync.watch, 'SETTLE', 0))

    def test_without_ip_the_camera_is_found_from_its_announcement_and_remembered(self):
        from test_watch import CANON_NT, UUID, notify
        data = self.output.parent / 'data'
        fake = FakeCamera({})
        packets = [(notify('ssdp:alive', nt='upnp:rootdevice', uuid='uuid:other-device'), ('192.0.2.50', 1900)),
                   (notify('ssdp:alive', nt=CANON_NT), ('192.0.2.10', 1900))]
        p1, p2, p3 = self.announcements(*packets)
        with p1, p2, p3:
            code, out = self.run_main(fake, '--data-dir', str(data), '--guid', TEST_GUID, '--list')
        self.assertEqual(code, 0, out)
        self.assertIn('Found a Canon camera at 192.0.2.10', out)
        self.assertIsNotNone(fake.init_command)
        saved = json.loads((data / 'camera.json').read_text())
        self.assertEqual(saved, {'ip': '192.0.2.10', 'uuid': UUID[5:]})
        self.assertNotIn(UUID[5:], out)     # the uuid is a hardware identifier: never logged
        self.assertEqual((data / 'camera.json').stat().st_mode & 0o777, 0o600)

    def test_without_ip_no_announcement_fails_with_a_hint(self):
        data = self.output.parent / 'data'
        p1, p2, p3 = self.announcements()
        with p1, p2, p3, mock.patch.object(eos_sync, 'DISCOVER_TIMEOUT', 0.05), \
                mock.patch.object(eos_sync.Camera, 'connect', side_effect=AssertionError('connected')):
            code, out = self.run_main(FakeCamera({}), '--data-dir', str(data), '--guid', TEST_GUID, '--list')
        self.assertEqual(code, 1)
        self.assertIn('no camera announced itself', out)
        self.assertFalse((data / 'camera.json').exists())

    def test_remembered_address_that_fails_is_replaced_by_the_announced_one(self):
        from test_watch import CANON_NT, UUID, notify
        data = self.output.parent / 'data'
        data.mkdir()
        (data / 'camera.json').write_text(json.dumps({'ip': '192.0.2.10', 'uuid': UUID[5:]}))
        fake = FakeCamera({})
        tried = []
        real = socket.create_connection

        def connect(address, *a, **kw):
            tried.append(address[0])
            if address[0] == '192.0.2.10':
                raise ConnectionRefusedError('old address')
            return real(('127.0.0.1', fake.port), *a, **kw)

        p1, p2, p3 = self.announcements((notify('ssdp:alive', nt=CANON_NT), ('192.0.2.77', 1900)))
        out = io.StringIO()
        with fake, p1, p2, p3, mock.patch.object(eos_sync.socket, 'create_connection', connect), \
                mock.patch.object(sys, 'argv', ['eos_sync.py', '--data-dir', str(data), '--guid', TEST_GUID,
                                                '--list']), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            eos_sync.main()
        self.assertEqual(tried[0], '192.0.2.10')
        self.assertEqual(tried[-1], '192.0.2.77')
        self.assertIn('Camera is now at 192.0.2.77', out.getvalue())
        self.assertEqual(json.loads((data / 'camera.json').read_text())['ip'], '192.0.2.77')

    def test_explicit_ip_failure_does_not_wait_for_announcements(self):
        data = self.output.parent / 'data'
        with mock.patch.object(eos_sync.watch, 'open_listener', side_effect=AssertionError('listened')), \
                mock.patch.object(eos_sync.socket, 'create_connection',
                                  side_effect=ConnectionRefusedError('refused')), \
                mock.patch.object(sys, 'argv', ['eos_sync.py', '--ip', '192.0.2.10', '--data-dir', str(data),
                                                '--guid', TEST_GUID, '--list']), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit) as cm:
            eos_sync.main()
        self.assertEqual(cm.exception.code, 1)

    def test_whole_card_run_without_backlog_choice_is_refused_before_contact(self):
        argv = ['eos_sync.py', '--ip', '127.0.0.1', '--data-dir', str(self.data),
                '--guid', TEST_GUID, '--output', str(self.output)]
        err = io.StringIO()
        with mock.patch.object(eos_sync.Camera, 'connect', side_effect=AssertionError('connected')), \
                mock.patch.object(sys, 'argv', argv), contextlib.redirect_stderr(err), \
                self.assertRaises(SystemExit) as cm:
            eos_sync.main()
        self.assertEqual(cm.exception.code, 2)
        self.assertIn('--backlog skip', err.getvalue())

    def test_saved_identity_is_sent_on_every_run(self):
        data = self.output.parent / 'data'
        common = ['--ip', '127.0.0.1', '--data-dir', str(data), '--list']
        fake = FakeCamera({})
        code, out = self.run_main(fake, *common, '--guid', TEST_GUID, '--name', TEST_NAME)
        self.assertEqual(code, 0, out)
        self.assertIn('Saved given client identity', out)
        expected = uuid.UUID(TEST_GUID).bytes_le + (TEST_NAME + '\0').encode('utf-16le')
        self.assertEqual(fake.init_command[8:-4], expected)
        fake = FakeCamera({})
        code, out = self.run_main(fake, *common)  # no identity flags on later runs
        self.assertEqual(code, 0, out)
        self.assertEqual(fake.init_command[8:-4], expected)

    def test_conflicting_guid_fails_before_contacting_camera(self):
        data = self.output.parent / 'data'
        with contextlib.redirect_stdout(io.StringIO()):
            eos_sync.load_identity(data, TEST_GUID, TEST_NAME)
        argv = ['eos_sync.py', '--ip', '127.0.0.1', '--data-dir', str(data),
                '--guid', 'ffffffff-4455-6677-8899-aabbccddeeff', '--list']
        err = io.StringIO()
        with mock.patch.object(eos_sync.socket, 'create_connection',
                               side_effect=AssertionError('camera contacted')) as connect, \
                mock.patch.object(sys, 'argv', argv), contextlib.redirect_stderr(err), \
                self.assertRaises(SystemExit) as cm:
            eos_sync.main()
        self.assertEqual(cm.exception.code, 1)
        self.assertIn('--guid differs', err.getvalue())
        connect.assert_not_called()

    def interrupted_run(self, interrupt):
        real_download = eos_sync.download

        def download(camera, handle, size, path, progress=None):
            path.with_name(path.name + '.part').write_bytes(b'partial')
            interrupt()
            return real_download(camera, handle, size, path, progress)

        fake = FakeCamera(sample_objects())
        with mock.patch.object(eos_sync, 'download', download):
            code, out = self.run_main(fake, '--ip', '127.0.0.1', '--data-dir', str(self.data),
                                      '--guid', TEST_GUID, '--output', str(self.output), '--backlog', 'download')
        self.assertEqual(code, 130, out)
        self.assertIn('Interrupted', out)
        self.assertNotIn('Traceback', out)
        self.assert_read_only(fake)
        published = [p for p in self.output.rglob('*') if p.is_file() and p.suffix != '.part']
        self.assertEqual(published, [])
        self.assertEqual(len(list(self.output.rglob('*.part'))), 1)
        self.assertEqual([(r['state'], r['error']) for r in self.catalog_rows().values()],
                         [('failed', 'interrupted')])
        self.assertIs(signal.getsignal(signal.SIGTERM), self.sigterm_before)

    def test_ctrl_c_before_transfer_is_recorded_as_interrupted(self):
        real_downloading = eos_sync.Catalog.downloading

        def downloading(catalog, key):
            real_downloading(catalog, key)
            raise KeyboardInterrupt

        fake = FakeCamera(sample_objects())
        with mock.patch.object(eos_sync.Catalog, 'downloading', downloading):
            code, out = self.run_main(fake, '--ip', '127.0.0.1', '--data-dir', str(self.data),
                                      '--guid', TEST_GUID, '--output', str(self.output), '--backlog', 'download')
        self.assertEqual(code, 130, out)
        self.assertEqual([(r['state'], r['error']) for r in self.catalog_rows().values()],
                         [('failed', 'interrupted')])

    def test_ctrl_c_stops_cleanly_and_keeps_part_file(self):
        self.sigterm_before = signal.getsignal(signal.SIGTERM)

        def interrupt():
            raise KeyboardInterrupt

        self.interrupted_run(interrupt)

    @unittest.skipUnless(hasattr(signal, 'SIGTERM') and os.name == 'posix', 'POSIX signals')
    def test_sigterm_stops_cleanly_and_keeps_part_file(self):
        self.sigterm_before = signal.getsignal(signal.SIGTERM)
        self.interrupted_run(lambda: os.kill(os.getpid(), signal.SIGTERM))


if __name__ == '__main__':
    unittest.main()
