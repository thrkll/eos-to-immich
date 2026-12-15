"""Upload tests against tests/fake_immich.py. Simulated only; not a real Immich result."""
import contextlib
import hashlib
import io
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import eos_sync  # noqa: E402
import immich  # noqa: E402
from catalog import Catalog  # noqa: E402
from fake_immich import KEY, FakeImmich  # noqa: E402

STORAGE, PARENT = 0x00020001, 0x91940000
ALBUM_KEY = ('asset.upload', *immich.ALBUM_PERMISSIONS)


class UploadTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / 'data'
        self.output = self.root / 'out'
        self.data.mkdir()
        self.key_file = self.data / 'immich-api-key'
        self.key_file.write_text(KEY + '\n')
        if os.name == 'posix':
            os.chmod(self.key_file, 0o600)
        self.originals = {}
        self.log_lines = []

    def stage(self, name, data, date='20261213T154507.0', sha1=True):
        """Create a staged original as the downloader would."""
        path = self.output / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        catalog = Catalog(self.data / 'state.sqlite3')
        try:
            catalog.staged((STORAGE, PARENT, name, len(data), date), path.resolve(),
                           hashlib.sha256(data).hexdigest(),
                           hashlib.sha1(data).hexdigest() if sha1 else None)
        finally:
            catalog.close()
        self.originals[name] = data
        return path

    def log(self, *args, **kwargs):
        self.log_lines.append(' '.join(str(a) for a in args))

    def upload(self, server, key=KEY):
        catalog = Catalog(self.data / 'state.sqlite3')
        try:
            client = immich.ImmichClient(server.url, key, allow_http=True, timeout=5)
            return immich.upload_pending(catalog, client, sleep=lambda s: None, log=self.log)
        finally:
            catalog.close()

    def rows(self):
        db = sqlite3.connect(str(self.data / 'state.sqlite3'))
        db.row_factory = sqlite3.Row
        try:
            return {r['filename']: dict(r) for r in db.execute('SELECT * FROM assets')}
        finally:
            db.close()


class UploadTests(UploadTestCase):
    def test_uploads_exact_originals_with_metadata(self):
        self.stage('IMG_0100.JPG', os.urandom(5000))
        self.stage('IMG_0100.CR2', os.urandom(300_000), date='20261213T154506Z')
        with FakeImmich() as server:
            self.assertEqual(self.upload(server), (2, 0, 0))
        rows = self.rows()
        for name, data in self.originals.items():
            sha1 = hashlib.sha1(data).hexdigest()
            stored = server.assets[sha1]
            self.assertEqual(stored['data'], data)
            self.assertEqual(stored['filename'], name)
            self.assertEqual(stored['fields']['filename'], name)
            self.assertEqual(stored['checksum_header'], sha1)
            self.assertEqual(rows[name]['upload_state'], 'uploaded')
            self.assertEqual(rows[name]['immich_asset_id'], stored['id'])
            self.assertTrue(rows[name]['uploaded_at'])
        self.assertEqual(server.assets[hashlib.sha1(self.originals['IMG_0100.CR2']).hexdigest()]
                         ['fields']['fileCreatedAt'], '2026-12-13T15:45:06.000+00:00')
        self.assertTrue(self.output.joinpath('IMG_0100.JPG').exists(), 'staged file must be kept')

    def test_second_pass_uploads_nothing(self):
        self.stage('IMG_0100.JPG', os.urandom(5000))
        with FakeImmich() as server:
            self.upload(server)
            self.assertEqual(self.upload(server), (0, 0, 0))
            self.assertEqual(server.upload_count(), 1)

    def test_asset_already_in_immich_is_recorded_without_upload(self):
        data = os.urandom(5000)
        self.stage('IMG_0100.JPG', data)
        with FakeImmich() as server:
            server.assets[hashlib.sha1(data).hexdigest()] = {'id': 'existing-id'}
            server.trashed.add(hashlib.sha1(data).hexdigest())
            self.assertEqual(self.upload(server), (0, 1, 0))
            self.assertEqual(server.upload_count(), 0)
        row = self.rows()['IMG_0100.JPG']
        self.assertEqual((row['upload_state'], row['immich_asset_id']), ('duplicate', 'existing-id'))
        self.assertIn('trash', row['upload_error'])

    def test_transient_server_error_is_retried(self):
        self.stage('IMG_0100.JPG', os.urandom(5000))
        with FakeImmich(faults=['500', '500']) as server:
            self.assertEqual(self.upload(server), (1, 0, 0))
            self.assertEqual(server.upload_count(), 3)

    def test_persistent_failure_keeps_file_pending_for_next_run(self):
        path = self.stage('IMG_0100.JPG', os.urandom(5000))
        with FakeImmich(faults=['500'] * immich.RETRIES) as server:
            self.assertEqual(self.upload(server), (0, 0, 1))
            row = self.rows()['IMG_0100.JPG']
            self.assertEqual(row['upload_state'], 'failed')
            self.assertIn('HTTP 500', row['upload_error'])
            self.assertTrue(path.exists())
            self.assertEqual(self.upload(server), (1, 0, 0))

    def test_connection_failures_on_one_file_do_not_block_the_rest(self):
        self.stage('IMG_0100.JPG', os.urandom(5000))
        self.stage('IMG_0101.JPG', os.urandom(5000))
        with FakeImmich(faults=['reset'] * immich.RETRIES) as server:
            self.assertEqual(self.upload(server), (1, 0, 1))
        rows = self.rows()
        self.assertEqual(rows['IMG_0100.JPG']['upload_state'], 'failed')
        self.assertEqual(rows['IMG_0101.JPG']['upload_state'], 'uploaded')

    def test_outage_stops_the_pass_and_leaves_the_rest_pending(self):
        for n in range(3):
            self.stage(f'IMG_010{n}.JPG', os.urandom(5000))
        with FakeImmich(faults=['down']) as server:
            self.assertEqual(self.upload(server), (0, 0, 1))
            self.assertEqual(server.upload_count(), 1)  # later attempts never got a response
        rows = self.rows()
        self.assertEqual(rows['IMG_0100.JPG']['upload_state'], 'failed')
        self.assertIsNone(rows['IMG_0101.JPG']['upload_state'])
        self.assertIsNone(rows['IMG_0102.JPG']['upload_state'])
        self.assertTrue(any('2 more file(s) left pending' in line for line in self.log_lines))
        with FakeImmich() as server:  # back up: everything is uploaded on the next pass
            self.assertEqual(self.upload(server), (3, 0, 0))

    def test_client_error_is_not_retried(self):
        self.stage('IMG_0100.JPG', os.urandom(5000))
        with FakeImmich(faults=['400']) as server:
            self.assertEqual(self.upload(server), (0, 0, 1))
            self.assertEqual(server.upload_count(), 1)

    def test_lost_response_is_reconciled_without_double_upload(self):
        data = os.urandom(5000)
        self.stage('IMG_0100.JPG', data)
        with FakeImmich(faults=['drop']) as server:
            self.assertEqual(self.upload(server), (0, 1, 0))
            self.assertEqual(len(server.assets), 1)
        row = self.rows()['IMG_0100.JPG']
        self.assertEqual(row['upload_state'], 'duplicate')
        self.assertEqual(row['immich_asset_id'], server.assets[hashlib.sha1(data).hexdigest()]['id'])

    def test_invalid_key_stops_before_touching_records(self):
        self.stage('IMG_0100.JPG', os.urandom(5000))
        with FakeImmich() as server, self.assertRaisesRegex(immich.ImmichConfigError, '401'):
            self.upload(server, key='wrong-key')
        self.assertIsNone(self.rows()['IMG_0100.JPG']['upload_state'])
        self.assertEqual(server.upload_count(), 0)

    def test_key_without_upload_permission_is_refused(self):
        self.stage('IMG_0100.JPG', os.urandom(5000))
        with FakeImmich(permissions=['asset.read']) as server, \
                self.assertRaisesRegex(immich.ImmichConfigError, 'asset.upload'):
            self.upload(server)
        with FakeImmich(permissions=['all']) as server:
            self.assertEqual(self.upload(server), (1, 0, 0))

    def test_changed_or_missing_staged_file_is_not_uploaded(self):
        changed = self.stage('IMG_0100.JPG', os.urandom(5000))
        missing = self.stage('IMG_0100.CR2', os.urandom(5000))
        changed.write_bytes(b'tampered')
        missing.unlink()
        with FakeImmich() as server:
            self.assertEqual(self.upload(server), (0, 0, 2))
            self.assertEqual(server.upload_count(), 0)
        rows = self.rows()
        self.assertIn('changed', rows['IMG_0100.JPG']['upload_error'])
        self.assertIn('missing', rows['IMG_0100.CR2']['upload_error'])
        self.assertEqual(changed.read_bytes(), b'tampered')

    def test_rows_without_sha1_are_hashed_from_disk(self):
        self.stage('IMG_0100.JPG', os.urandom(5000), sha1=False)
        with FakeImmich() as server:
            self.assertEqual(self.upload(server), (1, 0, 0))

    def test_api_key_never_appears_in_logs_or_catalog(self):
        self.stage('IMG_0100.JPG', os.urandom(5000))
        with FakeImmich(faults=['500']) as server:
            self.upload(server)
        with FakeImmich() as server, self.assertRaises(immich.ImmichConfigError) as cm:
            self.upload(server, key='wrong-key-secret')
        text = '\n'.join(self.log_lines) + str(cm.exception)
        self.assertNotIn(KEY, text)
        self.assertNotIn('wrong-key-secret', text)
        self.assertNotIn(KEY.encode(), (self.data / 'state.sqlite3').read_bytes())


class DayAlbumTests(UploadTestCase):
    def sync(self, server, key=KEY):
        """Upload pass followed by the day-album pass, as the CLI runs them."""
        catalog = Catalog(self.data / 'state.sqlite3')
        try:
            client = immich.ImmichClient(server.url, key, allow_http=True, timeout=5)
            immich.upload_pending(catalog, client, sleep=lambda s: None, log=self.log, day_albums=True)
            return immich.add_to_day_albums(catalog, client, sleep=lambda s: None, log=self.log)
        finally:
            catalog.close()

    def asset_id(self, server, name):
        return server.assets[hashlib.sha1(self.originals[name]).hexdigest()]['id']

    def test_assets_go_into_one_album_per_capture_day(self):
        self.stage('IMG_0100.JPG', os.urandom(5000), date='20261213T154506.0')
        self.stage('IMG_0100.CR2', os.urandom(5000), date='20261213T154505.0')
        self.stage('IMG_0001.JPG', os.urandom(5000), date='20261201T235959.0')
        with FakeImmich(ALBUM_KEY) as server:
            self.assertEqual(self.sync(server), (3, 0))
            self.assertEqual(sorted(a['albumName'] for a in server.albums.values()),
                             ['2026-12-01', '2026-12-13'])
            self.assertEqual(server.album_named('2026-12-13')['assets'],
                             {self.asset_id(server, 'IMG_0100.JPG'), self.asset_id(server, 'IMG_0100.CR2')})
            self.assertEqual(server.album_named('2026-12-01')['assets'], {self.asset_id(server, 'IMG_0001.JPG')})
            requests = len(server.album_requests())
            self.assertEqual(self.sync(server), (0, 0))  # nothing left to do: no album requests
            self.assertEqual(len(server.album_requests()), requests)
        self.assertEqual({r['album_state'] for r in self.rows().values()}, {'added'})

    def test_later_files_reuse_the_remembered_album_even_if_renamed(self):
        self.stage('IMG_0100.JPG', os.urandom(5000))
        with FakeImmich(ALBUM_KEY) as server:
            self.sync(server)
            album = server.album_named('2026-12-13')
            album['albumName'] = 'Saturday walk'
            self.stage('IMG_0101.JPG', os.urandom(5000))
            self.assertEqual(self.sync(server), (1, 0))
            self.assertEqual(len(server.albums), 1)
            self.assertEqual(len(album['assets']), 2)

    def test_existing_album_with_the_same_name_is_adopted(self):
        self.stage('IMG_0100.JPG', os.urandom(5000))
        with FakeImmich(ALBUM_KEY) as server:
            older = server.add_album('2026-12-13')
            server.add_album('2026-12-13')
            server.add_album('2026-12-13', owned=False)  # shared with the user: never used
            self.assertEqual(self.sync(server), (1, 0))
            self.assertEqual(len(server.albums), 3)
            self.assertEqual(server.albums[older]['assets'], {self.asset_id(server, 'IMG_0100.JPG')})
        self.assertTrue(any('using the oldest' in line for line in self.log_lines))

    def test_deleted_album_is_recreated_for_new_files(self):
        self.stage('IMG_0100.JPG', os.urandom(5000))
        with FakeImmich(ALBUM_KEY) as server:
            self.sync(server)
            server.albums.clear()
            self.stage('IMG_0101.JPG', os.urandom(5000))
            self.assertEqual(self.sync(server), (1, 0))
            self.assertEqual(server.album_named('2026-12-13')['assets'], {self.asset_id(server, 'IMG_0101.JPG')})

    def test_asset_already_in_album_counts_as_added(self):
        data = os.urandom(5000)
        self.stage('IMG_0100.JPG', data)
        with FakeImmich(ALBUM_KEY) as server:
            server.assets[hashlib.sha1(data).hexdigest()] = {'id': 'existing-id'}
            album = server.add_album('2026-12-13')
            server.albums[album]['assets'].add('existing-id')
            self.assertEqual(self.sync(server), (1, 0))
        self.assertEqual(self.rows()['IMG_0100.JPG']['album_state'], 'added')

    def test_album_failure_keeps_upload_and_is_retried(self):
        self.stage('IMG_0100.JPG', os.urandom(5000))
        with FakeImmich(ALBUM_KEY, album_faults=['500'] * immich.RETRIES) as server:
            self.assertEqual(self.sync(server), (0, 1))
            row = self.rows()['IMG_0100.JPG']
            self.assertEqual((row['upload_state'], row['album_state']), ('uploaded', 'failed'))
            self.assertIn('HTTP 500', row['album_error'])
            self.assertEqual(self.sync(server), (1, 0))
            self.assertEqual(server.upload_count(), 1)
            self.assertEqual(len(server.albums), 1)

    def test_rejected_asset_is_recorded_per_file(self):
        self.stage('IMG_0100.JPG', os.urandom(5000))
        self.stage('IMG_0101.JPG', os.urandom(5000))
        with FakeImmich(ALBUM_KEY) as server:
            self.upload(server)
            del server.assets[hashlib.sha1(self.originals['IMG_0101.JPG']).hexdigest()]
            self.assertEqual(self.sync(server), (1, 1))
        rows = self.rows()
        self.assertEqual(rows['IMG_0100.JPG']['album_state'], 'added')
        self.assertEqual((rows['IMG_0101.JPG']['album_state'], rows['IMG_0101.JPG']['album_error']),
                         ('failed', 'no_permission'))

    def test_outage_stops_the_album_pass(self):
        self.stage('IMG_0100.JPG', os.urandom(5000), date='20261201T120000.0')
        self.stage('IMG_0101.JPG', os.urandom(5000), date='20261213T120000.0')
        with FakeImmich(ALBUM_KEY, album_faults=['down']) as server:
            self.assertEqual(self.sync(server), (0, 1))
        rows = self.rows()
        self.assertEqual(rows['IMG_0100.JPG']['album_state'], 'failed')
        self.assertIsNone(rows['IMG_0101.JPG']['album_state'])
        self.assertTrue(any('stopping the album pass' in line for line in self.log_lines))

    def test_key_without_album_permissions_is_refused(self):
        self.stage('IMG_0100.JPG', os.urandom(5000))
        with FakeImmich(permissions=['asset.upload', 'album.read']) as server, \
                self.assertRaisesRegex(immich.ImmichConfigError, 'album.create, albumAsset.create'):
            self.sync(server)
        self.assertIsNone(self.rows()['IMG_0100.JPG']['upload_state'])
        with FakeImmich(permissions=['asset.upload', *immich.ALBUM_PERMISSIONS]) as server:
            self.assertEqual(self.sync(server), (1, 0))

    def test_without_the_option_no_album_requests_are_made(self):
        self.stage('IMG_0100.JPG', os.urandom(5000))
        with FakeImmich(ALBUM_KEY) as server:
            self.upload(server)
            self.assertEqual(server.album_requests(), [])


class CatalogMigrationTests(UploadTestCase):
    def test_existing_database_gains_upload_columns(self):
        db = sqlite3.connect(str(self.data / 'state.sqlite3'))
        db.execute('CREATE TABLE assets (id INTEGER PRIMARY KEY, storage_id INTEGER NOT NULL, '
                   'parent INTEGER NOT NULL, filename TEXT NOT NULL, size INTEGER NOT NULL, '
                   'capture_date TEXT NOT NULL, state TEXT NOT NULL, path TEXT, sha256 TEXT, '
                   'error TEXT, first_seen TEXT NOT NULL, updated TEXT NOT NULL, '
                   'UNIQUE (storage_id, parent, filename, size, capture_date))')
        path = self.output / 'IMG_0001.JPG'
        path.parent.mkdir(parents=True)
        path.write_bytes(b'jpeg')
        db.execute("INSERT INTO assets VALUES (1, 1, 2, 'IMG_0001.JPG', 4, '20261201T101500', "
                   "'staged', ?, ?, NULL, 'x', 'x')", (str(path), hashlib.sha256(b'jpeg').hexdigest()))
        db.commit()
        db.close()
        with FakeImmich() as server:
            self.assertEqual(self.upload(server), (1, 0, 0))
        self.assertEqual(self.rows()['IMG_0001.JPG']['upload_attempts'], 1)


class ClientConfigTests(unittest.TestCase):
    def test_plain_http_needs_opt_in(self):
        with self.assertRaisesRegex(immich.ImmichConfigError, 'plain HTTP'):
            immich.ImmichClient('http://photos.example.com', 'k')
        immich.ImmichClient('http://192.168.0.10:2283', 'k', allow_http=True)

    def test_url_forms(self):
        for url, prefix in (('https://photos.example.com', '/api'),
                            ('https://photos.example.com/', '/api'),
                            ('https://photos.example.com/api/', '/api'),
                            ('https://example.com/immich', '/immich/api')):
            with self.subTest(url=url):
                self.assertEqual(immich.ImmichClient(url, 'k').prefix, prefix)
        for url in ('photos.example.com', 'ftp://x', 'https://user:pw@x', 'https://x/?a=1'):
            with self.subTest(url=url), self.assertRaises(immich.ImmichConfigError):
                immich.ImmichClient(url, 'k')

    def test_capture_time(self):
        self.assertEqual(immich.capture_time('20261213T154507Z'), '2026-12-13T15:45:07.000+00:00')
        self.assertEqual(immich.capture_time('20261213T154507.0+0130'), '2026-12-13T15:45:07.000+01:30')
        local = datetime(2026, 12, 13, 15, 45, 7).astimezone().isoformat(timespec='milliseconds')
        self.assertEqual(immich.capture_time('20261213T154507.0'), local)

    def test_key_file_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'key'
            with self.assertRaisesRegex(immich.ImmichConfigError, 'not found'):
                immich.read_api_key(path)
            path.write_text('two words')
            with self.assertRaisesRegex(immich.ImmichConfigError, 'malformed'):
                immich.read_api_key(path)


class CliUploadTests(UploadTestCase):
    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, 'argv', ['eos_sync.py', '--data-dir', str(self.data), *argv]), \
                mock.patch.object(immich.time, 'sleep'), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                eos_sync.main()
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def test_check_mode_reports_without_uploading(self):
        self.stage('IMG_0100.JPG', os.urandom(5000))
        with FakeImmich() as server:
            code, out, err = self.main('--immich-check', '--immich-url', server.url, '--immich-allow-http')
            self.assertEqual(code, 0, err)
            self.assertEqual(server.upload_count(), 0)
        self.assertIn('1 staged originals pending, 0 of them already in Immich', out)
        self.assertIsNone(self.rows()['IMG_0100.JPG']['upload_state'])

    def test_upload_only(self):
        self.stage('IMG_0100.JPG', os.urandom(5000))
        with FakeImmich() as server:
            code, out, err = self.main('--upload-only', '--immich-url', server.url, '--immich-allow-http')
        self.assertEqual(code, 0, err)
        self.assertIn('Immich: 1 uploaded, 0 already present, 0 failed', out)

    def test_upload_runs_even_when_camera_is_unreachable(self):
        self.stage('IMG_0100.JPG', os.urandom(5000))
        with FakeImmich() as server, mock.patch.object(
                eos_sync.Camera, 'connect', side_effect=ConnectionRefusedError(111, 'refused')):
            code, out, err = self.main('--ip', '192.0.2.1', '--immich-url', server.url,
                                       '--immich-allow-http', '--output', str(self.output), '--backlog', 'download')
        self.assertEqual(code, 1)
        self.assertIn('FAILED', err)
        self.assertIn('Immich: 1 uploaded', out)

    def test_failed_upload_gives_nonzero_exit(self):
        self.stage('IMG_0100.JPG', os.urandom(5000))
        with FakeImmich(faults=['400']) as server:
            code, _, _ = self.main('--upload-only', '--immich-url', server.url, '--immich-allow-http')
        self.assertEqual(code, 1)

    def test_day_albums_option(self):
        self.stage('IMG_0100.JPG', os.urandom(5000))
        with FakeImmich(ALBUM_KEY) as server:
            code, out, err = self.main('--upload-only', '--immich-day-albums', '--immich-url', server.url,
                                       '--immich-allow-http')
            self.assertEqual(code, 0, err)
            self.assertEqual(len(server.album_named('2026-12-13')['assets']), 1)
        self.assertIn('Immich albums: 1 added, 0 failed', out)

    def test_day_album_failure_gives_nonzero_exit(self):
        self.stage('IMG_0100.JPG', os.urandom(5000))
        with FakeImmich(ALBUM_KEY, album_faults=['500'] * immich.RETRIES) as server:
            code, _, _ = self.main('--upload-only', '--immich-day-albums', '--immich-url', server.url,
                                   '--immich-allow-http')
        self.assertEqual(code, 1)

    def test_upload_modes_need_url(self):
        code, _, err = self.main('--upload-only')
        self.assertEqual(code, 2)
        self.assertIn('--immich-url', err)


if __name__ == '__main__':
    unittest.main()
