"""Simulated tests for the read-only status page (dashboard.py). Not hardware results."""
import contextlib
import http.client
import io
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import dashboard  # noqa: E402
import eos_sync  # noqa: E402
import status  # noqa: E402
from test_eos_sync import TEST_GUID, TEST_NAME  # noqa: E402


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.status = status.Status()
        self.status.update('camera', ip='192.0.2.10', state='awake')
        self.status.event('Camera announced itself')
        self.server = dashboard.start(self.status, 0)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]

    def request(self, path, method='GET', host=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.putrequest(method, path, skip_host=True)
            conn.putheader('Host', f'127.0.0.1:{self.port}' if host is None else host)
            conn.endheaders()
            res = conn.getresponse()
            return res.status, dict(res.getheaders()), res.read()
        finally:
            conn.close()

    def test_binds_to_loopback(self):
        self.assertEqual(self.server.server_address[0], '127.0.0.1')

    def test_refuses_other_bind_addresses(self):
        for host in ('0.0.0.0', '192.0.2.5', ''):
            with self.assertRaises(ValueError):
                dashboard.start(self.status, 0, host=host)

    def test_page_and_assets(self):
        for path, kind in (('/', 'text/html'), ('/app.js', 'text/javascript'), ('/style.css', 'text/css')):
            code, headers, body = self.request(path)
            self.assertEqual(code, 200, path)
            self.assertTrue(headers['Content-Type'].startswith(kind), path)
            self.assertIn("default-src 'none'", headers['Content-Security-Policy'])
            self.assertEqual(headers['Cache-Control'], 'no-store')
            self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
            self.assertTrue(body)
        self.assertNotIn('Python', headers.get('Server', ''))

    def test_status_json_is_the_snapshot(self):
        code, headers, body = self.request('/status.json?t=1')
        self.assertEqual(code, 200)
        self.assertEqual(headers['Content-Type'], 'application/json')
        data = json.loads(body)
        self.assertEqual(data['camera']['ip'], '192.0.2.10')
        self.assertEqual(data['camera']['state'], 'awake')
        self.assertEqual(data['events'][0]['text'], 'Camera announced itself')
        self.assertIsNone(data['card']['media'])

    def test_localhost_names_are_accepted(self):
        for host in ('localhost', f'localhost:{self.port}', f'[::1]:{self.port}', '127.0.0.1'):
            self.assertEqual(self.request('/status.json', host=host)[0], 200, host)

    def test_foreign_host_header_is_refused(self):
        # A rebinding attack arrives on loopback but names the attacker's host.
        for host in ('evil.example', f'evil.example:{self.port}', '127.0.0.1.evil.example', ''):
            code, _, body = self.request('/status.json', host=host)
            self.assertEqual(code, 403, host)
            self.assertNotIn(b'camera', body)

    def test_unknown_path_and_methods(self):
        self.assertEqual(self.request('/../eos_sync.py')[0], 404)
        self.assertEqual(self.request('/web/app.js')[0], 404)
        self.assertEqual(self.request('/status.json', method='POST')[0], 501)
        self.assertEqual(self.request('/status.json', method='DELETE')[0], 501)
        code, _, body = self.request('/status.json', method='HEAD')
        self.assertEqual((code, body), (200, b''))

    def test_reads_do_not_touch_anything_but_the_snapshot(self):
        class OnlySnapshot:
            calls = 0

            def snapshot(self):
                OnlySnapshot.calls += 1
                return {'ok': True}
        server = dashboard.start(OnlySnapshot(), 0)
        try:
            conn = http.client.HTTPConnection('127.0.0.1', server.server_address[1], timeout=5)
            conn.request('GET', '/status.json')
            self.assertEqual(json.loads(conn.getresponse().read()), {'ok': True})
            conn.close()
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(OnlySnapshot.calls, 1)


class KeyTests(unittest.TestCase):
    """Bound to 127.0.0.2 with a key, standing in for a LAN address."""
    KEY = 'placeholder-access-key'

    def setUp(self):
        self.status = status.Status()
        try:
            self.server = dashboard.start(self.status, 0, '127.0.0.2', self.KEY)
        except OSError as exc:
            self.skipTest(f'127.0.0.2 not usable here: {exc}')
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]

    def request(self, path, cookie=None, host=None):
        conn = http.client.HTTPConnection('127.0.0.2', self.port, timeout=5)
        try:
            headers = {'Host': host or f'127.0.0.2:{self.port}'}
            if cookie:
                headers['Cookie'] = cookie
            conn.request('GET', path, headers=headers)
            res = conn.getresponse()
            return res.status, dict(res.getheaders()), res.read()
        finally:
            conn.close()

    def test_without_key_nothing_is_served(self):
        for path in ('/', '/status.json', '/app.js'):
            code, _, body = self.request(path)
            self.assertEqual(code, 401, path)
            self.assertNotIn(b'camera', body)
        self.assertEqual(self.request('/status.json?key=wrong')[0], 401)
        self.assertEqual(self.request('/status.json', cookie=f'{dashboard.COOKIE}=wrong')[0], 401)
        self.assertEqual(self.request('/status.json', cookie='garbage;;==')[0], 401)

    def test_key_link_sets_cookie_and_redirects_to_clean_url(self):
        code, headers, _ = self.request(f'/?key={self.KEY}')
        self.assertEqual(code, 303)
        self.assertEqual(headers['Location'], '/')
        cookie = headers['Set-Cookie']
        self.assertIn('HttpOnly', cookie)
        self.assertIn('SameSite=Strict', cookie)
        value = cookie.split(';', 1)[0]
        self.assertEqual(self.request('/', cookie=value)[0], 200)
        code, _, body = self.request('/status.json', cookie=value)
        self.assertEqual(code, 200)
        self.assertNotIn(self.KEY.encode(), body)

    def test_host_must_be_the_bound_address(self):
        cookie = f'{dashboard.COOKIE}={self.KEY}'
        self.assertEqual(self.request('/status.json', cookie=cookie, host='evil.example')[0], 403)
        self.assertEqual(self.request('/status.json', cookie=cookie, host='192.0.2.77')[0], 403)

    def test_lan_bind_rules(self):
        for host in ('0.0.0.0', 'myhost', '::', '239.255.255.250'):
            with self.assertRaises(ValueError, msg=host):
                dashboard.start(self.status, 0, host, self.KEY)
        with self.assertRaises(ValueError):
            dashboard.start(self.status, 0, '192.0.2.5')          # no key

    def test_key_file_is_private_and_stable(self):
        with tempfile.TemporaryDirectory() as tmp:
            key = dashboard.load_key(tmp)
            self.assertGreaterEqual(len(key), 24)
            self.assertEqual(dashboard.load_key(tmp), key)
            mode = os.stat(os.path.join(tmp, dashboard.KEY_FILE)).st_mode & 0o777
            self.assertEqual(mode, 0o600)


class CliTests(unittest.TestCase):
    def run_cli(self, *extra):
        with mock.patch.object(sys, 'argv', ['eos_sync.py', '--ip', '127.0.0.1', *extra]), \
                contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as cm:
            eos_sync.main()
        return cm.exception.code, err.getvalue()

    def test_port_needs_watch(self):
        code, err = self.run_cli('--list', '--dashboard-port', '8080')
        self.assertEqual(code, 2)
        self.assertIn('needs --watch', err)

    def test_bind_needs_port(self):
        code, err = self.run_cli('--watch', '--dashboard-bind', '192.0.2.5')
        self.assertEqual(code, 2)
        self.assertIn('needs --dashboard-port', err)

    def test_port_range(self):
        for port in ('0', '65536', '-1'):
            code, err = self.run_cli('--watch', '--dashboard-port', port)
            self.assertEqual(code, 2, port)


class ProcessTests(unittest.TestCase):
    def test_watch_serves_status_and_stops_on_sigterm(self):
        """Real process; the camera address is unroutable, so only the startup attempt fails."""
        port = free_port()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(__file__).resolve().parent.parent
            proc = subprocess.Popen(
                [sys.executable, str(root / 'eos_sync.py'), '--watch', '--ip', '192.0.2.1',
                 '--data-dir', tmp, '--guid', TEST_GUID, '--name', TEST_NAME, '--output', tmp,
                 '--backlog', 'skip', '--dashboard-port', str(port)],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                env=dict(os.environ, PYTHONUNBUFFERED='1'))
            try:
                deadline, seen = time.monotonic() + 15, ''
                while 'Watching for camera' not in seen and time.monotonic() < deadline:
                    line = proc.stdout.readline().decode()
                    if not line:
                        break
                    seen += line
                if 'Watching for camera' not in seen:
                    proc.kill()
                    self.skipTest(f'watch mode could not start here: {seen[-300:]}')
                self.assertIn(f'http://127.0.0.1:{port}/', seen)
                conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                conn.request('GET', '/status.json')
                data = json.loads(conn.getresponse().read())
                conn.close()
                self.assertEqual(data['camera']['ip'], '192.0.2.1')
                self.assertIn(data['camera']['state'], ('unknown', 'connecting', 'error'))  # startup attempt racing
                self.assertFalse(data['immich']['enabled'])
                self.assertIsNotNone(data['storage']['free'])
                proc.send_signal(signal.SIGTERM)
                code = proc.wait(timeout=15)
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.stdout.close()
            self.assertEqual(code, 130)
            with self.assertRaises(OSError):      # the port is closed again
                socket.create_connection(('127.0.0.1', port), timeout=2).close()

    def test_busy_port_fails_cleanly(self):
        with socket.socket() as busy, tempfile.TemporaryDirectory() as tmp:
            busy.bind(('127.0.0.1', 0))
            busy.listen()
            root = Path(__file__).resolve().parent.parent
            result = subprocess.run(
                [sys.executable, str(root / 'eos_sync.py'), '--watch', '--ip', '192.0.2.1',
                 '--data-dir', tmp, '--guid', TEST_GUID, '--output', tmp, '--backlog', 'skip',
                 '--dashboard-port', str(busy.getsockname()[1])],
                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 1)
        self.assertIn('cannot serve the status page', result.stderr)
        self.assertNotIn('Traceback', result.stderr)


if __name__ == '__main__':
    unittest.main()
