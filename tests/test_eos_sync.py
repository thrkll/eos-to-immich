"""Simulated-peer tests for the hardware-tested eos_sync.py baseline.

These run against tests/fake_camera.py only; they are not hardware results.
"""
import argparse
import contextlib
import io
import os
import socket
import struct
import sys
import tempfile
import unittest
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

    def args(self, **overrides):
        values = dict(ip='127.0.0.1', guid=TEST_GUID, name=TEST_NAME, output=self.output,
                      limit=0, file=None, list=False)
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
        self.assertEqual(fake.ops[1], (0x1004, 1, ()))
        self.assertEqual(fake.ops[2], (0x1007, 2, (STORAGE, 0, 0)))  # unfiltered
        self.assertEqual([tx for _, tx, _ in fake.ops], list(range(len(fake.ops))))
        self.assertEqual(fake.opcodes[-1], 0x1003)
        self.assert_read_only(fake)

    def test_probe_request_is_answered(self):
        fake = FakeCamera(sample_objects(), faults={(0x1004, None): 'probe'})
        self.run_sync(fake, list=True)
        self.assertEqual(fake.probe_replies, [14])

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

    def test_data_transaction_mismatch_is_rejected(self):
        fake = FakeCamera(sample_objects(), faults={(0x1009, 0x12): 'bad_tx'})
        with self.assertRaisesRegex(ValueError, 'Data transaction mismatch'):
            self.run_sync(fake)
        self.assertNotIn('IMG_0001.CR2', {Path(p).name for p in self.files()})

    def test_error_response_is_raised(self):
        fake = FakeCamera(sample_objects(), faults={(0x1008, 0x12): 'error'})
        with self.assertRaisesRegex(RuntimeError, r'PTP 0x1008: response 0x2002'):
            self.run_sync(fake)

    def test_existing_file_with_different_size_is_not_overwritten(self):
        objects = sample_objects()
        target = self.output / f'{STORAGE:08x}-90000001' / '20261201' / 'IMG_0001.CR2'
        target.parent.mkdir(parents=True)
        target.write_bytes(b'different')
        fake = FakeCamera(objects)
        with self.assertRaises(FileExistsError):
            self.run_sync(fake)
        self.assertEqual(target.read_bytes(), b'different')

    def test_unsafe_filename_is_rejected(self):
        for name in ('../X.JPG', 'sub/X.JPG', 'A\\B.JPG'):
            with self.subTest(name=name):
                objects = {0x11: Obj(name, b'x')}
                fake = FakeCamera(objects)
                with self.assertRaises(ValueError):
                    self.run_sync(fake)
                self.assertNotIn(0x1009, fake.opcodes)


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


class CliTests(unittest.TestCase):
    def test_ip_and_guid_are_required(self):
        for argv in (['--guid', TEST_GUID], ['--ip', '127.0.0.1']):
            with self.subTest(argv=argv), mock.patch.object(sys, 'argv', ['eos_sync.py', *argv]), \
                    contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
                eos_sync.main()
            self.assertEqual(cm.exception.code, 2)


if __name__ == '__main__':
    unittest.main()
