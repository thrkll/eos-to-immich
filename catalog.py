"""Durable record of camera files and their local download state (SQLite)."""
import sqlite3
from datetime import datetime, timezone

# A camera object is identified by where it is and what it looks like. Handles are
# not stable and filename/size alone are not unique, so capture date is included;
# the SHA-256 of the downloaded bytes is the content identity.
SCHEMA = """
CREATE TABLE IF NOT EXISTS assets (
    id INTEGER PRIMARY KEY,
    storage_id INTEGER NOT NULL,
    parent INTEGER NOT NULL,
    filename TEXT NOT NULL,
    size INTEGER NOT NULL,
    capture_date TEXT NOT NULL,
    state TEXT NOT NULL,          -- downloading | staged | failed
    path TEXT,                    -- absolute path of the published original
    sha256 TEXT,
    error TEXT,
    first_seen TEXT NOT NULL,
    updated TEXT NOT NULL,
    UNIQUE (storage_id, parent, filename, size, capture_date)
)
"""
# Columns added after the first release of the schema; applied to existing databases.
UPLOAD_COLUMNS = {
    'sha1': 'TEXT',                       # Immich identifies content by SHA-1
    'upload_state': 'TEXT',               # NULL (pending) | uploaded | duplicate | failed
    'immich_asset_id': 'TEXT',
    'upload_error': 'TEXT',
    'upload_attempts': 'INTEGER NOT NULL DEFAULT 0',
    'uploaded_at': 'TEXT',
    'album_state': 'TEXT',                # NULL (not yet) | added | failed; only with day albums
    'album_error': 'TEXT',
}
# Immich albums this tool created or adopted, by name, so a renamed album is still found.
ALBUMS_SCHEMA = """
CREATE TABLE IF NOT EXISTS albums (
    name TEXT PRIMARY KEY,
    immich_album_id TEXT NOT NULL
)
"""


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


class Catalog:
    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path))
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA synchronous=FULL')
        with self.db:
            self.db.execute(SCHEMA)
            self.db.execute(ALBUMS_SCHEMA)
            existing = {r['name'] for r in self.db.execute('PRAGMA table_info(assets)')}
            for column, kind in UPLOAD_COLUMNS.items():
                if column not in existing:
                    self.db.execute(f'ALTER TABLE assets ADD COLUMN {column} {kind}')

    def close(self):
        self.db.close()

    def get(self, key):
        return self.db.execute(
            'SELECT * FROM assets WHERE storage_id=? AND parent=? AND filename=? '
            'AND size=? AND capture_date=?', key).fetchone()

    def _set(self, key, state, path=None, sha256=None, error=None, sha1=None):
        now = _now()
        with self.db:  # commits durably, or rolls back on error
            self.db.execute(
                'INSERT INTO assets (storage_id, parent, filename, size, capture_date, '
                'state, path, sha256, sha1, error, first_seen, updated) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) '
                'ON CONFLICT (storage_id, parent, filename, size, capture_date) DO UPDATE SET '
                'state=excluded.state, path=excluded.path, sha256=excluded.sha256, '
                'sha1=excluded.sha1, error=excluded.error, updated=excluded.updated',
                (*key, state, path, sha256, sha1, error, now, now))

    def downloading(self, key):
        self._set(key, 'downloading')

    def staged(self, key, path, sha256, sha1=None):
        self._set(key, 'staged', str(path), sha256, sha1=sha1)

    def failed(self, key, error):
        self._set(key, 'failed', error=error)

    def pending_uploads(self):
        return self.db.execute(
            "SELECT * FROM assets WHERE state='staged' AND "
            "COALESCE(upload_state, '') NOT IN ('uploaded', 'duplicate') ORDER BY id").fetchall()

    def upload_result(self, row_id, state, asset_id=None, error=None):
        now = _now()
        with self.db:
            self.db.execute(
                'UPDATE assets SET upload_state=?, immich_asset_id=?, upload_error=?, '
                'upload_attempts=upload_attempts+1, uploaded_at=?, updated=? WHERE id=?',
                (state, asset_id, error, now if state in ('uploaded', 'duplicate') else None,
                 now, row_id))

    def pending_album_rows(self):
        """Originals confirmed in Immich that are not yet in their day album."""
        return self.db.execute(
            "SELECT * FROM assets WHERE upload_state IN ('uploaded', 'duplicate') AND "
            "immich_asset_id IS NOT NULL AND COALESCE(album_state, '') != 'added' "
            "ORDER BY id").fetchall()

    def album_result(self, row_ids, state, error=None):
        with self.db:
            self.db.executemany(
                'UPDATE assets SET album_state=?, album_error=?, updated=? WHERE id=?',
                [(state, error, _now(), row_id) for row_id in row_ids])

    def album_id(self, name):
        row = self.db.execute('SELECT immich_album_id FROM albums WHERE name=?', (name,)).fetchone()
        return row[0] if row else None

    def save_album(self, name, album_id):
        with self.db:
            self.db.execute('INSERT INTO albums (name, immich_album_id) VALUES (?, ?) '
                            'ON CONFLICT (name) DO UPDATE SET immich_album_id=excluded.immich_album_id',
                            (name, album_id))

    def forget_album(self, name):
        with self.db:
            self.db.execute('DELETE FROM albums WHERE name=?', (name,))
