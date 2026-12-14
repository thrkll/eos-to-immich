"""Simulated Immich server (subset of the v3.4.2 API) for upload tests."""
import hashlib
import json
import re
import threading
import uuid
from urllib.parse import parse_qs, urlsplit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KEY = 'test-key-not-real'


def parse_multipart(content_type, body):
    boundary = re.search(r'boundary=([^;]+)', content_type).group(1).encode()
    parts = {}
    for chunk in body.split(b'--' + boundary)[1:]:
        if chunk.startswith(b'--'):
            break
        head, _, data = chunk[2:].partition(b'\r\n\r\n')
        name = re.search(rb'name="([^"]+)"', head).group(1).decode()
        filename = re.search(rb'filename="([^"]+)"', head)
        parts[name] = (data[:-2], filename.group(1).decode() if filename else None)
    return parts


class FakeImmich:
    def __init__(self, permissions=('asset.upload',), faults=(), album_faults=()):
        self.permissions = list(permissions)
        # consumed per POST /api/assets: '500', '400', 'drop' (stored, no response),
        # 'reset' (no response), 'down' (no response to this or any later request)
        self.faults = list(faults)
        self.down = False
        self.assets = {}                 # sha1 -> dict
        self.requests = []               # (method, path, headers)
        self.trashed = set()
        self.albums = {}                 # id -> {'albumName', 'createdAt', 'owned', 'assets': set}
        # consumed per album request (GET/POST /albums, PUT .../assets): '500', 'down'
        self.album_faults = list(album_faults)
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, payload):
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def body(self):
                return self.rfile.read(int(self.headers.get('Content-Length', 0)))

            def unavailable(self):
                if fake.down:
                    self.close_connection = True
                return fake.down

            def authorized(self):
                fake.requests.append((self.command, self.path, dict(self.headers)))
                if self.headers.get('x-api-key') != KEY:
                    self.body()
                    self.reply(401, {'message': 'Invalid API key'})
                    return False
                return True

            def do_GET(self):
                if self.unavailable():
                    return
                if self.path == '/api/server/version':
                    fake.requests.append((self.command, self.path, dict(self.headers)))
                    return self.reply(200, {'major': 3, 'minor': 4, 'patch': 2})
                if not self.authorized():
                    return
                url = urlsplit(self.path)
                if url.path == '/api/albums':
                    if self.album_fault():
                        return
                    query = parse_qs(url.query)
                    name = query.get('name', [None])[0]
                    owned = query.get('isOwned', [None])[0] == 'true'
                    return self.reply(200, [
                        {'id': i, 'albumName': a['albumName'], 'createdAt': a['createdAt'],
                         'assetCount': len(a['assets'])}
                        for i, a in fake.albums.items()
                        if (name is None or a['albumName'] == name) and (a['owned'] or not owned)])
                if self.path == '/api/api-keys/me':
                    return self.reply(200, {'id': str(uuid.uuid4()), 'name': 'eos-test',
                                            'permissions': fake.permissions})
                self.reply(404, {'message': 'not found'})

            def do_POST(self):
                if self.unavailable():
                    return
                if not self.authorized():
                    return
                if self.path == '/api/assets/bulk-upload-check':
                    items = json.loads(self.body())['assets']
                    results = []
                    for item in items:
                        known = fake.assets.get(item['checksum'])
                        if known:
                            results.append({'id': item['id'], 'action': 'reject', 'reason': 'duplicate',
                                            'assetId': known['id'],
                                            'isTrashed': item['checksum'] in fake.trashed})
                        else:
                            results.append({'id': item['id'], 'action': 'accept'})
                    return self.reply(200, {'results': results})
                if self.path == '/api/albums':
                    payload = json.loads(self.body())
                    if self.album_fault():
                        return
                    album_id = fake.add_album(payload['albumName'])
                    return self.reply(201, {'id': album_id, 'albumName': payload['albumName']})
                if self.path == '/api/assets':
                    body = self.body()
                    fault = fake.faults.pop(0) if fake.faults else None
                    if fault == '500':
                        return self.reply(500, {'message': 'boom'})
                    if fault == '400':
                        return self.reply(400, {'message': 'bad request'})
                    if fault in ('reset', 'down'):
                        fake.down = fault == 'down'
                        self.close_connection = True
                        return
                    parts = parse_multipart(self.headers['Content-Type'], body)
                    data, filename = parts['assetData']
                    sha1 = hashlib.sha1(data).hexdigest()
                    if sha1 in fake.assets:
                        return self.reply(200, {'id': fake.assets[sha1]['id'], 'status': 'duplicate'})
                    fake.assets[sha1] = {
                        'id': str(uuid.uuid4()), 'data': data, 'filename': filename,
                        'fields': {k: v[0].decode() for k, v in parts.items() if k != 'assetData'},
                        'checksum_header': self.headers.get('x-immich-checksum')}
                    if fault == 'drop':  # stored, but the response never arrives
                        self.close_connection = True
                        return
                    return self.reply(201, {'id': fake.assets[sha1]['id'], 'status': 'created'})
                self.reply(404, {'message': 'not found'})

            def album_fault(self):
                fault = fake.album_faults.pop(0) if fake.album_faults else None
                if fault == '500':
                    self.reply(500, {'message': 'boom'})
                elif fault == 'down':
                    fake.down = True
                    self.close_connection = True
                return fault is not None

            def do_PUT(self):
                if self.unavailable():
                    return
                if not self.authorized():
                    return
                match = re.fullmatch(r'/api/albums/([^/]+)/assets', self.path)
                if not match:
                    self.body()
                    return self.reply(404, {'message': 'not found'})
                ids = json.loads(self.body())['ids']
                if self.album_fault():
                    return
                album = fake.albums.get(match.group(1))
                if album is None or not album['owned']:
                    return self.reply(400, {'message': 'Not found or no albumAsset.create access'})
                known = {a['id'] for a in fake.assets.values()}
                results = []
                for asset_id in ids:
                    if asset_id in album['assets']:
                        results.append({'id': asset_id, 'success': False, 'error': 'duplicate'})
                    elif asset_id not in known:
                        results.append({'id': asset_id, 'success': False, 'error': 'no_permission'})
                    else:
                        album['assets'].add(asset_id)
                        results.append({'id': asset_id, 'success': True})
                return self.reply(200, results)

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_address[1]}'
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()

    def upload_count(self):
        return sum(1 for m, p, _ in self.requests if m == 'POST' and p == '/api/assets')

    def add_album(self, name, owned=True):
        album_id = str(uuid.uuid4())
        self.albums[album_id] = {'albumName': name, 'createdAt': f'2026-12-14T00:00:{len(self.albums):02d}Z',
                                 'owned': owned, 'assets': set()}
        return album_id

    def album_named(self, name):
        found = [a for a in self.albums.values() if a['albumName'] == name]
        assert len(found) == 1, f'{len(found)} albums named {name}'
        return found[0]

    def album_requests(self):
        return [(m, p) for m, p, _ in self.requests if p.startswith('/api/albums')]
