"""Simulated tests: keeping the session open after a watch-mode sync (fake camera, fake clock)."""
import os
import sys
import socket
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import eos_sync  # noqa: E402
import status  # noqa: E402
from fake_camera import FMT_CR2, FakeCamera, Obj  # noqa: E402
from test_eos_sync import CameraTestCase, sample_objects  # noqa: E402


class Clock:
    """Fake monotonic clock; sleep() advances it and runs scheduled camera changes."""

    def __init__(self, changes=None):
        self.now = 0.0
        self.changes = dict(changes or {})   # poll number -> callable
        self.polls = 0

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        self.polls += 1
        change = self.changes.pop(self.polls, None)
        if change:
            change()


class FollowTests(CameraTestCase):
    def follow_args(self, clock, **overrides):
        uploads = []
        args = self.args(status=status.Status(), follow=lambda: uploads.append(clock.now),
                         follow_clock=clock.clock, follow_sleep=clock.sleep, **overrides)
        return args, uploads

    def run_follow(self, fake, clock):
        args, uploads = self.follow_args(clock)
        out = self.run_sync(fake, status=args.status, follow=args.follow,
                            follow_clock=clock.clock, follow_sleep=clock.sleep)
        return out, uploads

    def test_new_shots_are_copied_while_the_camera_is_on_then_the_session_closes(self):
        objects = sample_objects()
        fake = FakeCamera(objects)
        new_jpg, new_cr2 = os.urandom(2000), os.urandom(3000)

        def shoot():
            objects[0x20] = Obj('IMG_0003.JPG', new_jpg)
            objects[0x21] = Obj('IMG_0003.CR2', new_cr2, fmt=FMT_CR2)
        clock = Clock({3: shoot})
        out, uploads = self.run_follow(fake, clock)
        self.assert_read_only(fake)
        saved = {p.name: p.read_bytes() for p in self.output.rglob('IMG_0003.*')}
        self.assertEqual(saved, {'IMG_0003.JPG': new_jpg, 'IMG_0003.CR2': new_cr2})
        self.assertEqual(uploads, [0.0, 15.0])                  # after the sync, then right after the shot
        # Closed after 60 quiet seconds counted from the shot, with a clean CloseSession.
        self.assertEqual(clock.now, 15.0 + eos_sync.FOLLOW_QUIET)
        self.assertEqual(fake.opcodes[-1], 0x1003)
        self.assertIn('closing the session so the camera can sleep', out)

    def test_camera_clock_offset_is_measured_from_new_shots(self):
        import datetime
        objects = sample_objects()
        fake = FakeCamera(objects)
        # A shot stamped 12 minutes ahead of UTC now: the camera's clock is about 720 s ahead.
        taken = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=12)

        def shoot():
            objects[0x20] = Obj('IMG_0003.JPG', os.urandom(2000), date=taken.strftime('%Y%m%dT%H%M%S'))
        clock = Clock({2: shoot})
        args, _ = self.follow_args(clock)
        self.run_sync(fake, status=args.status, follow=args.follow,
                      follow_clock=clock.clock, follow_sleep=clock.sleep)
        self.assertAlmostEqual(args.status.snapshot()['camera']['clock_offset'], 720, delta=10)

    def test_shots_found_after_a_long_gap_do_not_set_the_clock_offset(self):
        objects = sample_objects()

        def shoot():
            objects[0x20] = Obj('IMG_0003.JPG', os.urandom(2000))
        clock = Clock({2: shoot})
        args, _ = self.follow_args(clock)
        with mock.patch.object(eos_sync, 'CLOCK_WINDOW', -1):   # every gap counts as too long
            self.run_sync(FakeCamera(objects), status=args.status, follow=args.follow,
                          follow_clock=clock.clock, follow_sleep=clock.sleep)
        self.assertTrue(any(f.name == 'IMG_0003.JPG' for f in self.output.rglob('*.JPG')))
        self.assertIsNone(args.status.snapshot()['camera']['clock_offset'])

    def test_disk_error_while_watching_is_a_failure_not_the_camera_leaving(self):
        import errno
        objects = sample_objects()

        def shoot():
            objects[0x20] = Obj('IMG_0003.JPG', os.urandom(2000))
        clock = Clock({2: shoot})
        real = eos_sync.publish

        def publish(partial, path, sha256):
            if path.name == 'IMG_0003.JPG':
                raise OSError(errno.ENOSPC, 'No space left on device')
            return real(partial, path, sha256)
        with mock.patch.object(eos_sync, 'publish', publish), self.assertRaises(OSError):
            self.run_follow(FakeCamera(objects), clock)

    def test_files_found_at_connect_do_not_set_the_clock_offset(self):
        clock = Clock()
        args, _ = self.follow_args(clock)
        self.run_sync(FakeCamera(sample_objects()), status=args.status, follow=args.follow,
                      follow_clock=clock.clock, follow_sleep=clock.sleep)
        self.assertIsNone(args.status.snapshot()['camera']['clock_offset'])

    def test_shots_still_on_the_camera_are_counted_as_waiting(self):
        objects = sample_objects()
        fake = FakeCamera(objects)
        counts = []

        def shoot():
            objects[0x20] = Obj('IMG_0003.JPG', os.urandom(2000))
            objects[0x21] = Obj('IMG_0003.CR2', os.urandom(3000), fmt=FMT_CR2)
        clock = Clock({3: shoot})
        args, _ = self.follow_args(clock)
        update = args.status.update

        def record(section, **fields):
            update(section, **fields)
            if section == 'session' and 'queued' in fields:
                counts.append(fields['queued'])
        args.status.update = record
        self.run_sync(fake, status=args.status, follow=args.follow,
                      follow_clock=clock.clock, follow_sleep=clock.sleep)
        self.assertEqual(counts[-4:], [2, 1, 0, 0])    # found two, copied one by one, session over

    def test_nothing_new_closes_after_the_quiet_period(self):
        fake = FakeCamera(sample_objects())
        clock = Clock()
        out, uploads = self.run_follow(fake, clock)
        self.assertEqual(uploads, [0.0])                        # the first sync's 3 files
        self.assertEqual(clock.now, eos_sync.FOLLOW_QUIET)
        self.assertEqual(fake.opcodes.count(0x1009), 3)         # only the first sync's downloads

    def test_include_applies_to_new_shots(self):
        objects = sample_objects()
        fake = FakeCamera(objects)

        def shoot():
            objects[0x20] = Obj('IMG_0003.JPG', os.urandom(100))
            objects[0x21] = Obj('IMG_0003.CR2', os.urandom(100), fmt=FMT_CR2)
        clock = Clock({1: shoot})
        args, _ = self.follow_args(clock)
        self.run_sync(fake, status=args.status, follow=args.follow, follow_clock=clock.clock,
                      follow_sleep=clock.sleep, include=['raw', 'video'])
        self.assertEqual(sorted(p.name for p in self.output.rglob('IMG_0003.*')), ['IMG_0003.CR2'])

    def test_deleted_files_end_following(self):
        objects = sample_objects()
        fake = FakeCamera(objects)
        clock = Clock({2: lambda: objects.pop(0x11)})
        out, uploads = self.run_follow(fake, clock)
        self.assertIn('card changed', out)
        self.assertEqual(clock.now, 2 * eos_sync.FOLLOW_INTERVAL)

    def test_camera_switched_off_while_watching_is_not_a_failure(self):
        objects = sample_objects()
        clock = Clock()
        # The first GetStorageIDs (sync) must work; fail only the follow-up ones.
        calls = {'n': 0}
        real_op = eos_sync.Camera.op

        def op(camera, opcode, *params, **kw):
            if opcode == 0x1004:
                calls['n'] += 1
                if calls['n'] > 2:      # camera details and the sync each list storages once
                    raise TimeoutError('timed out')
            return real_op(camera, opcode, *params, **kw)
        fake = FakeCamera(objects)
        with mock.patch.object(eos_sync.Camera, 'op', op):
            out, uploads = self.run_follow(fake, clock)
        self.assertIn('Camera stopped answering', out)
        self.assertEqual(len(list(self.output.rglob('*.*'))), 3)   # the sync's files are kept
        self.assertNotIn(0x1003, fake.opcodes)                  # no CloseSession to a gone camera

    def test_camera_closing_the_event_channel_ends_the_session(self):
        fake = FakeCamera(sample_objects())
        clock = Clock({2: lambda: fake.evt.shutdown(socket.SHUT_RDWR)})
        out, _ = self.run_follow(fake, clock)
        self.assertIn('Camera stopped answering (the camera closed the connection)', out)
        self.assertNotIn(0x1003, fake.opcodes)
        self.assertLess(clock.now, 15)

    def test_data_on_the_event_channel_is_logged_and_following_continues(self):
        fake = FakeCamera(sample_objects())
        clock = Clock({1: lambda: fake.evt.sendall(b'\x0c\x00\x00\x00\x08\x00\x00\x00abcd')})
        out, _ = self.run_follow(fake, clock)
        self.assertIn('Camera sent on the event channel: 0c00000008000000', out)
        self.assertIn('No new photos for 60 s', out)


if __name__ == '__main__':
    unittest.main()
