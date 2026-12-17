"""Simulated tests: settings file and deleting local copies after a confirmed upload."""
import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import config  # noqa: E402
import immich  # noqa: E402
from catalog import Catalog  # noqa: E402
from fake_immich import KEY, FakeImmich  # noqa: E402
import test_immich  # noqa: E402
from test_immich import UploadTestCase  # noqa: E402


class RemoveLocalCopiesTests(UploadTestCase):
    def remove(self, server):
        catalog = Catalog(self.data / 'state.sqlite3')
        try:
            client = immich.ImmichClient(server.url, KEY, allow_http=True, timeout=5)
            return immich.remove_local_copies(catalog, client, log=self.log)
        finally:
            catalog.close()

    def test_confirmed_copies_are_deleted_and_empty_day_folder_removed(self):
        a = self.stage('20261213/IMG_0100.JPG', os.urandom(5000))
        b = self.stage('20261214/IMG_0101.JPG', os.urandom(5000))
        pending = self.stage('20261214/IMG_0102.JPG', os.urandom(5000))
        with FakeImmich() as server:
            catalog = Catalog(self.data / 'state.sqlite3')
            rows = {r['filename']: r for r in catalog.pending_uploads()}
            catalog.close()
            self.assertEqual(self.upload(server)[0], 3)
            # Pretend the third upload has not happened: clear its state.
            catalog = Catalog(self.data / 'state.sqlite3')
            catalog.upload_result(rows['20261214/IMG_0102.JPG']['id'], 'failed', error='test')
            catalog.close()
            removed, kept = self.remove(server)
        self.assertEqual((removed, kept), (2, 0))
        self.assertFalse(a.exists())
        self.assertFalse(a.parent.exists())          # empty day folder removed
        self.assertFalse(b.exists())
        self.assertTrue(pending.exists())            # not confirmed uploaded: kept
        self.assertTrue(b.parent.exists())
        states = {name: row['local_state'] for name, row in self.rows().items()}
        self.assertEqual(states, {'20261213/IMG_0100.JPG': 'removed', '20261214/IMG_0101.JPG': 'removed',
                                  '20261214/IMG_0102.JPG': None})
        self.assertIn('Freed space: removed 2 local copies that Immich has', self.log_lines[-1])

    def test_trashed_missing_or_changed_assets_keep_the_local_copy(self):
        trashed = self.stage('IMG_0100.JPG', os.urandom(5000))
        lost = self.stage('IMG_0101.JPG', os.urandom(5000))
        changed = self.stage('IMG_0102.JPG', os.urandom(5000))
        with FakeImmich() as server:
            self.upload(server)
            server.trashed.add(immich.file_digests(trashed)[0])
            del server.assets[immich.file_digests(lost)[0]]
            changed.write_bytes(os.urandom(5000))    # not the bytes Immich has
            self.assertEqual(self.remove(server), (0, 3))
            self.assertTrue(trashed.exists() and lost.exists() and changed.exists())
            # Restored from the trash: removed on a later pass.
            server.trashed.clear()
            self.assertEqual(self.remove(server), (1, 2))
        self.assertFalse(trashed.exists())

    def test_file_moved_by_user_is_marked_gone_without_asking_immich(self):
        path = self.stage('IMG_0100.JPG', os.urandom(5000))
        with FakeImmich() as server:
            self.upload(server)
            path.unlink()
            self.assertEqual(self.remove(server), (0, 0))
        self.assertEqual(self.rows()['IMG_0100.JPG']['local_state'], 'gone')


class SettingsTests(UploadTestCase):
    main = test_immich.CliUploadTests.main

    def write(self, settings):
        (self.data / 'config.json').write_text(json.dumps(settings))

    def test_saved_settings_apply_and_command_line_overrides(self):
        a = self.stage('IMG_0100.JPG', os.urandom(5000))
        with FakeImmich() as server:
            self.write({'immich_url': server.url, 'immich_allow_http': True, 'delete_after_upload': True})
            code, out, err = self.main('--upload-only', '--no-delete-after-upload')
            self.assertEqual(code, 0, err)
            self.assertTrue(a.exists())
            code, out, err = self.main('--upload-only')
            self.assertEqual(code, 0, err)
        self.assertFalse(a.exists())
        self.assertIn('Freed space: removed 1 local copy', out)

    def test_invalid_settings_are_refused(self):
        for bad in ({'colour': 'red'}, {'delete_after_upload': 'yes'}, {'photo_format': 'png'},
                    {'immich_url': 'photos.local'}, {'min_free_gb': True}, [1]):
            self.write(bad)
            code, _, err = self.main('--upload-only', '--immich-url', 'http://x')
            self.assertEqual(code, 2, bad)
            self.assertIn('config.json', err)

    def test_save_is_validated_and_private(self):
        saved = config.save(self.data, {'photo_format': 'raw', 'min_free_gb': 5})
        self.assertEqual(config.load(self.data), saved)
        self.assertEqual((self.data / 'config.json').stat().st_mode & 0o777, 0o600)
        with self.assertRaises(ValueError):
            config.save(self.data, {'photo_format': 'tiff'})
        self.assertEqual(config.load(self.data), saved)


if __name__ == '__main__':
    unittest.main()
