"""Read-only status page, served from a thread of the watch-mode process.

Requests only read the in-memory status snapshot: they never contact the camera,
the catalog or Immich, and there are no control actions. It binds to loopback by
default. Binding to a LAN address is explicit (--dashboard-bind) and then needs an
access key: the printed link carries it once (?key=), after which the browser keeps
it in a cookie. The Host header is checked as well, so a web page on another site
cannot read the status through DNS rebinding.
"""
import hmac
import ipaddress
import json
import os
import secrets
import sys
import threading
from http.cookies import SimpleCookie
from urllib.parse import parse_qs
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

WEB = Path(__file__).resolve().parent / 'web'
FILES = {'/': ('index.html', 'text/html; charset=utf-8'),
         '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
         '/style.css': ('style.css', 'text/css; charset=utf-8')}
LOCAL_NAMES = {'127.0.0.1', 'localhost', '[::1]'}
COOKIE = 'eos_sync_key'
KEY_FILE = 'dashboard-key'
HEADERS = {
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
    'Referrer-Policy': 'no-referrer',
    'X-Frame-Options': 'DENY',
    'Content-Security-Policy': "default-src 'none'; script-src 'self'; style-src 'self'; "
                               "connect-src 'self'; base-uri 'none'; form-action 'none'; "
                               "frame-ancestors 'none'",
}


def _host_name(header):
    """'localhost:8080' -> 'localhost', '[::1]:8080' -> '[::1]'."""
    header = (header or '').strip().lower()
    if header.startswith('['):
        return header[:header.find(']') + 1] if ']' in header else ''
    return header.split(':', 1)[0]


def load_key(data_dir):
    """Access key for LAN use, created once in DATA_DIR/dashboard-key (mode 600)."""
    path = os.path.join(str(data_dir), KEY_FILE)
    try:
        with open(path) as f:
            key = f.read().strip()
        if key:
            return key
    except FileNotFoundError:
        pass
    os.makedirs(str(data_dir), exist_ok=True)
    key = secrets.token_urlsafe(24)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(key + '\n')
    return key


def is_loopback(host):
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def make_handler(status, files, key=None, extra_hosts=()):
    allowed_hosts = LOCAL_NAMES | set(extra_hosts)

    class Handler(BaseHTTPRequestHandler):
        server_version = 'eos-sync'
        sys_version = ''

        def log_message(self, *args):
            pass                    # requests are not worth a log line every few seconds

        def _send(self, code, body, content_type, extra=()):
            self.send_response(code)
            for name, value in extra:
                self.send_header(name, value)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            for name, value in HEADERS.items():
                self.send_header(name, value)
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(body)

        def _key_ok(self, value):
            return bool(value) and hmac.compare_digest(value.encode(), key.encode())

        def do_GET(self):
            if _host_name(self.headers.get('Host')) not in allowed_hosts:
                return self._send(403, b'Forbidden\n', 'text/plain; charset=utf-8')
            path, _, query = self.path.partition('?')
            if key is not None:
                given = parse_qs(query).get('key', [''])[0]
                if given and self._key_ok(given):
                    # Move the key from the URL into a cookie, then show the clean URL.
                    cookie = f'{COOKIE}={key}; Path=/; HttpOnly; SameSite=Strict; Max-Age=31536000'
                    return self._send(303, b'', 'text/plain; charset=utf-8',
                                      [('Location', path or '/'), ('Set-Cookie', cookie)])
                jar = SimpleCookie()
                try:
                    jar.load(self.headers.get('Cookie', ''))
                except Exception:
                    jar = SimpleCookie()
                if not (COOKIE in jar and self._key_ok(jar[COOKIE].value)):
                    return self._send(401, b'Open the link that eos_sync printed at startup '
                                           b'(it contains the access key).\n', 'text/plain; charset=utf-8')
            if path == '/status.json':
                body = json.dumps(status.snapshot(), separators=(',', ':')).encode()
                return self._send(200, body, 'application/json')
            if path in files:
                return self._send(200, *files[path])
            return self._send(404, b'Not found\n', 'text/plain; charset=utf-8')

        do_HEAD = do_GET

    return Handler


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], ConnectionError):
            return                  # browser went away mid-response: not an error worth printing
        super().handle_error(request, client_address)


def start(status, port, host='127.0.0.1', key=None):
    """Serve in a daemon thread; returns the server (call shutdown() to stop it).

    Anything but 127.0.0.1 must be a specific IPv4 address (not 0.0.0.0) and needs a key.
    """
    if host != '127.0.0.1':
        try:
            address = ipaddress.IPv4Address(host)
        except ValueError:
            raise ValueError(f'--dashboard-bind needs an IPv4 address of this computer, not {host!r}') from None
        if address.is_unspecified or address.is_multicast:
            raise ValueError('--dashboard-bind needs one specific address (0.0.0.0 would listen everywhere)')
        if not address.is_loopback and not key:
            raise ValueError('A LAN-reachable status page needs an access key')
    files = {path: ((WEB / name).read_bytes(), kind) for path, (name, kind) in FILES.items()}
    server = Server((host, port), make_handler(status, files, key, extra_hosts=(host,)))
    threading.Thread(target=server.serve_forever, name='dashboard', daemon=True).start()
    return server
