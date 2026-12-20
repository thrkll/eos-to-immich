"""Status and setup page, served from a thread of the watch-mode process.

GET requests only read the in-memory status and saved settings; they never contact
the camera or Immich. Changes are JSON POSTs handled by eos_sync's `actions`.

By default there is no password: anyone on the local network may change settings,
and the page says so. A password can be set from the page (PageLock); then the status
and settings are only shown, and changes only made, after logging in. The page's own
files (HTML, scripts, icons) hold no data and stay public, so the login form can load.
Always checked, against other web sites: the Host header must name this server
(DNS rebinding), and changes must come from this page (same Origin, JSON body).
The Immich API key and the password are never sent back.
"""
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import socket
import sys
import threading
import time
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

WEB = Path(__file__).resolve().parent / 'web'
FILES = {'/': ('index.html', 'text/html; charset=utf-8'),
         '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
         '/setup.js': ('setup.js', 'text/javascript; charset=utf-8'),
         '/style.css': ('style.css', 'text/css; charset=utf-8'),
         '/manifest.webmanifest': ('manifest.webmanifest', 'application/manifest+json'),
         '/icon-180.png': ('icon-180.png', 'image/png'),
         '/icon-512.png': ('icon-512.png', 'image/png')}
LOCAL_NAMES = {'127.0.0.1', 'localhost', '[::1]'}
MAX_BODY = 16 * 1024
HEADERS = {
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
    'Referrer-Policy': 'no-referrer',
    'X-Frame-Options': 'DENY',
    'Content-Security-Policy': "default-src 'none'; script-src 'self'; style-src 'self'; "
                               "img-src 'self'; manifest-src 'self'; "
                               "connect-src 'self'; base-uri 'none'; form-action 'none'; "
                               "frame-ancestors 'none'",
}


def _host_name(header):
    """'localhost:8080' -> 'localhost', '[::1]:8080' -> '[::1]'."""
    header = (header or '').strip().lower()
    if header.startswith('['):
        return header[:header.find(']') + 1] if ']' in header else ''
    return header.split(':', 1)[0]


def is_loopback(host):
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def lan_address(towards='192.0.2.1'):
    """This computer's IPv4 address on the route towards `towards` (no packet is sent)."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect((towards, 9))
        return probe.getsockname()[0]
    finally:
        probe.close()


PASSWORD_FILE = 'page-password'
COOKIE = 'eos_session'
ITERATIONS = 300_000


class PageLock:
    """The optional page password, saved as a salted PBKDF2 hash in DATA_DIR/page-password.

    Deleting that file removes the password (the way back if it is forgotten). Logins
    are kept in memory only, so they end when the program restarts.
    """

    def __init__(self, data_dir):
        self.path = Path(data_dir) / PASSWORD_FILE
        self.sessions = set()
        self.guard = threading.Lock()

    def enabled(self):
        return self.path.exists()

    def allowed(self, token):
        if not self.enabled():
            return True
        with self.guard:
            return token in self.sessions

    def _matches(self, password):
        try:
            name, rounds, salt, digest = self.path.read_text(encoding='ascii').strip().split('$')
            expected = bytes.fromhex(digest)
            got = hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(salt), int(rounds))
        except (OSError, ValueError):
            return False            # unreadable: no password matches until the file is removed
        return name == 'pbkdf2-sha256' and hmac.compare_digest(got, expected)

    def _new_session(self):
        token = secrets.token_urlsafe(32)
        with self.guard:
            self.sessions.add(token)
        return token

    def login(self, password):
        """-> a session token, or None (after a pause, to slow down guessing)."""
        if isinstance(password, str) and self._matches(password):
            return self._new_session()
        time.sleep(1)
        return None

    def set(self, password):
        """Save a new password; other logins end. -> a session token for the caller."""
        salt = secrets.token_bytes(16)
        digest = hashlib.pbkdf2_hmac('sha256', password.encode(), salt, ITERATIONS)
        temp = self.path.with_name(PASSWORD_FILE + '.tmp')
        try:
            temp.unlink()           # O_CREAT only applies the mode to a new file
        except FileNotFoundError:
            pass
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='ascii') as handle:
            handle.write(f'pbkdf2-sha256${ITERATIONS}${salt.hex()}${digest.hex()}\n')
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, self.path)
        with self.guard:
            self.sessions.clear()
        return self._new_session()

    def clear(self):
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
        with self.guard:
            self.sessions.clear()


class ActionError(Exception):
    """A change the user asked for could not be made; the message is shown on the page."""

    def __init__(self, message, code=400):
        super().__init__(message)
        self.code = code


def make_handler(status, files, actions=None, extra_hosts=(), lock=None):
    allowed_hosts = LOCAL_NAMES | {h.lower() for h in extra_hosts}

    class Handler(BaseHTTPRequestHandler):
        server_version = 'eos-sync'
        sys_version = ''

        def log_message(self, *args):
            pass                    # requests are not worth a log line every second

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

        def _json(self, code, value):
            return self._send(code, json.dumps(value, separators=(',', ':')).encode(), 'application/json')

        def _host_ok(self):
            return _host_name(self.headers.get('Host')) in allowed_hosts

        def _token(self):
            try:
                morsel = SimpleCookie(self.headers.get('Cookie') or '').get(COOKIE)
            except CookieError:
                return None
            return morsel.value if morsel else None

        def _unlocked(self):
            return lock is None or lock.allowed(self._token())

        def _session(self, code, value, token):
            cookie = f'{COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict'
            body = json.dumps(value, separators=(',', ':')).encode()
            return self._send(code, body, 'application/json', extra=[('Set-Cookie', cookie)])

        def _password(self, payload):
            if lock is None:
                return self._json(404, {'error': 'Not found.'})
            if self.path.partition('?')[0] == '/api/login':
                token = lock.login(payload.get('password'))
                if token is None:
                    return self._json(403, {'error': 'Wrong password.'})
                return self._session(200, {'ok': True}, token)
            if not self._unlocked():
                return self._json(401, {'error': 'Enter the password first.', 'locked': True})
            new = payload.get('password')
            if not isinstance(new, str):
                return self._json(400, {'error': 'Expected a password.'})
            if not new:
                lock.clear()
                status.event('Page password removed', summary=True)
                return self._json(200, {'ok': True, 'password': False})
            if len(new) < 4:
                return self._json(400, {'error': 'Use at least 4 characters.'})
            token = lock.set(new)
            status.event('Page password set', summary=True)
            return self._session(200, {'ok': True, 'password': True}, token)

        def do_GET(self):
            if not self._host_ok():
                return self._send(403, b'Forbidden\n', 'text/plain; charset=utf-8')
            path = self.path.partition('?')[0]
            if path == '/status.json':
                if not self._unlocked():
                    return self._json(401, {'locked': True})
                return self._json(200, status.snapshot())
            if path == '/settings.json' and actions is not None:
                if not self._unlocked():
                    return self._json(200, {'locked': True})
                return self._json(200, dict(actions.view(), password=bool(lock and lock.enabled())))
            if path in files:
                return self._send(200, *files[path])
            return self._send(404, b'Not found\n', 'text/plain; charset=utf-8')

        do_HEAD = do_GET

        def do_POST(self):
            if not self._host_ok():
                return self._json(403, {'error': 'Forbidden.'})
            # Only this page may change things: same origin, JSON (a cross-site form
            # cannot send either; a cross-site script cannot read or set them).
            origin = (self.headers.get('Origin') or '').lower()
            if origin != f'http://{(self.headers.get("Host") or "").lower()}':
                return self._json(403, {'error': 'Changes are only accepted from this page.'})
            if not (self.headers.get('Content-Type') or '').lower().startswith('application/json'):
                return self._json(415, {'error': 'Expected JSON.'})
            try:
                length = int(self.headers.get('Content-Length') or 0)
            except ValueError:
                length = -1
            if not 0 <= length <= MAX_BODY:
                return self._json(413, {'error': 'Request too large.'})
            try:
                payload = json.loads(self.rfile.read(length) or b'{}')
            except ValueError:
                return self._json(400, {'error': 'Invalid JSON.'})
            if not isinstance(payload, dict):
                return self._json(400, {'error': 'Expected a JSON object.'})
            if self.path.partition('?')[0] in ('/api/login', '/api/password'):
                return self._password(payload)
            if not self._unlocked():
                return self._json(401, {'error': 'Enter the password first.', 'locked': True})
            handler = {'/api/immich': 'set_immich', '/api/settings': 'save_settings',
                       '/api/forget-camera': 'forget_camera'}.get(
                self.path.partition('?')[0])
            if actions is None or handler is None:
                return self._json(404, {'error': 'Not found.'})
            try:
                return self._json(200, getattr(actions, handler)(payload))
            except ActionError as exc:
                return self._json(exc.code, {'error': str(exc)})

    return Handler


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], ConnectionError):
            return                  # browser went away mid-response: not an error worth printing
        super().handle_error(request, client_address)


FALLBACK_PORT = 8765


def bind(host, port):
    """Open the listening socket (before dropping root, for port 80). Port 80 that is
    taken or not allowed falls back to FALLBACK_PORT. Returns the unstarted server."""
    check_host(host)
    try:
        return Server((host, port), BaseHTTPRequestHandler)
    except OSError:
        if port != 80:
            raise
        return Server((host, FALLBACK_PORT), BaseHTTPRequestHandler)


def check_host(host):
    """127.0.0.1, or one specific IPv4 address of this computer (not 0.0.0.0)."""
    if host == '127.0.0.1':
        return
    try:
        address = ipaddress.IPv4Address(host)
    except ValueError:
        raise ValueError(f'--dashboard-bind needs an IPv4 address of this computer or auto, '
                         f'not {host!r}') from None
    if address.is_unspecified or address.is_multicast:
        raise ValueError('--dashboard-bind needs one specific address (0.0.0.0 would listen everywhere)')


def start(status, port, host='127.0.0.1', actions=None, names=(), server=None, lock=None):
    """Serve in a daemon thread; returns the server (call shutdown() to stop it).

    host is 127.0.0.1 or one specific IPv4 address of this computer (not 0.0.0.0).
    names: extra host names the page may be opened under (e.g. eos-to-immich.local).
    server: one already opened by bind(); host and port are then taken from it.
    lock: a PageLock, for the optional page password.
    """
    if server is None:
        check_host(host)
        server = Server((host, port), BaseHTTPRequestHandler)
    host = server.server_address[0]
    files = {path: ((WEB / name).read_bytes(), kind) for path, (name, kind) in FILES.items()}
    server.RequestHandlerClass = make_handler(status, files, actions, extra_hosts=(host, *names), lock=lock)
    threading.Thread(target=server.serve_forever, name='dashboard', daemon=True).start()
    return server
