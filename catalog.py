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

    def close(self):
        self.db.close()

    def get(self, key):
        return self.db.execute(
            'SELECT * FROM assets WHERE storage_id=? AND parent=? AND filename=? '
            'AND size=? AND capture_date=?', key).fetchone()

    def _set(self, key, state, path=None, sha256=None, error=None):
        now = _now()
        with self.db:  # commits durably, or rolls back on error
            self.db.execute(
                'INSERT INTO assets (storage_id, parent, filename, size, capture_date, '
                'state, path, sha256, error, first_seen, updated) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) '
                'ON CONFLICT (storage_id, parent, filename, size, capture_date) DO UPDATE SET '
                'state=excluded.state, path=excluded.path, sha256=excluded.sha256, '
                'error=excluded.error, updated=excluded.updated',
                (*key, state, path, sha256, error, now, now))

    def downloading(self, key):
        self._set(key, 'downloading')

    def staged(self, key, path, sha256):
        self._set(key, 'staged', str(path), sha256)

    def failed(self, key, error):
        self._set(key, 'failed', error=error)
