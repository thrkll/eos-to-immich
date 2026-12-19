"""Simulated tests: setup actions from the page, first-run count session, mDNS name.

Fake Immich and fake camera; not hardware or real-server results.
"""
import contextlib
import io
import json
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

import config  # noqa: E402
import dashboard as dashboard_mod  # noqa: E402
import eos_sync  # noqa: E402
import immich  # noqa: E402
import mdns  # noqa: E402
import setup_flow  # noqa: E402
import status  # noqa: E402
import watch  # noqa: E402
from catalog import Catalog  # noqa: E402
from dashboard import ActionError  # noqa: E402
from fake_camera import FakeCamera  # noqa: E402
from fake_immich import KEY, FakeImmich  # noqa: E402
from test_eos_sync import CameraTestCase, sample_objects  # noqa: E402

ALBUMS = ('asset.upload', *immich.ALBUM_PERMISSIONS)


class ActionsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        self.status = status.Status()
        self.requests = []

    def actions(self, explicit=()):
        return setup_flow.Actions(self.data, explicit, self.status, lambda: self.requests.append(1))

    def test_immich_connection_is_checked_then_saved_privately(self):
        with FakeImmich() as server:
            result = self.actions().set_immich({'url': server.url + '/api/', 'key': f'  {KEY}\n'})
        self.assertTrue(result['ok'])
        self.assertFalse(result['albums_allowed'])
        self.assertEqual(config.load(self.data), {'immich_url': server.url, 'immich_allow_http': True})
        key_file = self.data / 'immich-api-key'
        self.assertEqual(key_file.read_text().strip(), KEY)
        self.assertEqual(key_file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.requests, [1])
        view = self.actions().view()
        self.assertTrue(view['immich_key_saved'])
        self.assertNotIn(KEY, json.dumps(view))
        self.assertNotIn(KEY, json.dumps(result))

    def test_address_without_scheme_tries_https_then_http(self):
        self.assertEqual(setup_flow.normalise_url(' 192.168.1.5:2283/ '),
                         ['https://192.168.1.5:2283', 'http://192.168.1.5:2283'])
        self.assertEqual(setup_flow.normalise_url('http://192.168.1.5:2283/api'), ['http://192.168.1.5:2283'])
        with self.assertRaises(ActionError):
            setup_flow.normalise_url('')
        with self.assertRaises(ActionError):
            setup_flow.normalise_url('ftp://x')

    def test_wrong_key_unreachable_server_and_missing_permission_save_nothing(self):
        with FakeImmich() as server:
            with self.assertRaisesRegex(ActionError, 'did not accept'):
                self.actions().set_immich({'url': server.url, 'key': 'wrong'})
        with FakeImmich(permissions=('asset.read',)) as server:
            with self.assertRaisesRegex(ActionError, 'missing these permissions: asset.upload'):
                self.actions().set_immich({'url': server.url, 'key': KEY})
        with self.assertRaisesRegex(ActionError, "Couldn't reach Immich"):
            self.actions().set_immich({'url': 'http://127.0.0.1:9', 'key': KEY})
        self.assertFalse((self.data / 'immich-api-key').exists())
        self.assertEqual(config.load(self.data), {})

    def test_empty_key_keeps_the_saved_one(self):
        with FakeImmich() as server:
            self.actions().set_immich({'url': server.url, 'key': KEY})
            self.assertTrue(self.actions().set_immich({'url': server.url, 'key': ''})['ok'])
        with self.assertRaisesRegex(ActionError, 'Paste'):
            setup_flow.Actions(self.data / 'other', (), self.status).set_immich({'url': 'http://x', 'key': ''})

    def test_saved_key_is_never_sent_to_a_new_address(self):
        with FakeImmich() as server:
            self.actions().set_immich({'url': server.url, 'key': KEY})
            with FakeImmich() as other:
                with self.assertRaisesRegex(ActionError, 'same address'):
                    self.actions().set_immich({'url': other.url, 'key': ''})
                self.assertEqual(other.requests, [])
        self.assertEqual(config.load(self.data)['immich_url'], server.url)

    def test_bare_address_falls_back_to_http(self):
        with FakeImmich() as server:
            bare = server.url.split('://', 1)[1]
            self.actions().set_immich({'url': bare, 'key': KEY})
        self.assertEqual(config.load(self.data)['immich_url'], server.url)

    def test_settings_are_validated_and_saved(self):
        result = self.actions().save_settings({'include': ['raw', 'video'], 'delete_after_upload': True,
                                               'backlog': 'skip'})
        self.assertEqual(result['settings']['include'], ['raw', 'video'])
        self.assertEqual(config.load(self.data)['backlog'], 'skip')
        self.assertEqual(self.requests, [1])            # first backlog choice: try a sync now
        self.actions().save_settings({'include': ['jpeg']})
        self.assertEqual(self.requests, [1])
        for bad in ({'include': []}, {'include': ['png']}, {'include': ['jpeg', 'jpeg']}, {'include': 'jpeg'},
                    {'photo_format': 'raw'}, {'output': '/etc'}, {'immich_url': 'http://evil'},
                    {'delete_after_upload': 'yes'}):
            with self.assertRaises(ActionError, msg=bad):
                self.actions().save_settings(bad)
        self.assertEqual(config.load(self.data)['include'], ['jpeg'])

    def test_day_albums_need_album_permissions(self):
        with FakeImmich() as server:
            self.actions().set_immich({'url': server.url, 'key': KEY})
            with self.assertRaisesRegex(ActionError, 'album.read'):
                self.actions().save_settings({'immich_day_albums': True})
            server.permissions = list(ALBUMS)
            self.actions().save_settings({'immich_day_albums': True})
        self.assertTrue(config.load(self.data)['immich_day_albums'])

    def test_command_line_options_cannot_be_changed_from_the_page(self):
        actions = self.actions(explicit={'immich_url', 'include'})
        with self.assertRaisesRegex(ActionError, 'command-line'):
            actions.set_immich({'url': 'http://x', 'key': KEY})
        with self.assertRaisesRegex(ActionError, 'include'):
            actions.save_settings({'include': ['raw']})
        self.assertEqual(actions.view()['fixed_by_options'], ['immich_url', 'include'])


class ForgetCameraTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        self.status = status.Status()
        (self.data / watch.CAMERA_FILE).write_text('{"ip": "10.0.0.5", "uuid": "old-camera"}')
        config.save(self.data, {'backlog': 'skip', 'include': ['jpeg']})
        catalog = Catalog(self.data / 'state.sqlite3')
        for key in ('paired', 'baseline', 'full_scan'):
            catalog.set_meta(key, '1')
        catalog.close()
        self.forgotten = []

    def forget(self, explicit=()):
        return setup_flow.Actions(self.data, explicit, self.status,
                                  forget_camera=lambda: self.forgotten.append(1)).forget_camera({})

    def test_forgets_the_camera_and_asks_about_the_card_again(self):
        self.assertEqual(self.forget(), {'ok': True})
        self.assertFalse((self.data / watch.CAMERA_FILE).exists())
        catalog = Catalog(self.data / 'state.sqlite3')
        self.assertEqual([catalog.get_meta(k) for k in ('paired', 'baseline', 'full_scan')], [None] * 3)
        catalog.close()
        self.assertEqual(config.load(self.data), {'include': ['jpeg']})   # other settings kept
        self.assertEqual(self.forgotten, [1])
        args = eos_sync.argparse.Namespace(data_dir=self.data, immich_url=None, backlog=None,
                                           immich_key_file=self.data / 'none')
        self.assertFalse(eos_sync.setup_state(args)['paired'])

    def test_refused_while_the_camera_is_connected(self):
        self.status.update('camera', state='watching')
        with self.assertRaisesRegex(ActionError, 'Switch it off first'):
            self.forget()
        self.assertTrue((self.data / watch.CAMERA_FILE).exists())

    def test_refused_when_the_address_is_fixed(self):
        with self.assertRaisesRegex(ActionError, '--ip'):
            self.forget(explicit=('ip',))


class FirstRunTests(CameraTestCase):
    """Watch mode with the page, before the backlog decision."""

    def watch_args(self, **overrides):
        args = self.args(backlog=None, watch=True, dashboard_port=8765, explicit=set(),
                         immich_url=None, immich_key_file=self.data / 'immich-api-key', **overrides)
        args.status = status.Status()
        return args

    def run_pass(self, fake, args):
        real = socket.create_connection
        with fake, mock.patch.object(eos_sync.socket, 'create_connection',
                                     lambda a, *x, **k: real(('127.0.0.1', fake.port), *x, **k)), \
                contextlib.redirect_stdout(io.StringIO()):
            return eos_sync.camera_pass(args)

    def test_first_session_pairs_and_counts_without_inspecting(self):
        fake = FakeCamera(sample_objects())
        args = self.watch_args()
        self.assertTrue(self.run_pass(fake, args))
        self.assertEqual(set(fake.opcodes), {0x1002, 0x1004, 0x1007, 0x1003})
        snap = args.status.snapshot()
        self.assertEqual(snap['card']['objects'], 5)
        self.assertEqual(snap['setup'], {'immich': False, 'paired': True, 'backlog': None, 'complete': False})
        self.assertFalse(self.output.exists())

    def test_choice_saved_on_the_page_is_used_on_the_next_pass(self):
        fake = FakeCamera(sample_objects())
        args = self.watch_args()
        self.run_pass(fake, args)
        config.save(self.data, {'backlog': 'skip', 'include': ['jpeg']})
        fake = FakeCamera(sample_objects())
        self.assertTrue(self.run_pass(fake, args))
        self.assertEqual((args.backlog, args.include), ('skip', ['jpeg']))
        self.assertIn(0x1008, fake.opcodes)
        catalog = Catalog(self.data / 'state.sqlite3')
        try:
            self.assertEqual(catalog.get_meta('baseline'), 'skip')
        finally:
            catalog.close()
        self.assertEqual(args.status.snapshot()['setup']['backlog'], 'skip')

    def test_watch_without_page_still_requires_the_choice(self):
        with mock.patch.object(sys, 'argv', ['eos_sync.py', '--watch', '--ip', '127.0.0.1',
                                             '--data-dir', str(self.data), '--output', str(self.output)]), \
                contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as cm:
            eos_sync.main()
        self.assertEqual(cm.exception.code, 2)
        self.assertIn('--backlog', err.getvalue())


class IncludeTests(CameraTestCase):
    def test_kinds(self):
        self.assertEqual(eos_sync.parse_include(' video, JPEG,jpeg '), ['jpeg', 'video'])
        for bad in ('', 'png', 'jpeg,tiff'):
            with self.assertRaises(Exception):
                eos_sync.parse_include(bad)
        args = self.args(include=['jpeg'])
        self.assertEqual(eos_sync.included(args), eos_sync.JPEG)
        self.assertEqual(eos_sync.included(self.args(include=None)), eos_sync.MEDIA)

    def test_videos_can_be_left_out(self):
        fake = FakeCamera(sample_objects())
        self.run_sync(fake, include=['jpeg', 'raw'])
        self.assertEqual(sorted(p.name for p in self.output.rglob('*.*')), ['IMG_0001.CR2', 'IMG_0001.JPG'])


class PortAndUserTests(unittest.TestCase):
    def test_port_80_falls_back_when_taken(self):
        with mock.patch.object(dashboard_mod.Server, '__init__',
                               side_effect=[PermissionError(13, 'denied'), None]) as init:
            dashboard_mod.bind('127.0.0.1', 80)
        self.assertEqual([c.args[0][1] for c in init.call_args_list], [80, dashboard_mod.FALLBACK_PORT])
        with mock.patch.object(dashboard_mod.Server, '__init__', side_effect=OSError(98, 'in use')):
            with self.assertRaises(OSError):
                dashboard_mod.bind('127.0.0.1', 9000)            # only 80 falls back

    def test_root_continues_as_the_data_folder_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            owner = os.stat(tmp)
            if owner.st_uid == 0:
                self.skipTest('tests run as root: the folder owner is root, so nothing is dropped')
            with mock.patch.object(eos_sync.os, 'geteuid', return_value=0), \
                    mock.patch.object(eos_sync.os, 'setgroups') as groups, \
                    mock.patch.object(eos_sync.os, 'setgid') as gid, \
                    mock.patch.object(eos_sync.os, 'setuid') as uid, \
                    contextlib.redirect_stdout(io.StringIO()):
                eos_sync.drop_privileges(Path(tmp) / 'data' / 'not-yet')
        groups.assert_called_once_with([])
        gid.assert_called_once_with(owner.st_gid)
        uid.assert_called_once_with(owner.st_uid)

    def test_not_root_changes_nothing(self):
        with mock.patch.object(eos_sync.os, 'geteuid', return_value=1000), \
                mock.patch.object(eos_sync.os, 'setuid') as uid:
            eos_sync.drop_privileges('/tmp')
        uid.assert_not_called()


class RequestTests(unittest.TestCase):
    def test_request_from_the_page_starts_one_attempt(self):
        calls = []
        events = [None, None]

        def recv(timeout):
            if not events:
                raise KeyboardInterrupt
            return events.pop(0)
        w = watch.Watcher('192.0.2.10', lambda: calls.append('sync') or True, lambda: calls.append('upload'),
                          recv, sleep=lambda s: None, log=lambda m: None)
        w.request()
        with self.assertRaises(KeyboardInterrupt):
            w.run(startup_attempt=False)
        self.assertEqual(calls, ['sync', 'upload'])

    def test_request_without_a_known_camera_only_uploads(self):
        calls, events = [], [None]

        def recv(timeout):
            if not events:
                raise KeyboardInterrupt
            return events.pop(0)
        w = watch.Watcher(watch.CameraAddress(), lambda: calls.append('sync'), lambda: calls.append('upload'),
                          recv, sleep=lambda s: None, log=lambda m: None)
        w.request()
        with self.assertRaises(KeyboardInterrupt):
            w.run()
        self.assertEqual(calls, ['upload'])


class MdnsTests(unittest.TestCase):
    def query(self, name, qtype=1, qclass=1, flags=0):
        return (struct.pack('!HHHHHH', 7, flags, 1, 0, 0, 0) + mdns.encode_name(name)
                + struct.pack('!HH', qtype, qclass))

    def test_questions_for_our_name_only(self):
        self.assertEqual(mdns.wants(self.query('eos-to-immich.local'), mdns.NAME), (True, False))
        self.assertEqual(mdns.wants(self.query('EOS-TO-IMMICH.local', qtype=255, qclass=0x8001), mdns.NAME),
                         (True, True))
        self.assertEqual(mdns.wants(self.query('eos-to-immich.local', qtype=28), mdns.NAME), (False, False))
        self.assertEqual(mdns.wants(self.query('other.local'), mdns.NAME), (False, False))
        self.assertEqual(mdns.wants(self.query('eos-to-immich.local', flags=0x8400), mdns.NAME), (False, False))
        for junk in (b'', b'\x00' * 5, os.urandom(40), self.query('eos-to-immich.local')[:-3]):
            mdns.wants(junk, mdns.NAME)            # never raises

    def test_compressed_names_are_followed(self):
        packet = (struct.pack('!HHHHHH', 0, 0, 2, 0, 0, 0) + mdns.encode_name('other.local')
                  + struct.pack('!HH', 1, 1) + b'\x0deos-to-immich\xc0\x12' + struct.pack('!HH', 1, 1))
        self.assertEqual([q[0] for q in mdns.questions(packet)], ['other.local', 'eos-to-immich.local'])
        loop = struct.pack('!HHHHHH', 0, 0, 1, 0, 0, 0) + b'\xc0\x0c' + struct.pack('!HH', 1, 1)
        self.assertEqual(mdns.questions(loop), [])

    def test_answer_carries_the_address(self):
        reply = mdns.answer(mdns.NAME, '192.0.2.8', 7, question=True)
        self.assertEqual(struct.unpack('!HHHHHH', reply[:12]), (7, 0x8400, 1, 1, 0, 0))
        self.assertEqual(reply[-4:], socket.inet_aton('192.0.2.8'))


if __name__ == '__main__':
    unittest.main()
