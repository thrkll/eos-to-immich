"""Minimal Immich API client and upload pass (standard library only).

Endpoints and fields were checked against the Immich v3.4.2 OpenAPI spec:
  GET  /api/server/version          (no auth)
  GET  /api/api-keys/me             (any valid key; lists its permissions)
  POST /api/assets/bulk-upload-check  {assets: [{id, checksum(SHA-1)}]}   asset.upload
  POST /api/assets   multipart: assetData, fileCreatedAt, fileModifiedAt, filename;
                     header x-immich-checksum (SHA-1). 201 created / 200 duplicate.
  GET  /api/albums?name=&isOwned=true   exact-name match                album.read
  POST /api/albums   {albumName}                                        album.create
  PUT  /api/albums/{id}/assets  {ids} -> [{id, success, error}]         albumAsset.create
"""
import hashlib
import http.client
import json
import os
import re
import ssl
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

TIMEOUT = 60
RETRIES = 3
BACKOFF = 2.0          # seconds, doubled per attempt
CHECK_BATCH = 100
CHUNK = 1024 * 1024
ALBUM_BATCH = 500
ALBUM_PERMISSIONS = ('album.read', 'album.create', 'albumAsset.create')


class ImmichError(Exception):
    """A request failed; `transient` errors may succeed when retried."""

    def __init__(self, message, transient=False, network=False):
        super().__init__(message)
        self.transient = transient
        self.network = network  # no HTTP response at all (connection refused, reset, timeout)


class ImmichConfigError(ImmichError):
    """Bad URL, key or permissions: stop the pass instead of retrying files."""


def read_api_key(path):
    try:
        key = Path(path).read_text(encoding='utf-8').strip()
    except FileNotFoundError:
        raise ImmichConfigError(f'Immich API key file not found: {path}') from None
    if not key or any(c.isspace() for c in key):
        raise ImmichConfigError(f'Immich API key file is empty or malformed: {path}')
    if os.name == 'posix' and Path(path).stat().st_mode & 0o077:
        print(f'WARNING: {path} is readable by other users; run: chmod 600 {path}', flush=True)
    return key


def capture_time(ptp_date, fallback_path=None):
    """PTP 'YYYYMMDDThhmmss[.s][Z|±hhmm]' -> ISO 8601 with offset.

    Without a zone the camera clock is taken to be the server's local time.
    """
    match = re.fullmatch(r'(\d{8}T\d{6})(?:\.\d+)?(Z|[+-]\d{4})?', ptp_date or '')
    if match:
        moment = datetime.strptime(match.group(1), '%Y%m%dT%H%M%S')
        zone = match.group(2)
        if zone == 'Z':
            moment = moment.replace(tzinfo=timezone.utc)
        elif zone:
            sign = 1 if zone[0] == '+' else -1
            offset = timedelta(hours=int(zone[1:3]), minutes=int(zone[3:5]))
            moment = moment.replace(tzinfo=timezone(sign * offset))
        else:
            moment = moment.astimezone()  # naive -> local zone
    elif fallback_path is not None:
        moment = datetime.fromtimestamp(Path(fallback_path).stat().st_mtime).astimezone()
    else:
        moment = datetime.now().astimezone()
    return moment.isoformat(timespec='milliseconds')


def file_digests(path):
    sha1, sha256 = hashlib.sha1(), hashlib.sha256()
    with open(path, 'rb') as handle:
        for block in iter(lambda: handle.read(CHUNK), b''):
            sha1.update(block)
            sha256.update(block)
    return sha1.hexdigest(), sha256.hexdigest()


class ImmichClient:
    def __init__(self, base_url, api_key, allow_http=False, timeout=TIMEOUT):
        parts = urlsplit(base_url.strip())
        if parts.scheme not in ('https', 'http') or not parts.hostname:
            raise ImmichConfigError('Immich URL must look like https://photos.example.com')
        if parts.scheme == 'http' and not allow_http:
            raise ImmichConfigError('Refusing plain HTTP (the API key would be sent unencrypted); '
                                    'use https:// or pass --immich-allow-http for a trusted LAN')
        if parts.query or parts.fragment or parts.username:
            raise ImmichConfigError('Immich URL must not contain credentials, query or fragment')
        self.scheme, self.host, self.port = parts.scheme, parts.hostname, parts.port
        path = parts.path.rstrip('/')
        self.prefix = path if path.endswith('/api') else path + '/api'
        self.key, self.timeout = api_key, timeout
        self.context = ssl.create_default_context() if self.scheme == 'https' else None

    def _connection(self):
        if self.scheme == 'https':
            return http.client.HTTPSConnection(self.host, self.port, timeout=self.timeout,
                                               context=self.context)
        return http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)

    def _send(self, method, path, headers, body_parts=(), length=0):
        """Send a request; body_parts yields bytes. Returns (status, parsed JSON or None)."""
        conn = self._connection()
        try:
            conn.putrequest(method, self.prefix + path, skip_accept_encoding=True)
            for name, value in {**headers, 'x-api-key': self.key, 'Accept': 'application/json',
                                'Content-Length': str(length)}.items():
                conn.putheader(name, value)
            conn.endheaders()
            for part in body_parts:
                conn.send(part)
            response = conn.getresponse()
            raw = response.read(1024 * 1024)
            status = response.status
        except (OSError, http.client.HTTPException) as exc:
            raise ImmichError(f'{method} {path}: {type(exc).__name__}: {exc}', transient=True,
                              network=True) from None
        finally:
            conn.close()
        try:
            data = json.loads(raw) if raw else None
        except ValueError:
            data = None
        if status in (401, 403):
            raise ImmichConfigError(f'{method} {path}: HTTP {status} (check the API key and its permissions)')
        if 300 <= status < 400:
            raise ImmichConfigError(f'{method} {path}: unexpected redirect HTTP {status}; check the Immich URL')
        if status == 408 or status == 429 or status >= 500:
            raise ImmichError(f'{method} {path}: HTTP {status}', transient=True)
        if status >= 400:
            detail = data.get('message') if isinstance(data, dict) else None
            raise ImmichError(f'{method} {path}: HTTP {status} {detail or ""}'.strip())
        return status, data

    def _json(self, method, path, payload=None):
        body = b'' if payload is None else json.dumps(payload).encode()
        headers = {'Content-Type': 'application/json'} if payload is not None else {}
        return self._send(method, path, headers, (body,) if body else (), len(body))

    def reachable(self):
        try:
            self.version()
            return True
        except ImmichConfigError:
            raise
        except (ImmichError, KeyError, TypeError):
            return False

    def version(self):
        _, data = self._json('GET', '/server/version')
        return '{major}.{minor}.{patch}'.format(**data)

    def key_info(self):
        """-> (key name, set of permissions); 'all' means every permission."""
        _, data = self._json('GET', '/api-keys/me')
        if not isinstance(data, dict):
            raise ImmichError('Unexpected /api-keys/me response')
        return data.get('name', ''), set(data.get('permissions') or ())

    def check_key(self, albums=False):
        """Fail early unless the key is valid and may upload (and manage albums, if asked)."""
        _, data = self._json('GET', '/api-keys/me')
        permissions = set(data.get('permissions') or ()) if isinstance(data, dict) else set()
        if 'all' not in permissions:
            needed = ('asset.upload',) + (ALBUM_PERMISSIONS if albums else ())
            missing = [p for p in needed if p not in permissions]
            if missing:
                raise ImmichConfigError('The Immich API key lacks the permission(s): ' + ', '.join(missing))
        return data.get('name', '')

    def find_albums(self, name):
        """Albums owned by the key's user whose name is exactly `name`, oldest first."""
        _, data = self._json('GET', '/albums?' + urlencode({'name': name, 'isOwned': 'true'}))
        if not isinstance(data, list):
            raise ImmichError('Unexpected album list response', transient=True)
        found = [a for a in data if isinstance(a, dict) and a.get('albumName') == name and a.get('id')]
        return sorted(found, key=lambda a: a.get('createdAt') or '')

    def create_album(self, name):
        _, data = self._json('POST', '/albums', {'albumName': name})
        if not isinstance(data, dict) or not data.get('id'):
            raise ImmichError('Unexpected create-album response', transient=True)
        return data['id']

    def add_to_album(self, album_id, asset_ids):
        """-> {asset_id: None if now in the album, else the error reason}"""
        _, data = self._json('PUT', f'/albums/{quote(album_id, safe="")}/assets', {'ids': list(asset_ids)})
        try:
            results = {r['id']: r for r in data}
        except (TypeError, KeyError) as exc:
            raise ImmichError(f'Unexpected add-to-album response: {exc!r}', transient=True) from None
        outcome = {}
        for asset_id in asset_ids:
            result = results.get(asset_id)
            if result is None:
                outcome[asset_id] = 'missing from response'
            elif result.get('success') or result.get('error') == 'duplicate':
                outcome[asset_id] = None  # added now, or already there
            else:
                outcome[asset_id] = result.get('errorMessage') or result.get('error') or 'unknown'
        return outcome

    def bulk_check(self, items):
        """items: [(client_id, sha1_hex)] -> {client_id: result dict}"""
        _, data = self._json('POST', '/assets/bulk-upload-check',
                             {'assets': [{'id': i, 'checksum': c} for i, c in items]})
        try:
            return {r['id']: r for r in data['results']}
        except (TypeError, KeyError) as exc:
            raise ImmichError(f'Unexpected bulk-upload-check response: {exc!r}', transient=True) from None

    def upload(self, path, sha1, created_at, filename):
        """Stream one original. Returns (status, asset_id): status is created|duplicate."""
        boundary = uuid.uuid4().hex
        safe_name = filename.replace('"', '_').replace('\r', '_').replace('\n', '_')

        def field(name, value):
            return (f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
                    f'{value}\r\n').encode()

        head = (field('fileCreatedAt', created_at) + field('fileModifiedAt', created_at) +
                field('filename', safe_name) +
                (f'--{boundary}\r\nContent-Disposition: form-data; name="assetData"; '
                 f'filename="{safe_name}"\r\nContent-Type: application/octet-stream\r\n\r\n').encode())
        tail = f'\r\n--{boundary}--\r\n'.encode()
        size = os.path.getsize(path)

        def body():
            yield head
            sent = 0
            with open(path, 'rb') as handle:
                for block in iter(lambda: handle.read(CHUNK), b''):
                    sent += len(block)
                    yield block
            if sent != size:
                raise ImmichError(f'{path} changed size during upload')
            yield tail

        status, data = self._send(
            'POST', '/assets',
            {'Content-Type': f'multipart/form-data; boundary={boundary}', 'x-immich-checksum': sha1},
            body(), len(head) + size + len(tail))
        result = data.get('status') if isinstance(data, dict) else None
        asset_id = data.get('id') if isinstance(data, dict) else None
        if not asset_id or (status, result) not in ((201, 'created'), (200, 'duplicate')):
            raise ImmichError(f'Unexpected upload response: HTTP {status} {result!r}', transient=True)
        return result, asset_id


def check(catalog, client, log=print, day_albums=False):
    """Read-only: verify URL and key, report what an upload pass would do."""
    log(f'Immich {client.version()}: key "{client.check_key(day_albums)}" OK', flush=True)
    rows = [r for r in catalog.pending_uploads() if r['path'] and os.path.isfile(r['path'])]
    present = 0
    for start in range(0, len(rows), CHECK_BATCH):
        batch = rows[start:start + CHECK_BATCH]
        items = [(str(r['id']), r['sha1'] or file_digests(r['path'])[0]) for r in batch]
        results = client.bulk_check(items)
        present += sum(1 for r in results.values() if r.get('reason') == 'duplicate')
    log(f'Immich check: {len(rows)} staged originals pending, {present} of them already in Immich; '
        'nothing uploaded', flush=True)
    if day_albums:
        log(f'Immich check: {len(catalog.pending_album_rows())} uploaded originals not yet in their '
            'day album', flush=True)


def upload_pending(catalog, client, sleep=time.sleep, log=print, day_albums=False):
    """Upload every staged original not yet confirmed by Immich.

    Returns (uploaded, duplicates, failed). Raises ImmichConfigError on auth/config
    problems. Files are never deleted; failures stay pending for the next run.
    """
    log(f'Immich {client.version()}: key "{client.check_key(day_albums)}" OK', flush=True)
    rows = catalog.pending_uploads()
    if not rows:
        log('Immich: nothing to upload', flush=True)
        return 0, 0, 0
    uploaded = duplicates = failed = 0
    ready = []
    for row in rows:
        path = row['path']
        if not path or not os.path.isfile(path):
            catalog.upload_result(row['id'], 'failed', error='staged file is missing')
            failed += 1
            continue
        sha1, sha256 = file_digests(path)
        if sha256 != row['sha256']:
            catalog.upload_result(row['id'], 'failed', error='staged file content changed since download')
            log(f'NOT uploading {path}: content differs from the downloaded original', flush=True)
            failed += 1
            continue
        ready.append((row, sha1))
    found = {}
    for start in range(0, len(ready), CHECK_BATCH):
        batch = ready[start:start + CHECK_BATCH]
        found.update(_retry(lambda: client.bulk_check([(str(r['id']), s) for r, s in batch]), sleep, log))
    for index, (row, sha1) in enumerate(ready):
        result = found.get(str(row['id']), {})
        if result.get('action') == 'reject' and result.get('reason') == 'duplicate' and result.get('assetId'):
            note = 'existing asset is in the Immich trash' if result.get('isTrashed') else None
            catalog.upload_result(row['id'], 'duplicate', result['assetId'], note)
            log(f'Already in Immich: {row["filename"]}', flush=True)
            duplicates += 1
            continue
        if result.get('action') == 'reject':
            catalog.upload_result(row['id'], 'failed', error=f'rejected by Immich: {result.get("reason")}')
            log(f'Immich rejected {row["filename"]}: {result.get("reason")}', flush=True)
            failed += 1
            continue
        log(f'Uploading {row["filename"]}: {row["size"] / 1048576:.2f} MiB', flush=True)
        started = time.monotonic()
        try:
            status, asset_id = _retry(
                lambda: client.upload(row['path'], sha1, capture_time(row['capture_date'], row['path']),
                                      row['filename']), sleep, log)
        except ImmichConfigError:
            raise
        except ImmichError as exc:
            catalog.upload_result(row['id'], 'failed', error=str(exc))
            log(f'Upload failed, will retry next run: {row["filename"]}: {exc}', flush=True)
            failed += 1
            # One file's connection trouble must not block the rest, but an outage should
            # not cost a full retry cycle per remaining file either.
            if exc.network and not client.reachable():
                left = len(ready) - index - 1
                log(f'Immich is unreachable; stopping this pass with {left} more file(s) '
                    'left pending for the next run', flush=True)
                break
            continue
        state = 'uploaded' if status == 'created' else 'duplicate'
        catalog.upload_result(row['id'], state, asset_id)
        elapsed = time.monotonic() - started
        log(f'{"Uploaded" if state == "uploaded" else "Already in Immich"}: {row["filename"]} '
            f'({elapsed:.1f}s)', flush=True)
        if state == 'uploaded':
            uploaded += 1
        else:
            duplicates += 1
    log(f'Immich: {uploaded} uploaded, {duplicates} already present, {failed} failed', flush=True)
    return uploaded, duplicates, failed


def remove_local_copies(catalog, client, log=print, batch_size=CHECK_BATCH):
    """Delete local copies of uploaded originals that Immich has. Returns (removed, kept).

    Each file is hashed again and Immich is asked (bulk-upload-check, the same
    asset.upload permission) whether it has an asset with exactly these bytes. Only a
    'duplicate' answer with an asset ID, not in the trash, deletes the local file.
    Anything else keeps it for the next pass. Camera files are never touched.
    """
    removed = kept = 0
    rows = catalog.removable_rows()
    for start in range(0, len(rows), batch_size):
        batch, digests = [], {}
        for row in rows[start:start + batch_size]:
            path = row['path']
            if not path or not os.path.isfile(path):
                catalog.local_removed(row['id'], 'gone')    # moved or deleted by the user
                continue
            digests[str(row['id'])] = file_digests(path)[0]
            batch.append(row)
        if not batch:
            continue
        results = client.bulk_check(list(digests.items()))
        for row in batch:
            result = results.get(str(row['id'])) or {}
            confirmed = (result.get('action') == 'reject' and result.get('reason') == 'duplicate'
                         and result.get('assetId') and not result.get('isTrashed'))
            if not confirmed:
                kept += 1
                continue
            path = row['path']
            os.unlink(path)
            _fsync_dir(os.path.dirname(path))
            catalog.local_removed(row['id'])
            removed += 1
            try:
                os.rmdir(os.path.dirname(path))     # the day folder, once empty
            except OSError:
                pass
    if removed or kept:
        note = f', {kept} kept (Immich did not confirm them yet)' if kept else ''
        log(f'Freed space: removed {removed} local cop{"y" if removed == 1 else "ies"} '
            f'that Immich has{note}', flush=True)
    return removed, kept


def _fsync_dir(path):
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def album_day(row):
    """Album name for a row: its capture date (camera clock) as YYYY-MM-DD."""
    return capture_time(row['capture_date'], row['path'] if row['path'] and os.path.isfile(row['path'])
                        else None)[:10]


def add_to_day_albums(catalog, client, sleep=time.sleep, log=print):
    """Put every original confirmed in Immich into the album for its capture day.

    Albums are found by exact name among the user's own albums, or created. Returns
    (added, failed). An asset's upload state is never changed here; album failures
    stay pending and are retried on the next pass.
    """
    by_day = {}
    for row in catalog.pending_album_rows():
        by_day.setdefault(album_day(row), []).append(row)
    added = failed = 0
    for day in sorted(by_day):
        rows = by_day[day]
        try:
            outcome = _add_day(catalog, client, day, [r['immich_asset_id'] for r in rows], sleep, log)
        except ImmichConfigError:
            raise
        except ImmichError as exc:
            catalog.album_result([r['id'] for r in rows], 'failed', str(exc))
            log(f'Album {day}: failed, will retry next run: {exc}', flush=True)
            failed += len(rows)
            if exc.network and not client.reachable():
                log('Immich is unreachable; stopping the album pass', flush=True)
                break
            continue
        ok = [r['id'] for r in rows if outcome[r['immich_asset_id']] is None]
        catalog.album_result(ok, 'added')
        for row in rows:
            error = outcome[row['immich_asset_id']]
            if error is not None:
                catalog.album_result([row['id']], 'failed', error)
                log(f'Album {day}: could not add {row["filename"]}: {error}', flush=True)
                failed += 1
        added += len(ok)
        log(f'Album {day}: {len(ok)} added', flush=True)
    if by_day:
        log(f'Immich albums: {added} added, {failed} failed', flush=True)
    return added, failed


def _add_day(catalog, client, day, asset_ids, sleep, log):
    album_id = catalog.album_id(day)
    if album_id:
        try:
            return _add_batches(client, album_id, asset_ids, sleep, log)
        except ImmichError as exc:
            if exc.transient or isinstance(exc, ImmichConfigError):
                raise
            # 400/404: the remembered album was deleted or is no longer ours.
            log(f'Album {day}: remembered album is gone ({exc}); looking it up again', flush=True)
            catalog.forget_album(day)
    existing = _retry(lambda: client.find_albums(day), sleep, log)
    if existing:
        album_id = existing[0]['id']
        if len(existing) > 1:
            log(f'Album {day}: {len(existing)} albums have this name; using the oldest', flush=True)
    else:
        # Not retried: a lost response could otherwise create the album twice.
        album_id = client.create_album(day)
        log(f'Album {day}: created', flush=True)
    catalog.save_album(day, album_id)
    return _add_batches(client, album_id, asset_ids, sleep, log)


def _add_batches(client, album_id, asset_ids, sleep, log):
    outcome = {}
    for start in range(0, len(asset_ids), ALBUM_BATCH):
        batch = asset_ids[start:start + ALBUM_BATCH]
        outcome.update(_retry(lambda: client.add_to_album(album_id, batch), sleep, log))
    return outcome


def _retry(action, sleep, log):
    delay = BACKOFF
    for attempt in range(1, RETRIES + 1):
        try:
            return action()
        except ImmichError as exc:
            if isinstance(exc, ImmichConfigError) or not exc.transient or attempt == RETRIES:
                raise
            log(f'Immich request failed ({exc}); retrying in {delay:.0f}s', flush=True)
            sleep(delay)
            delay *= 2
