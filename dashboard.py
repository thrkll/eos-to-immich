"""Status and setup page, served from a thread of the watch-mode process.

GET requests only read the in-memory status snapshot and the saved settings: they
never contact the camera, the catalog or Immich. Changes (setup and settings) are
JSON POSTs handled by an `actions` object supplied by eos_sync.

Access: it binds to loopback by default. A LAN address is explicit
(--dashboard-bind ADDR or auto). There is no password, by the maintainer's
decision (2026-12-17): anyone on the local network can open the page and change
the settings, and the page says so. Two checks stay, because they protect against
web sites rather than people on the network: the Host header must name this
server (so a site cannot reach it through DNS rebinding), and every change must
come from this page itself (same Origin, JSON body), so a site open in the
user's browser cannot change settings behind their back. The Immich API key is
write-only: no response ever contains it.
"""
import ipaddress
import json
import socket
import sys
import threading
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


class ActionError(Exception):
    """A change the user asked for could not be made; the message is shown on the page."""

    def __init__(self, message, code=400):
        super().__init__(message)
        self.code = code


def make_handler(status, files, actions=None, extra_hosts=()):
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

        def do_GET(self):
            if not self._host_ok():
                return self._send(403, b'Forbidden\n', 'text/plain; charset=utf-8')
            path = self.path.partition('?')[0]
            if path == '/status.json':
                return self._json(200, status.snapshot())
            if path == '/settings.json' and actions is not None:
                return self._json(200, actions.view())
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
            handler = {'/api/immich': 'set_immich', '/api/settings': 'save_settings'}.get(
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


def start(status, port, host='127.0.0.1', actions=None, names=(), server=None):
    """Serve in a daemon thread; returns the server (call shutdown() to stop it).

    host is 127.0.0.1 or one specific IPv4 address of this computer (not 0.0.0.0).
    names: extra host names the page may be opened under (e.g. eos-to-immich.local).
    server: one already opened by bind(); host and port are then taken from it.
    """
    if server is None:
        check_host(host)
        server = Server((host, port), BaseHTTPRequestHandler)
    host = server.server_address[0]
    files = {path: ((WEB / name).read_bytes(), kind) for path, (name, kind) in FILES.items()}
    server.RequestHandlerClass = make_handler(status, files, actions, extra_hosts=(host, *names))
    threading.Thread(target=server.serve_forever, name='dashboard', daemon=True).start()
    return server
