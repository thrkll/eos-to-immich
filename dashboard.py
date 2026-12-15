"""Read-only status page, served from a thread of the watch-mode process.

Requests only read the in-memory status snapshot: they never contact the camera,
the catalog or Immich, and there are no control actions. It binds to loopback
only; the Host header is checked as well, so a web page on another site cannot
read the status through DNS rebinding.
"""
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

WEB = Path(__file__).resolve().parent / 'web'
FILES = {'/': ('index.html', 'text/html; charset=utf-8'),
         '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
         '/style.css': ('style.css', 'text/css; charset=utf-8')}
LOCAL_NAMES = {'127.0.0.1', 'localhost', '[::1]'}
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


def make_handler(status, files):
    class Handler(BaseHTTPRequestHandler):
        server_version = 'eos-sync'
        sys_version = ''

        def log_message(self, *args):
            pass                    # requests are not worth a log line every few seconds

        def _send(self, code, body, content_type):
            self.send_response(code)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            for name, value in HEADERS.items():
                self.send_header(name, value)
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(body)

        def do_GET(self):
            if _host_name(self.headers.get('Host')) not in LOCAL_NAMES:
                return self._send(403, b'Forbidden\n', 'text/plain; charset=utf-8')
            path = self.path.split('?', 1)[0]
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


def start(status, port, host='127.0.0.1'):
    """Serve in a daemon thread; returns the server (call shutdown() to stop it)."""
    if host != '127.0.0.1':
        raise ValueError('The dashboard only binds to loopback (127.0.0.1)')
    files = {path: ((WEB / name).read_bytes(), kind) for path, (name, kind) in FILES.items()}
    server = Server((host, port), make_handler(status, files))
    threading.Thread(target=server.serve_forever, name='dashboard', daemon=True).start()
    return server
