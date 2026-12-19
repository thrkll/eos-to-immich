"""In-memory status snapshot for the dashboard.

The sync worker writes it; readers only ever get a copy (snapshot()). Reading
status never touches the camera, the catalog or Immich. Times are wall-clock
seconds since the epoch, or None when unknown: unknown is not zero.
"""
import copy
import threading
import time
from collections import deque

EVENTS = 50              # recent activity entries kept (all)
SUMMARY_EVENTS = 20      # recent plain-language entries kept separately
PROGRESS_INTERVAL = 0.5  # seconds between transfer progress updates


def _initial():
    return {
        'started': time.time(),
        # last_alive/last_byebye: the camera's SSDP announcements (on / leaving the Wi-Fi
        # network). The camera's power state itself is not observable.
        'camera': {'ip': None, 'state': 'unknown', 'last_seen': None, 'last_alive': None,
                   'last_byebye': None, 'last_wake': None, 'last_session': None,
                   'last_success': None, 'last_error': None, 'next_attempt': None,
                   'model': None, 'firmware': None, 'services': [], 'clock_offset': None},
        # Counts from the last finished scan; 'complete' is False for --limit or a stopped scan.
        'card': {'objects': None, 'media': None, 'complete': False, 'as_of': None, 'other': {},
                 'capacity': None, 'free': None},   # capacity/free: bytes, if the camera reports them
        'transfer': None,
        # 'queued': new files found on the camera and not copied yet (counted as waiting to upload).
        'session': {'downloaded': 0, 'present': 0, 'queued': 0},
        # Totals from the local catalog, refreshed by the worker after each pass.
        'local': None,
        'immich': {'enabled': False, 'state': 'unknown', 'last_pass': None, 'last_success': None,
                   'last_error': None},
        'storage': {'free': None, 'min_free': None, 'as_of': None},
        # Backed-up totals from the catalog ('recent': uploads per quarter hour, see Catalog.stats); 'speed' is the last transfer in bytes/s.
        'stats': {'files': None, 'bytes': None, 'recent': [], 'last_capture': None, 'kinds': {}, 'speed': None},
        # Watch mode: what setup still needs (immich, paired, backlog, complete).
        'setup': None,
    }


class Status:
    def __init__(self, clock=time.time):
        self.clock = clock
        self._lock = threading.Lock()
        self._data = _initial()
        self._events = deque(maxlen=EVENTS)
        self._summary = deque(maxlen=SUMMARY_EVENTS)  # not crowded out by per-file details
        self._progress_at = 0.0

    def update(self, section, **fields):
        with self._lock:
            self._data[section].update(fields)

    def replace(self, section, value):
        with self._lock:
            self._data[section] = value

    def event(self, text, summary=False):
        """Record activity. summary=True: plain wording for the simple view;
        otherwise a technical detail, shown only under Details."""
        entry = {'time': self.clock(), 'text': str(text), 'summary': summary}
        with self._lock:
            self._events.append(entry)
            if summary:
                self._summary.append(dict(entry))

    def transfer_start(self, name, expected):
        now = self.clock()
        with self._lock:
            self._data['transfer'] = {'name': name, 'received': 0, 'expected': expected,
                                      'started': now, 'speed': None}
            self._progress_at = now

    def transfer_progress(self, received):
        """Called for every chunk; records at most every PROGRESS_INTERVAL."""
        now = self.clock()
        with self._lock:
            transfer = self._data['transfer']
            if transfer is None or (now - self._progress_at < PROGRESS_INTERVAL
                                    and received < transfer['expected']):
                return
            self._progress_at = now
            transfer['received'] = received
            elapsed = now - transfer['started']
            transfer['speed'] = received / elapsed if elapsed > 0 else None

    def transfer_end(self):
        with self._lock:
            self._data['transfer'] = None

    def snapshot(self):
        with self._lock:
            data = copy.deepcopy(self._data)
            data['events'] = list(reversed(self._events))   # newest first
            data['summary'] = list(reversed(self._summary))
        data['now'] = self.clock()
        return data
