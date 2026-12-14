"""Simulated Immich server (subset of the v3.4.2 API) for upload tests."""
import hashlib
import json
import re
import threading
import uuid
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
    def __init__(self, permissions=('asset.upload',), faults=()):
        self.permissions = list(permissions)
        # consumed per POST /api/assets: '500', '400', 'drop' (stored, no response),
        # 'reset' (no response), 'down' (no response to this or any later request)
        self.faults = list(faults)
        self.down = False
        self.assets = {}                 # sha1 -> dict
        self.requests = []               # (method, path, headers)
        self.trashed = set()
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
