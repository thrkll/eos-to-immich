"""Durable record of camera files and their local download state (SQLite)."""
import sqlite3
from datetime import datetime, timezone

STATE_FILE = 'state.sqlite3'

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
    state TEXT NOT NULL,          -- downloading | staged | failed | skipped (on the card at setup)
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
    'local_state': 'TEXT',                # NULL (kept) | removed (after Immich confirmed it) | gone
    'local_removed_at': 'TEXT',
}
# Immich albums this tool created or adopted, by name, so a renamed album is still found.
ALBUMS_SCHEMA = """
CREATE TABLE IF NOT EXISTS albums (
    name TEXT PRIMARY KEY,
    immich_album_id TEXT NOT NULL
)
"""
# What each camera handle pointed to when last inspected. Only a hint for skipping
# GetObjectInfo: spot-checked every session and dropped on any mismatch.
HANDLES_SCHEMA = """
CREATE TABLE IF NOT EXISTS handles (
    storage_id INTEGER NOT NULL,
    handle INTEGER NOT NULL,
    parent INTEGER NOT NULL,
    filename TEXT NOT NULL,
    size INTEGER NOT NULL,
    capture_date TEXT NOT NULL,
    PRIMARY KEY (storage_id, handle)
)
"""
META_SCHEMA = 'CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)'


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
            self.db.execute(HANDLES_SCHEMA)
            self.db.execute(META_SCHEMA)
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

    def skip_existing(self, keys):
        """Record originals that were on the card at setup and are not to be downloaded."""
        now = _now()
        with self.db:
            self.db.executemany(
                'INSERT INTO assets (storage_id, parent, filename, size, capture_date, '
                "state, first_seen, updated) VALUES (?, ?, ?, ?, ?, 'skipped', ?, ?) "
                'ON CONFLICT (storage_id, parent, filename, size, capture_date) DO UPDATE SET '
                "state='skipped', updated=excluded.updated WHERE state != 'staged'",
                [(*key, now, now) for key in keys])

    def get_meta(self, key):
        row = self.db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key, value):
        with self.db:
            if value is None:
                self.db.execute('DELETE FROM meta WHERE key=?', (key,))
            else:
                self.db.execute('INSERT INTO meta (key, value) VALUES (?, ?) '
                                'ON CONFLICT (key) DO UPDATE SET value=excluded.value', (key, value))

    def cached_handles(self, storage):
        """{handle: (filename, size, parent, capture_date)} as last inspected."""
        return {r[0]: tuple(r[1:]) for r in self.db.execute(
            'SELECT handle, filename, size, parent, capture_date FROM handles '
            'WHERE storage_id=?', (storage,))}

    def save_handles(self, storage, present, known, reset=False):
        """Keep cached handles that are still `present`, adding/replacing those in `known`."""
        with self.db:
            if reset:
                self.db.execute('DELETE FROM handles WHERE storage_id=?', (storage,))
            else:
                stale = [(storage, h) for h in self.cached_handles(storage) if h not in present]
                self.db.executemany('DELETE FROM handles WHERE storage_id=? AND handle=?', stale)
            self.db.executemany(
                'INSERT INTO handles (storage_id, handle, filename, size, parent, capture_date) '
                'VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (storage_id, handle) DO UPDATE SET '
                'filename=excluded.filename, size=excluded.size, parent=excluded.parent, '
                'capture_date=excluded.capture_date',
                [(storage, h, *info) for h, info in known.items()])

    def counts(self):
        """Totals for the status page. Upload counts cover staged originals only;
        'upload_failed' is a subset of 'upload_pending' (failures are retried)."""
        row = self.db.execute(
            "SELECT "
            "COALESCE(SUM(state='staged'), 0) AS staged, "
            "COALESCE(SUM(state='failed' OR state='downloading'), 0) AS download_incomplete, "
            "COALESCE(SUM(state='skipped'), 0) AS skipped, "
            "COALESCE(SUM(state='staged' AND upload_state='uploaded'), 0) AS uploaded, "
            "COALESCE(SUM(state='staged' AND upload_state='duplicate'), 0) AS duplicate, "
            "COALESCE(SUM(state='staged' AND COALESCE(upload_state, '') "
            "NOT IN ('uploaded', 'duplicate')), 0) AS upload_pending, "
            "COALESCE(SUM(state='staged' AND upload_state='failed'), 0) AS upload_failed "
            "FROM assets").fetchone()
        return dict(row)

    def stats(self, now):
        """Backed-up totals for the status page. 'recent': [[bucket start, count]] of uploads
        in the last two days by quarter hour (epoch), so the browser can count "today" in its
        own time zone (the server's, in a container, is usually UTC)."""
        done = "state='staged' AND upload_state IN ('uploaded', 'duplicate')"
        row = self.db.execute(
            f"SELECT COUNT(*) AS files, COALESCE(SUM(size), 0) AS bytes, MAX(capture_date) AS last_capture "
            f"FROM assets WHERE {done}").fetchone()
        kinds = {}
        for (name,) in self.db.execute(f'SELECT filename FROM assets WHERE {done}'):
            ext = name.rsplit('.', 1)[-1].lower() if '.' in name else ''
            kinds[ext] = kinds.get(ext, 0) + 1
        since = datetime.fromtimestamp(now - 2 * 86400, timezone.utc).isoformat(timespec='seconds')
        recent = {}
        for (stamp,) in self.db.execute(f'SELECT uploaded_at FROM assets WHERE {done} AND uploaded_at >= ?',
                                        (since,)):
            try:
                bucket = int(datetime.fromisoformat(stamp).timestamp()) // 900 * 900
            except (TypeError, ValueError):
                continue
            recent[bucket] = recent.get(bucket, 0) + 1
        return dict(row, extensions=kinds, recent=sorted(recent.items()))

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

    def removable_rows(self):
        """Uploaded originals whose local copy is still kept."""
        return self.db.execute(
            "SELECT * FROM assets WHERE state='staged' AND upload_state IN ('uploaded', 'duplicate') "
            "AND immich_asset_id IS NOT NULL AND local_state IS NULL ORDER BY id").fetchall()

    def local_removed(self, row_id, state='removed'):
        with self.db:
            self.db.execute('UPDATE assets SET local_state=?, local_removed_at=?, updated=? WHERE id=?',
                            (state, _now(), _now(), row_id))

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
