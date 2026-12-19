#!/usr/bin/env python3
"""Read-only Canon EOS PTP/IP downloader with optional Immich upload. Python 3.9+."""
import argparse
import datetime
import errno
import hashlib
import io
import json
import os
import random
import select
import shutil
import signal
import socket
import sqlite3
import struct
import sys
import time
import uuid
from collections import Counter
from pathlib import Path

import compat
import config
import dashboard
import mdns
import setup_flow
import immich
import status as status_mod
import watch
from catalog import STATE_FILE, Catalog

NAME = 'EOS-Immich'
OK = 0x2001              # PTP response: OK
UNKNOWN_SIZE = 0xFFFFFFFFFFFFFFFF   # PTP: length not reported (data phase, storage space)
MIB = 1024 * 1024
JPEG = {'.jpg', '.jpeg', '.hif', '.heif', '.heic'}   # 'jpeg' also covers HEIF (newer bodies)
RAW = {'.cr2', '.cr3'}
VIDEO = {'.mp4', '.mov'}
MEDIA = JPEG | RAW | VIDEO
KINDS = {'jpeg': JPEG, 'raw': RAW, 'video': VIDEO}


def included(args):
    """File extensions this run downloads (--include; all kinds by default)."""
    return set().union(*(KINDS[k] for k in getattr(args, 'include', None) or KINDS))


def parse_include(text):
    kinds = [k.strip().lower() for k in text.split(',') if k.strip()]
    bad = [k for k in kinds if k not in KINDS]
    if bad or not kinds:
        raise argparse.ArgumentTypeError('use a comma-separated list of jpeg, raw, video')
    return sorted(set(kinds))


IDENTITY_FILE = 'identity.json'
DISCOVER_TIMEOUT = 180   # seconds a one-shot run waits for the camera to announce itself
IO_TIMEOUT = 60   # seconds without data before a session counts as lost (camera out of range)
# Watch mode keeps the session open after a sync while the camera is in use: new shots
# appear in GetObjectHandles within one poll (EOS 80D, 2026-12-17). Polling keeps the
# camera awake, so the session closes after FOLLOW_QUIET seconds without a new shot.
FOLLOW_INTERVAL = 5.0
FOLLOW_QUIET = 60.0
FOLLOW_IO_TIMEOUT = 10   # an idle camera that went off or out of range is noticed this fast


def fsync_dir(path):
    """Make a rename/link in directory `path` durable (no-op where unsupported)."""
    if hasattr(os, 'O_DIRECTORY'):
        fd = os.open(path, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def load_identity(data_dir, guid=None, name=None):
    """Return the persistent (guid, name) for this installation.

    The first run saves the given identity (to keep an existing pairing) or a
    new random one. Later runs reuse it; a conflicting --guid/--name is refused
    so a working pairing is never replaced by accident.
    """
    path = Path(data_dir) / IDENTITY_FILE
    if guid is not None:
        guid = str(uuid.UUID(guid))  # ValueError on malformed input
    if name is not None and (not name or '\0' in name):
        raise ValueError('Client name must be non-empty text')
    if path.exists():
        try:
            saved = json.loads(path.read_text(encoding='utf-8'))
            saved_guid, saved_name = str(uuid.UUID(saved['guid'])), saved['name']
        except (KeyError, TypeError, AttributeError) as exc:
            raise ValueError(f'Invalid identity file {path}: {exc!r}') from exc
        if not isinstance(saved_name, str) or not saved_name or '\0' in saved_name:
            raise ValueError(f'Invalid client name in {path}')
        if guid is not None and guid != saved_guid:
            raise ValueError(f'--guid differs from the saved identity in {path}; '
                             'move that file away deliberately to change pairing')
        if name is not None and name != saved_name:
            raise ValueError(f'--name differs from the saved identity in {path}')
        return saved_guid, saved_name
    identity = {'guid': guid or str(uuid.uuid4()), 'name': name or NAME}
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f'.{IDENTITY_FILE}.{os.getpid()}.tmp')
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(identity, handle, indent=2)
            handle.write('\n')
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temp, path)  # fails instead of overwriting an existing identity
    finally:
        temp.unlink()
    fsync_dir(path.parent)
    origin = 'Saved given' if guid else 'Created new'
    print(f'{origin} client identity "{identity["name"]}" in {path}', flush=True)
    return identity['guid'], identity['name']


def read_exact(sock, size):
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(min(size - len(data), MIB))
        if not chunk:
            raise ConnectionError('Camera closed the connection')
        data.extend(chunk)
    return bytes(data)


def send(sock, kind, body=b''):
    sock.sendall(struct.pack('<II', 8 + len(body), kind) + body)


def header(sock):
    size, kind = struct.unpack('<II', read_exact(sock, 8))
    if size < 8:
        raise ValueError('Invalid PTP/IP packet length')
    return kind, size - 8


def small_packet(sock):
    kind, size = header(sock)
    if size > MIB:
        raise ValueError('Unexpected large handshake packet')
    return kind, read_exact(sock, size)


BUSY = 0x2019            # PTP Device Busy
BUSY_RETRIES = (2, 4, 8) # seconds; some bodies (2000D in community reports) are busy right after connecting


class PTPError(RuntimeError):
    def __init__(self, opcode, code):
        super().__init__(f'PTP 0x{opcode:04X}: response 0x{code:04X}')
        self.opcode, self.code = opcode, code


def ack_name(body):
    """The name the camera gives itself in its Init Command Ack (after connection number and GUID)."""
    raw = body[20:]
    end = next((i for i in range(0, len(raw) - 1, 2) if raw[i:i + 2] == b'\0\0'), len(raw) - len(raw) % 2)
    return raw[:end].decode('utf-16le', 'replace').strip() or None


class Camera:
    def __init__(self, host, guid, name, sleep=time.sleep):
        self.host, self.guid, self.name = host, guid, name
        self.sleep = sleep
        self.camera_name = None
        self.cmd = self.evt = None
        self.tx = 0
        self.opened = False

    def connect(self):
        self.cmd = socket.create_connection((self.host, 15740), timeout=5)
        self.cmd.settimeout(IO_TIMEOUT)
        send(self.cmd, 1, uuid.UUID(self.guid).bytes_le +
             (self.name + '\0').encode('utf-16le') + struct.pack('<I', 65536))
        kind, body = small_packet(self.cmd)
        if kind != 2:
            raise ConnectionError(f'Command channel rejected: packet {kind}, {body.hex()}')
        self.camera_name = ack_name(body)
        self.evt = socket.create_connection((self.host, 15740), timeout=5)
        self.evt.settimeout(15)
        send(self.evt, 3, body[:4])
        kind, _ = small_packet(self.evt)
        if kind != 4:
            raise ConnectionError(f'Event channel rejected: packet {kind}')
        for wait in BUSY_RETRIES + (None,):
            try:
                self.op(0x1002, 1)
                break
            except PTPError as exc:
                if exc.code != BUSY or wait is None:
                    raise
                print(f'Camera busy; opening the session again in {wait} s', flush=True)
                self.sleep(wait)
        self.opened = True
        print('SESSION OPEN', flush=True)

    def op(self, opcode, *params, sink=None):
        tx = self.tx
        self.tx += 1
        send(self.cmd, 6, struct.pack('<IHI', 1, opcode, tx) +
             b''.join(struct.pack('<I', p) for p in params))
        data = io.BytesIO() if sink is None else sink
        total = 0
        expected = None
        while True:
            kind, length = header(self.cmd)
            if kind in (10, 12):
                if length < 4:
                    raise ValueError('Invalid data packet')
                packet_tx, = struct.unpack('<I', read_exact(self.cmd, 4))
                if packet_tx != tx:
                    raise ValueError('Data transaction mismatch')
                remaining = length - 4
                if sink is None and total + remaining > 32 * MIB:
                    raise ValueError('Metadata exceeds 32 MiB')
                while remaining:
                    chunk = read_exact(self.cmd, min(remaining, MIB))
                    data.write(chunk)
                    remaining -= len(chunk)
                    total += len(chunk)
                continue
            if length > MIB:
                raise ValueError('Unexpected control packet size')
            body = read_exact(self.cmd, length)
            if kind == 9:
                packet_tx, expected = struct.unpack_from('<IQ', body)
                if packet_tx != tx:
                    raise ValueError('StartData transaction mismatch')
            elif kind == 7:
                code, packet_tx = struct.unpack_from('<HI', body)
                if packet_tx != tx:
                    raise ValueError('Response transaction mismatch')
                if code != OK:
                    raise PTPError(opcode, code)
                if expected is not None and expected != UNKNOWN_SIZE and total != expected:
                    raise ValueError(f'Data length mismatch: {total} != {expected}')
                return data.getvalue() if sink is None else total
            elif kind == 13:
                send(self.cmd, 14)
            else:
                raise ValueError(f'Unexpected packet type {kind}')

    def event_signal(self):
        """Without blocking: 'closed' if the camera closed the event channel, the bytes it
        sent there if any, else None. Reads only what the camera already sent."""
        if self.evt is None or not select.select([self.evt], [], [], 0)[0]:
            return None
        data = self.evt.recv(4096)
        return data if data else 'closed'

    def close(self, graceful=True):
        try:
            if self.opened and graceful:
                self.op(0x1003)
        finally:
            self.opened = False
            for sock in (self.evt, self.cmd):
                if sock is not None:
                    sock.close()


def _u16_array(data, offset):
    count, = struct.unpack_from('<I', data, offset)
    offset += 4
    return set(struct.unpack_from(f'<{count}H', data, offset)), offset + 2 * count


def device_info(data):
    """Manufacturer, model, firmware version and supported operations from a DeviceInfo
    dataset. The serial number that follows is deliberately not read."""
    offset = 8
    _, offset = ptp_string(data, offset)                 # vendor extension description
    offset += 2                                           # functional mode
    operations, offset = _u16_array(data, offset)
    for _ in range(4):                                    # events, properties, capture/image formats
        _, offset = _u16_array(data, offset)
    manufacturer, offset = ptp_string(data, offset)
    model, offset = ptp_string(data, offset)
    version, _ = ptp_string(data, offset)
    return {'manufacturer': manufacturer or None, 'model': model or None,
            'firmware': version or None, 'operations': operations}


def storage_info(data):
    """Capacity and free space in bytes from a StorageInfo dataset (None when unreported)."""
    capacity, free = struct.unpack_from('<QQ', data, 6)
    return {'capacity': None if capacity in (0, UNKNOWN_SIZE) else capacity,
            'free': None if free == UNKNOWN_SIZE else free}


def camera_details(camera):
    """Optional details (model, firmware, card space): whatever this camera answers.

    Each query runs only if the camera lists it as supported, and any refusal or odd
    answer just leaves that detail out; it never ends the session. A camera that does
    not answer at all raises as for any other operation."""
    details, operations = {}, None
    try:
        info = device_info(camera.op(0x1001))
        operations = info.pop('operations')
        details.update({k: v for k, v in info.items() if v})
    except (PTPError, ValueError, struct.error):
        pass
    if operations is None or 0x1005 in operations:
        cards = []
        try:
            for storage in uints(camera.op(0x1004)):
                cards.append(storage_info(camera.op(0x1005, storage)))
        except (PTPError, ValueError, struct.error):
            cards = []
        known = [c for c in cards if c['capacity'] and c['free'] is not None]
        if known:
            details['card_capacity'] = sum(c['capacity'] for c in known)
            details['card_free'] = sum(c['free'] for c in known)
    return details


def uints(data):
    count, = struct.unpack_from('<I', data)
    if len(data) != 4 + count * 4:
        raise ValueError('Invalid PTP array length')
    return struct.unpack_from(f'<{count}I', data, 4)


def ptp_string(data, offset):
    if offset >= len(data):
        return '', offset
    count = data[offset]
    end = offset + 1 + 2 * count
    if end > len(data):
        raise ValueError('Invalid PTP string')
    return data[offset + 1:end].decode('utf-16le').rstrip('\0'), end


def metadata(data):
    name, offset = ptp_string(data, 52)
    date, _ = ptp_string(data, offset)
    size, = struct.unpack_from('<I', data, 8)
    parent, = struct.unpack_from('<I', data, 38)
    return name, size, parent, date


class HashingSink:
    """File-like sink for Camera.op that hashes bytes as they are written."""

    def __init__(self, target, progress=None):
        self.target, self.digest, self.sha1 = target, hashlib.sha256(), hashlib.sha1()
        self.progress, self.received = progress, 0

    def write(self, chunk):
        self.digest.update(chunk)
        self.sha1.update(chunk)
        written = self.target.write(chunk)
        self.received += len(chunk)
        if self.progress is not None:
            self.progress(self.received)
        return written


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for block in iter(lambda: handle.read(MIB), b''):
            digest.update(block)
    return digest.hexdigest()


def download(camera, handle, size, path, progress=None):
    """Stream an original to `path`.part, flush it to disk and verify its length."""
    partial = path.with_name(path.name + '.part')
    with partial.open('wb') as target:
        sink = HashingSink(target, progress)
        count = camera.op(0x1009, handle, sink=sink)
        target.flush()
        os.fsync(target.fileno())
    if count != size:
        raise ValueError(f'File size mismatch: {count} != {size}; retained {partial}')
    return partial, sink.digest.hexdigest(), sink.sha1.hexdigest()


def publish(partial, path, sha256):
    """Atomically move a verified download into place without ever overwriting.

    Returns (final_path, created). An identical existing file is adopted; a different
    one is kept and the new original is published as `stem~<sha8>.ext`.
    """
    candidates = (path, path.with_name(f'{path.stem}~{sha256[:8]}{path.suffix}'))
    for target in candidates:
        if target.exists():
            if file_sha256(target) == sha256:
                partial.unlink()
                return target, False
            continue
        try:
            os.link(partial, target)  # fails rather than replacing a file
        except FileExistsError:
            raise
        except OSError as exc:  # filesystems without hard links
            if exc.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.ENOTSUP, errno.EXDEV) \
                    or target.exists():
                raise
            os.replace(partial, target)
        else:
            partial.unlink()
        fsync_dir(target.parent)
        return target, True
    raise FileExistsError(f'Different files already exist at {candidates[0]} and {candidates[1]}; '
                          f'retained {partial}')


SPOT_CHECKS = 8            # newest cached handles re-inspected every session (plus as many random ones)
FULL_SCAN_DAYS = 7         # inspect every object at least this often, cache or not


def backlog_choice_needed(catalog, args):
    """True when a whole-card run has no recorded decision about the media already on the card."""
    return (not args.list and not args.file and not args.limit and not getattr(args, 'backlog', None)
            and catalog.get_meta('baseline') is None)


BACKLOG_HELP = ('No decision yet about the media already on the card. Run once with --backlog skip '
                '(only shots taken from now on are downloaded) or --backlog download (download '
                'everything on the card).')


def _full_scan_due(catalog):
    last = catalog.get_meta('full_scan')
    if last is None:
        return True
    try:
        return time.time() - float(last) > FULL_SCAN_DAYS * 86400
    except ValueError:
        return True


def fetch(camera, catalog, args, st, storage, handle, info, min_free):
    """Download one original into staging. Returns 'downloaded', 'present' or 'low_disk'."""
    name, size, parent, date = info
    key = (storage, parent, name, size, date)
    # Folder identity prevents collisions when Canon wraps filenames.
    date_key = ''.join(c for c in date[:8] if c.isascii() and c.isalnum()) or 'undated'
    folder = args.output / f'{storage:08x}-{parent:08x}' / date_key
    folder.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(folder).free - size < min_free:
        return 'low_disk'
    print(f'Downloading {name}: {size / 1048576:.2f} MiB', flush=True)
    start = time.monotonic()
    previous = st.snapshot()['camera']['state']
    st.update('camera', state='downloading')
    st.transfer_start(name, size)
    try:
        catalog.downloading(key)
        partial, sha256, sha1 = download(camera, handle, size, folder / name, st.transfer_progress)
        path, created = publish(partial, folder / name, sha256)
        catalog.staged(key, path.resolve(), sha256, sha1)
        st.replace('local', catalog.counts())     # waiting-to-upload count, live
    except BaseException as exc:
        catalog.failed(key, 'interrupted' if isinstance(exc, KeyboardInterrupt)
                       else f'{type(exc).__name__}: {exc}')
        st.event(f'Download of {name} stopped; it is retried on the next session')
        raise
    finally:
        st.transfer_end()
        st.update('camera', state=previous)
    elapsed = time.monotonic() - start
    if not created:
        print(f'Already present (identical content): {path}', flush=True)
        return 'present'
    if path.name != name:
        print(f'WARNING: a different file already exists at {folder / name}; '
              f'saved this original as {path.name}', flush=True)
    print(f'Saved {path} ({elapsed:.1f}s, {size / 1048576 / max(elapsed, .001):.2f} MiB/s)', flush=True)
    st.event(f'Downloaded {name} ({size / 1048576:.1f} MiB)')
    if size >= MIB and elapsed > 0:      # small files say little about speed
        st.update('stats', speed=size / elapsed)
    return 'downloaded'


def _to_copy(catalog, storage, info, args):
    """True if this object will be downloaded: a wanted kind, not copied or set aside before."""
    name, size, parent, date = info
    if not wanted(name, size, args):
        return False
    row = catalog.get((storage, parent, name, size, date))
    return row is None or row['state'] not in ('staged', 'skipped')


def _dequeue(st):
    queued = st.snapshot()['session'].get('queued') or 0
    st.update('session', queued=max(0, queued - 1))


def check_name(name):
    """Refuse a camera filename that could leave the download folder."""
    if '/' in name or '\\' in name or name in ('.', '..'):
        raise ValueError('Unsafe camera filename')


def wanted(name, size, args):
    """A media file of a kind this run downloads (--include)."""
    if not name or not size:
        return False
    suffix = Path(name).suffix.lower()
    if suffix not in MEDIA or suffix not in included(args):
        return False
    check_name(name)
    return True


def camera_gone(exc):
    """True if exc means the camera stopped answering (off, out of range), not a local problem."""
    if isinstance(exc, (PTPError, ValueError, struct.error, socket.timeout, TimeoutError, ConnectionError)):
        return True
    return isinstance(exc, OSError) and exc.errno in (
        errno.ETIMEDOUT, errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EHOSTDOWN, errno.ENETDOWN, errno.EPIPE)


CLOCK_WINDOW = 600   # a shot found at connect is used only if the card was fully known this recently


def clock_offset(capture_date, earliest, latest=None):
    """Camera clock minus UTC, in seconds, from a shot taken between earliest and latest (epoch).

    The camera records local time without a zone, so this includes its time zone (whole
    hours, which the page sets aside). Within the hour the answer is the offset nearest
    zero that fits the window, so a wide window can only understate the error, never
    invent one. None if the date is unparseable."""
    latest = earliest if latest is None else latest
    try:
        taken = datetime.datetime.strptime(capture_date[:15], '%Y%m%dT%H%M%S')
    except (TypeError, ValueError):
        return None
    stamp = taken.replace(tzinfo=datetime.timezone.utc).timestamp()
    low, high = stamp - latest, stamp - earliest
    hours = round((low + high) / 2 / 3600) * 3600
    low, high = low - hours, high - hours
    return round(hours + (low if low > 0 else high if high < 0 else 0))


def follow(camera, catalog, args, st, seen, after_new, min_free, clock=None, sleep=None):
    """Keep the open session while the camera is in use and copy each new shot.

    seen: {storage: set of handles} from the sync. Every FOLLOW_INTERVAL seconds the
    handle list is read again (GetStorageIDs, GetObjectHandles); new handles are
    inspected and downloaded, then after_new() runs (the upload pass). Returns after
    FOLLOW_QUIET seconds without a new shot. If handles disappear (files deleted, card
    changed) it returns at once, leaving that to the next full sync. A camera that goes
    off or out of range raises (socket timeout after FOLLOW_IO_TIMEOUT).
    Returns (number downloaded, low_disk).
    """
    clock, sleep = clock or time.monotonic, sleep or time.sleep
    camera.cmd.settimeout(FOLLOW_IO_TIMEOUT)
    st.update('camera', state='watching')
    st.event('Watching for new photos while the camera is on')
    quiet_until, total = clock() + FOLLOW_QUIET, 0
    listed_before = getattr(args, 'card_known_at', None)   # new shots were taken after this
    while clock() < quiet_until:
        sleep(FOLLOW_INTERVAL)
        notice = camera.event_signal()
        if notice == 'closed':
            raise ConnectionError('the camera closed the connection')
        if notice:
            # Not seen on the 80D so far; logged to learn what other bodies send.
            print(f'Camera sent on the event channel: {notice[:64].hex()}', flush=True)
        new, seen_at = [], time.time()
        for storage in uints(camera.op(0x1004)):
            handles = set(uints(camera.op(0x1007, storage, 0, 0)))
            before = seen.get(storage)
            if before is None or before - handles:
                print('The card changed while connected; the next session checks it fully', flush=True)
                return total, False
            new += [(storage, h) for h in sorted(handles - before)]
            seen[storage] = handles
        args.card_known_at = seen_at
        earliest, listed_before = listed_before, seen_at
        if not new:
            continue
        quiet_until = clock() + FOLLOW_QUIET
        got = 0
        infos = []
        for storage, handle in new:
            info = metadata(camera.op(0x1008, handle))
            catalog.save_handles(storage, seen[storage], {handle: info})
            if _to_copy(catalog, storage, info, args):
                infos.append((storage, handle, info))
        st.update('session', queued=len(infos))
        for storage, handle, info in infos:
            date = info[3]
            result = fetch(camera, catalog, args, st, storage, handle, info, min_free)
            _dequeue(st)
            if result == 'low_disk':
                return total + got, True
            got += result == 'downloaded'
            # Taken between the previous listing and this one; a long gap (a big copy) says little.
            offset = (clock_offset(date, earliest, seen_at)
                      if earliest and 0 <= seen_at - earliest <= CLOCK_WINDOW else None)
            if offset is not None:
                st.update('camera', clock_offset=offset)
        if got:
            total += got
            st.update('session', downloaded=st.snapshot()['session']['downloaded'] + got)
            st.event(f'{got} new file{"s" if got != 1 else ""} from the camera', summary=True)
            after_new()
            st.update('camera', state='watching')
    print(f'No new photos for {FOLLOW_QUIET:.0f} s; closing the session so the camera can sleep', flush=True)
    return total, False


def sync(args):
    st = getattr(args, 'status', None) or status_mod.Status()
    camera = Camera(args.ip, args.guid, args.name)
    catalog = None if args.list else Catalog(Path(args.data_dir) / STATE_FILE)
    backlog = getattr(args, 'backlog', None)
    min_free = int(args.min_free_gb * 1024 ** 3)
    success = low_disk = completed = False
    downloaded = skipped = scanned = inspected = cache_hits = media = objects = 0
    marked = []                    # media on the card at setup, recorded as skipped
    seen = {}                      # storage -> handles listed in this session
    matched = False
    cache_failed = False           # a cached handle described a different object
    types = Counter()              # file extensions seen this session (compatibility report)
    details = {}                   # optional camera details (camera_details)
    error = None
    try:
        if catalog is not None and backlog_choice_needed(catalog, args):
            raise ValueError(BACKLOG_HELP)
        baseline = catalog is not None and catalog.get_meta('baseline') is None and backlog == 'skip'
        redo_skipped = catalog is not None and backlog == 'download'
        use_cache = catalog is not None and not _full_scan_due(catalog)
        st.update('camera', state='connecting', last_session=time.time())
        st.replace('session', {'downloaded': 0, 'present': 0, 'queued': 0})
        camera.connect()
        details = camera_details(camera)
        name = details.get('model') or camera.camera_name
        if name:
            print(f'Connected to {name}' + (f' (firmware {details["firmware"]})' if details.get('firmware') else ''),
                  flush=True)
        st.update('camera', state='scanning', model=name, firmware=details.get('firmware'))
        st.update('card', capacity=details.get('card_capacity'), free=details.get('card_free'))

        def inspect(handle):
            nonlocal inspected
            inspected += 1
            if inspected % 100 == 0:
                print(f'Inspected {inspected} objects', flush=True)
            return metadata(camera.op(0x1008, handle))

        listed_at, newest = time.time(), None   # newest: capture date of the newest handle not seen before
        for storage in uints(camera.op(0x1004)):
            all_handles = uints(camera.op(0x1007, storage, 0, 0))
            handles = sorted(all_handles, reverse=True)
            objects += len(all_handles)
            print(f'Storage 0x{storage:08X}: {len(handles)} objects', flush=True)
            if args.limit:
                handles = handles[:args.limit]
            cache = catalog.cached_handles(storage) if use_cache else {}
            known, reset = {}, not use_cache
            present = set(all_handles)
            seen[storage] = present
            if any(h not in present for h in cache):
                # Deleted in the camera, or a different card: renumbering is possible either way.
                print('Objects known from earlier sessions are gone (card changed or files deleted); '
                      'inspecting every object', flush=True)
                cache, reset = {}, True
            if cache:
                cached = [h for h in handles if h in cache]
                sample = cached[:SPOT_CHECKS] + random.sample(
                    cached[SPOT_CHECKS:], min(SPOT_CHECKS, len(cached[SPOT_CHECKS:])))
                for handle in sample:
                    info = inspect(handle)
                    known[handle] = info
                    if info != cache[handle]:
                        print(f'Handle 0x{handle:08X} now describes a different object; '
                              'inspecting every object', flush=True)
                        cache, cache_failed, reset = {}, True, True
                        known = {handle: info}
                        break
            if cache and not (args.list or args.file or baseline):
                # Inspect new handles first, so the page can count what is still to copy.
                for handle in handles:
                    if handle not in cache and handle not in known:
                        known[handle] = inspect(handle)
                queued = sum(1 for h in handles if h not in cache and _to_copy(catalog, storage, known[h], args))
                st.update('session', queued=queued)
            try:
                for handle in handles:
                    scanned += 1
                    info = known.get(handle) or cache.get(handle)
                    from_cache = handle not in known and info is not None
                    if info is None:
                        info = known[handle] = inspect(handle)
                    if cache and handle not in cache and info[3] and (newest is None or info[3] > newest):
                        newest = info[3]
                    while True:
                        name, size, parent, date = info
                        if not name or Path(name).suffix.lower() not in MEDIA or not size:
                            action = None
                        elif args.file and name.casefold() != args.file.casefold():
                            action = None
                        elif args.list:
                            action = 'list'
                        else:
                            check_name(name)
                            key = (storage, parent, name, size, date)
                            row = catalog.get(key)
                            state = row['state'] if row is not None else None
                            if state == 'staged':
                                action = 'present'
                            elif state == 'skipped' and not redo_skipped and not args.file:
                                action = 'ignore'
                            elif baseline and not args.file:
                                action = 'mark'
                            elif Path(name).suffix.lower() not in included(args) \
                                    and not args.file:
                                action = None
                            else:
                                action = 'download'
                        if action == 'download' and from_cache:
                            fresh = known[handle] = inspect(handle)  # never download on cached metadata alone
                            from_cache = False
                            if fresh != info:
                                print(f'Handle 0x{handle:08X} now describes a different object; '
                                      'inspecting every remaining object', flush=True)
                                cache, cache_failed = {}, True
                                info = fresh
                                continue
                        break
                    cache_hits += from_cache
                    if name and size:
                        suffix = Path(name).suffix.lower()
                        types[suffix or '(none)'] += 1
                        media += suffix in MEDIA
                    if action is None or action == 'ignore':
                        continue
                    matched = True
                    if action == 'list':
                        print(f'{name}  {size:,} bytes  {date}', flush=True)
                        continue
                    if action == 'mark':
                        marked.append(key)
                        continue
                    if action == 'present':
                        skipped += 1
                        st.update('session', present=skipped)
                        if args.file:
                            print(f'Already downloaded: {row["path"]}', flush=True)
                            break
                        continue
                    result = fetch(camera, catalog, args, st, storage, handle, info, min_free)
                    _dequeue(st)
                    if result == 'low_disk':
                        low_disk = True
                        break
                    if result == 'downloaded':
                        downloaded += 1
                    else:
                        skipped += 1
                    st.update('session', downloaded=downloaded, present=skipped)
                    if args.file:
                        break
            finally:
                if catalog is not None:
                    if marked:
                        catalog.skip_existing(marked)
                    catalog.save_handles(storage, present, known, reset=reset or cache_failed)
            if low_disk or (args.file and matched and not args.list):
                break
        if args.file and not matched:
            print('Requested file not found in inspected objects.', flush=True)
        success = completed = True
        whole_card = not (args.limit or args.file or low_disk)
        known_at = getattr(args, 'card_known_at', None)
        if newest and known_at and not cache_failed and 0 < listed_at - known_at <= CLOCK_WINDOW:
            # A new shot since the card was last fully listed, minutes ago: taken in that window.
            offset = clock_offset(newest, known_at, listed_at)
            if offset is not None:
                st.update('camera', clock_offset=offset)
        if whole_card:
            args.card_known_at = listed_at
        if not args.file:
            other = {k: v for k, v in types.items() if k not in MEDIA}
            card = st.snapshot()['card']
            st.replace('card', {'objects': objects, 'media': media, 'complete': whole_card,
                                'as_of': time.time(), 'other': other,
                                'capacity': card.get('capacity'), 'free': card.get('free')})
            if other:
                print('Not copied (file type not supported): '
                      + ', '.join(f'{v} {k}' for k, v in sorted(other.items())), flush=True)
        if catalog is not None:
            if cache_failed:
                catalog.set_meta('full_scan', None)  # next session inspects everything
            elif whole_card and not cache_hits:
                catalog.set_meta('full_scan', str(time.time()))
            if whole_card and backlog and catalog.get_meta('baseline') is None:
                catalog.set_meta('baseline', backlog)
        st.event(f'Camera session finished: {downloaded} downloaded')
        st.event(f'{downloaded} new file{"s" if downloaded != 1 else ""} from the camera'
                 if downloaded else 'No new photos on the camera', summary=True)
        print(f'Finished: {scanned} objects ({inspected} inspected, {cache_hits} known from '
              f'earlier sessions), {downloaded} downloaded, {skipped} already present'
              + (f', {len(marked)} already on the card at setup (not downloaded)' if baseline else ''),
              flush=True)
        after_new = getattr(args, 'follow', None)
        if after_new is not None and catalog is not None and not (args.list or args.file or low_disk):
            try:
                if downloaded:
                    after_new()     # upload what this sync copied before watching for more
                low_disk = follow(camera, catalog, args, st, seen, after_new, min_free,
                                  getattr(args, 'follow_clock', None), getattr(args, 'follow_sleep', None))[1]
            except (OSError, ValueError, RuntimeError, struct.error) as exc:
                if not camera_gone(exc):
                    raise           # e.g. disk full: a real error, shown as such
                # Switched off or out of range while we watched: normal, not a failed sync.
                print(f'Camera stopped answering ({exc}); session ended', flush=True)
                st.event('The camera went off or out of range; the session ended')
                success = False      # no CloseSession: it would wait for a timeout
    except BaseException as exc:
        error = f'{type(exc).__name__}: {exc}'
        raise
    finally:
        st.update('session', queued=0)
        fields = {'camera_name': camera.camera_name, 'model': details.get('model'),
                  'firmware': details.get('firmware'), 'card_space_reported': 'card_free' in details,
                  'last_session': 'ok' if completed else 'failed', 'last_error': error}
        if types and not (args.limit or args.file):
            fields['extensions'] = dict(types)
        if not args.list and (camera.camera_name or error or completed):
            compat.record(args.data_dir, **fields)
        try:
            camera.close(graceful=success)
        finally:
            if catalog is not None:
                catalog.close()
    if low_disk:
        raise OSError(f'Stopped downloading: less than {args.min_free_gb:g} GiB would remain free '
                      f'under {args.output}')


def run_immich(args):
    """Upload pass, independent of the camera session. Returns number of failed files."""
    client = immich.ImmichClient(args.immich_url, immich.read_api_key(args.immich_key_file),
                                 allow_http=args.immich_allow_http)
    catalog = Catalog(Path(args.data_dir) / STATE_FILE)
    try:
        if args.immich_check:
            immich.check(catalog, client, day_albums=args.immich_day_albums)
            return 0
        failed = immich.upload_pending(catalog, client, day_albums=args.immich_day_albums)[2]
        if args.immich_day_albums:
            failed += immich.add_to_day_albums(catalog, client)[1]
        if getattr(args, 'delete_after_upload', False):
            immich.remove_local_copies(catalog, client)
        return failed
    finally:
        catalog.close()


def _terminate(signum, frame):
    raise KeyboardInterrupt


def main():
    """Run the CLI; Ctrl-C and SIGTERM stop it cleanly with exit code 130."""
    previous = signal.signal(signal.SIGTERM, _terminate)
    try:
        _main()
    except KeyboardInterrupt:
        print('Interrupted. Incomplete downloads are kept as .part files and pending uploads '
              'stay pending; both are retried on the next run.', file=sys.stderr, flush=True)
        sys.exit(130)
    finally:
        signal.signal(signal.SIGTERM, previous)


def _main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ip', help='Camera IP address. Without it the camera is found from its Wi-Fi '
                             'announcement and remembered in DATA_DIR/camera.json')
    parser.add_argument('--data-dir', type=Path, default=Path('data'),
                        help='Persistent state directory: client identity, catalog, API key (default: ./data)')
    parser.add_argument('--guid', help='Use this client GUID on first run, e.g. an existing pairing (keep private)')
    parser.add_argument('--name', help=f'Client name shown on the camera on first run (default: {NAME})')
    parser.add_argument('--output', type=Path, default=Path('downloads'))
    parser.add_argument('--limit', type=int, default=0, help='Inspect at most N handles per storage; 0 = all')
    parser.add_argument('--file', help='Download only a given filename')
    parser.add_argument('--list', action='store_true', help='List metadata without downloading')
    parser.add_argument('--compat-report', action='store_true',
                        help='Print what the camera reported in the last session (model name, '
                             'announced services, file types) for a compatibility report, and exit')
    parser.add_argument('--include', type=parse_include, metavar='KINDS',
                        help='What to download, comma-separated: jpeg, raw, video (default: all three)')
    parser.add_argument('--min-free-gb', type=float, default=2.0,
                        help='Stop downloading before free space under --output drops below this (default: 2)')
    parser.add_argument('--backlog', choices=('skip', 'download'),
                        help='What to do with media already on the card the first time the whole card '
                             'is synced: skip it (only newer shots are downloaded) or download it. '
                             'Required once; later, "download" also fetches what was skipped')
    parser.add_argument('--watch', action='store_true',
                        help='Keep running: sync each time the camera announces itself on the LAN '
                             '(SSDP, listen only; nothing is sent until it does), then upload')
    parser.add_argument('--dashboard-port', type=int,
                        help='With --watch: serve the status and setup page at http://127.0.0.1:PORT/ '
                             '(this computer only; it never contacts the camera)')
    parser.add_argument('--dashboard-bind', default='127.0.0.1', metavar='ADDR',
                        help='Serve the page on this address of this computer instead, or "auto" for its '
                             'LAN address (also announced as eos-to-immich.local). Anyone on the local '
                             'network can then open the page and change the settings: no password')
    immich_group = parser.add_argument_group('Immich upload')
    immich_group.add_argument('--immich-url', help='Immich base URL, e.g. https://photos.example.com; '
                                                   'enables uploading staged originals after the camera session')
    immich_group.add_argument('--immich-key-file', type=Path,
                              help='File containing the Immich API key (default: DATA_DIR/immich-api-key)')
    immich_group.add_argument('--immich-allow-http', action=argparse.BooleanOptionalAction, default=False,
                              help='Allow a plain http:// Immich URL (trusted LAN only)')
    immich_group.add_argument('--immich-day-albums', action=argparse.BooleanOptionalAction, default=False,
                              help='Also add each original to an Immich album named after its capture date '
                                   '(YYYY-MM-DD); the album is created if the user has none of that name')
    immich_group.add_argument('--upload-only', action='store_true',
                              help='Skip the camera; only upload already staged originals')
    immich_group.add_argument('--immich-check', action='store_true',
                              help='Skip the camera; verify URL and key and report pending uploads without uploading')
    immich_group.add_argument('--delete-after-upload', action=argparse.BooleanOptionalAction, default=False,
                              help='Free space: delete the local copy of an original once Immich confirms it '
                                   'has an asset with exactly those bytes (never deletes anything on the camera)')
    # Saved settings (DATA_DIR/config.json, written by the setup page) are the defaults;
    # options on the command line override them.
    early, _ = parser.parse_known_args()
    try:
        saved = config.load(early.data_dir)
    except ValueError as exc:
        parser.error(str(exc))
    if 'output' in saved:
        saved['output'] = Path(saved['output'])
    if 'min_free_gb' in saved:
        saved['min_free_gb'] = float(saved['min_free_gb'])
    parser.set_defaults(**saved)
    args = parser.parse_args()
    args.explicit = config.explicit_options(parser)
    if args.compat_report:
        print(compat.report(args.data_dir), flush=True)
        return
    if args.limit < 0:
        parser.error('--limit must be nonnegative')
    if args.min_free_gb < 0:
        parser.error('--min-free-gb must be nonnegative')
    use_camera = not (args.upload_only or args.immich_check)
    if (args.upload_only or args.immich_check) and not args.immich_url:
        parser.error('--upload-only and --immich-check need --immich-url')
    if args.immich_key_file is None:
        args.immich_key_file = args.data_dir / 'immich-api-key'
    if args.watch and (args.list or args.file or not use_camera):
        parser.error('--watch cannot be combined with --list, --file, --upload-only or --immich-check')
    if args.dashboard_port is not None and not args.watch:
        parser.error('--dashboard-port needs --watch')
    if args.dashboard_bind != '127.0.0.1' and args.dashboard_port is None:
        parser.error('--dashboard-bind needs --dashboard-port')
    if args.dashboard_port is not None and not 0 < args.dashboard_port < 65536:
        parser.error('--dashboard-port must be between 1 and 65535')
    if args.watch and args.dashboard_port:
        # Open the page's port first: port 80 needs root, which is given up right after.
        bind = args.dashboard_bind
        try:
            if bind == 'auto':
                bind = dashboard.lan_address(_camera_hint(args))
            args.web_server = dashboard.bind(bind, args.dashboard_port)
        except (OSError, ValueError) as exc:
            print(f'FAILED: cannot serve the page on {bind}:{args.dashboard_port}: {exc}',
                  file=sys.stderr, flush=True)
            parser.exit(1)
    drop_privileges(args.data_dir)
    lock = watch.InstanceLock(args.data_dir)
    try:
        lock.__enter__()
    except (RuntimeError, OSError) as exc:
        print(f'FAILED: {exc}', file=sys.stderr, flush=True)
        parser.exit(1)
    if use_camera and not args.list:
        catalog = Catalog(args.data_dir / STATE_FILE)
        try:
            needed = backlog_choice_needed(catalog, args)
        finally:
            catalog.close()
        if needed and not (args.watch and args.dashboard_port):   # the setup page asks instead
            lock.__exit__()
            parser.error(BACKLOG_HELP)
    try:
        if args.watch:
            run_watch(args)
            return
        failures = []
        if use_camera and not oneshot_camera_pass(args):
            failures.append('camera')
        if args.immich_url and not args.list and not upload_pass(args):
            failures.append('upload')
    finally:
        lock.__exit__()
    if failures:
        parser.exit(1)


def _status(args):
    if getattr(args, 'status', None) is None:
        args.status = status_mod.Status()
    return args.status


def refresh_status(args):
    """Local totals and free space for the status page (worker side, never the camera)."""
    st = _status(args)
    try:
        catalog = Catalog(Path(args.data_dir) / STATE_FILE)
        try:
            st.replace('local', catalog.counts())
            stats = catalog.stats(time.time())
        finally:
            catalog.close()
        kinds = {}
        for ext, n in stats.pop('extensions').items():
            kind = next((k for k, exts in KINDS.items() if '.' + ext in exts), 'other')
            kinds[kind] = kinds.get(kind, 0) + n
        st.update('stats', kinds=kinds, **stats)
    except (OSError, sqlite3.Error):
        pass
    try:
        free = shutil.disk_usage(args.output if Path(args.output).exists() else args.data_dir).free
    except OSError:
        free = None
    st.replace('storage', {'free': free, 'min_free': int(args.min_free_gb * 1024 ** 3),
                           'as_of': time.time()})
    if getattr(args, 'watch', False):
        st.replace('setup', setup_state(args))


def _camera_hint(args):
    """An address on the camera's network, to find this computer's LAN address."""
    if args.ip:
        return args.ip
    try:
        return watch.CameraAddress.load(args.data_dir).ip or '192.0.2.1'
    except ValueError:
        return '192.0.2.1'


def drop_privileges(data_dir):
    """Started as root (the container, for port 80): continue as the owner of DATA_DIR,
    so every file written belongs to the user who made the folder."""
    if os.name != 'posix' or os.geteuid() != 0:
        return
    path = Path(data_dir).resolve()
    while not path.exists() and path != path.parent:
        path = path.parent
    owner = path.stat()
    if owner.st_uid == 0:
        print(f'Note: running as root, because {path} belongs to root. Create the data and download '
              'folders as your own user to have the files owned by you.', flush=True)
        return
    os.setgroups([])
    os.setgid(owner.st_gid)
    os.setuid(owner.st_uid)
    print(f'Running as user {owner.st_uid}:{owner.st_gid}, the owner of {path}', flush=True)


def reload_settings(args):
    """Watch mode: pick up settings saved from the page since the last pass."""
    explicit = getattr(args, 'explicit', None)
    if explicit is None:
        return
    try:
        config.apply(args, config.load(args.data_dir), explicit)
    except ValueError as exc:
        print(f'FAILED: {exc}; keeping the previous settings', file=sys.stderr, flush=True)


def count_pass(args):
    """First session before the backlog decision: pairs (approve on the camera) and counts the card.

    Only GetStorageIDs and GetObjectHandles: nothing is inspected or downloaded.
    """
    st = _status(args)
    camera = Camera(args.ip, args.guid, args.name)
    st.update('camera', state='connecting', last_session=time.time())
    ok = False
    try:
        camera.connect()
        objects = sum(len(uints(camera.op(0x1007, storage, 0, 0))) for storage in uints(camera.op(0x1004)))
        ok = True
    finally:
        camera.close(graceful=ok)
    st.update('card', objects=objects, media=None, complete=True, as_of=time.time())
    st.event('Camera connected', summary=True)


def camera_pass(args):
    """One camera session. Returns True on success; failures are reported, not raised."""
    st = _status(args)
    reload_settings(args)
    try:
        args.guid, args.name = load_identity(args.data_dir, args.guid, args.name)
        catalog = Catalog(Path(args.data_dir) / STATE_FILE)
        try:
            first = not args.list and backlog_choice_needed(catalog, args)
        finally:
            catalog.close()
        if first and args.watch and getattr(args, 'dashboard_port', None):
            count_pass(args)
        else:
            sync(args)
        _mark_paired(args)
        st.update('camera', state='idle', last_success=time.time(), last_error=None)
        return True
    except (OSError, ValueError, RuntimeError, struct.error, sqlite3.Error) as exc:
        print(f'FAILED: {exc}', file=sys.stderr, flush=True)
        st.update('camera', state='error', last_error=str(exc))
        st.event(f'Camera session failed: {exc}')
        return False
    finally:
        refresh_status(args)


def _camera_log(msg):
    print(f'{time.strftime("%Y-%m-%d %H:%M:%S")} {msg}', flush=True)


def _wait_for_announcement(camera, timeout):
    try:
        sock = watch.open_listener()
    except OSError as exc:
        print(f'FAILED: cannot listen for the camera on UDP port {watch.SSDP_PORT}: {exc}',
              file=sys.stderr, flush=True)
        return False
    try:
        found = watch.discover(camera, watch.receiver(sock), timeout)
    finally:
        sock.close()
    if not found:
        print(f'FAILED: no camera announced itself within {timeout:.0f} s. Is its Wi-Fi on, in '
              'smartphone mode, on the same network as this computer?', file=sys.stderr, flush=True)
        return False
    time.sleep(watch.SETTLE)
    return True


def oneshot_camera_pass(args):
    """camera_pass() at --ip, the remembered address or a discovered one.

    Without --ip: with no remembered address, wait for the camera to announce itself;
    if the remembered address fails, wait for an announcement and try once more (the
    camera may have a new address, or have been asleep).
    """
    try:
        camera = watch.CameraAddress.load(args.data_dir, args.ip, log=_camera_log)
    except ValueError as exc:
        print(f'FAILED: {exc}', file=sys.stderr, flush=True)
        return False
    remembered = camera.ip is not None and not args.ip
    if camera.ip is None:
        _camera_log(f'Looking for the camera (up to {DISCOVER_TIMEOUT // 60} min): switch it on with its '
                    'smartphone Wi-Fi connection, or wake it with a half-press of the shutter button')
        if not _wait_for_announcement(camera, DISCOVER_TIMEOUT):
            return False
    explicit, args.ip = args.ip, camera.ip
    if camera_pass(args):
        return True
    if explicit or not remembered:
        return False    # --ip, or the camera has just announced itself: nothing to look for
    _camera_log(f'Could not reach the camera at {camera.ip}; waiting for it to announce itself '
                f'(up to {DISCOVER_TIMEOUT // 60} min, half-press the shutter button to wake it)')
    if not _wait_for_announcement(camera, DISCOVER_TIMEOUT):
        return False
    args.ip = camera.ip
    return camera_pass(args)


def _mark_paired(args):
    catalog = Catalog(Path(args.data_dir) / STATE_FILE)
    try:
        if catalog.get_meta('paired') is None:
            catalog.set_meta('paired', str(time.time()))
    finally:
        catalog.close()


def setup_state(args):
    """What the setup page still needs: Immich, a paired camera, the backlog decision."""
    try:
        catalog = Catalog(Path(args.data_dir) / STATE_FILE)
        try:
            paired = catalog.get_meta('paired') is not None or catalog.get_meta('baseline') is not None
            decided = catalog.get_meta('baseline') or getattr(args, 'backlog', None)
        finally:
            catalog.close()
    except (OSError, sqlite3.Error):
        paired, decided = False, None
    immich_ready = bool(args.immich_url) and Path(args.immich_key_file).exists()
    return {'immich': immich_ready, 'paired': paired, 'backlog': decided,
            'complete': immich_ready and paired and bool(decided)}


def _backed_up(args):
    local = _status(args).snapshot()['local'] or {}
    return local.get('uploaded', 0) + local.get('duplicate', 0)


def upload_pass(args):
    """One Immich pass. Returns True when every file was uploaded or already present."""
    st = _status(args)
    reload_settings(args)
    st.update('immich', enabled=bool(args.immich_url))
    if not args.immich_url:
        return True
    refresh_status(args)
    before = _backed_up(args)
    st.update('immich', state='uploading')
    try:
        failed = run_immich(args)
    except (immich.ImmichError, OSError, ValueError, sqlite3.Error) as exc:
        print(f'FAILED: Immich: {exc}', file=sys.stderr, flush=True)
        st.update('immich', state='error', last_pass=time.time(), last_error=str(exc))
        st.event(f'Immich upload failed: {exc}')
        st.event("Couldn't reach Immich. Will retry.", summary=True)
        refresh_status(args)
        return False
    now = time.time()
    if failed:
        st.update('immich', state='failures', last_pass=now,
                  last_error=f'{failed} file(s) failed; retried on the next pass')
        st.event(f'Immich: {failed} file(s) failed; retried on the next pass')
    else:
        st.update('immich', state='ok', last_pass=now, last_success=now, last_error=None)
    refresh_status(args)
    done = _backed_up(args) - before
    if done:
        st.event(f'{done} file{"s" if done != 1 else ""} backed up to Immich', summary=True)
    if failed:
        st.event(f"{failed} file{'s' if failed != 1 else ''} not uploaded. Will retry.", summary=True)
    return not failed


def run_watch(args):
    """Sync on every camera wake until Ctrl-C/SIGTERM (handled by main())."""
    st = _status(args)
    st.update('immich', enabled=bool(args.immich_url))
    refresh_status(args)

    def log(msg):
        print(f'{time.strftime("%Y-%m-%d %H:%M:%S")} {msg}', flush=True)
        st.event(msg)

    server = responder = None
    watcher_box, forget_box = [], []
    if getattr(args, 'web_server', None) is not None:
        bind, port = args.web_server.server_address[:2]
        names = ()
        if not dashboard.is_loopback(bind):
            names = (mdns.NAME, socket.gethostname().lower(), socket.gethostname().lower() + '.local')
        actions = setup_flow.Actions(args.data_dir, args.explicit, st,
                                     request_sync=lambda: watcher_box and watcher_box[0].request(),
                                     forget_camera=lambda: forget_box and forget_box[0]())
        lock = dashboard.PageLock(args.data_dir)
        server = dashboard.start(st, port, actions=actions, names=names, server=args.web_server, lock=lock)
        suffix = '' if port == 80 else f':{port}'
        if names:
            try:
                responder = mdns.Responder(bind).start()
            except OSError as exc:
                log(f'Could not announce {mdns.NAME} ({exc}); use the address instead')
            log(f'Open http://{mdns.NAME}{suffix} or http://{bind}{suffix} on a phone or computer on '
                'this network. ' + ('Settings are protected by the page password.' if lock.enabled() else
                                    'No password: anyone on the network can open it and change the settings '
                                    '(you can set a password on the page).'))
        else:
            log(f'Status page: http://{bind}{suffix}/')
    try:
        try:
            camera = watch.CameraAddress.load(args.data_dir, args.ip, log=log)
        except ValueError as exc:
            print(f'FAILED: {exc}', file=sys.stderr, flush=True)
            sys.exit(1)
        st.update('camera', ip=camera.ip)

        def forget():
            camera.ip = camera.uuid = None    # adopt the next Canon camera that announces itself
            if 'backlog' not in args.explicit:
                args.backlog = None           # ask again about the new card
        forget_box.append(forget)

        args.follow = lambda: upload_pass(args)   # keep watching while the camera is in use

        def sync_camera():
            args.ip = camera.ip
            st.update('camera', ip=camera.ip)
            return camera_pass(args)

        sock = watch.open_listener()
        try:
            watcher = watch.Watcher(camera, sync_camera, lambda: upload_pass(args), watch.receiver(sock),
                                    log=log, status=st,
                                    on_services=lambda names: compat.record(args.data_dir, services=names))
            watcher_box.append(watcher)
            watcher.run()
        finally:
            sock.close()
    finally:
        if responder is not None:
            responder.stop()
        if server is not None:
            server.shutdown()
            server.server_close()

if __name__ == '__main__':
    main()
