"""Simulated tests for the status and setup page (dashboard.py). Not hardware results."""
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
        for host in ('0.0.0.0', 'myhost', ''):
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
        self.assertEqual(self.request('/status.json', method='POST')[0], 403)   # no Origin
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


class FakeActions:
    def __init__(self):
        self.calls = []

    def view(self):
        return {'settings': {'include': ['jpeg']}, 'immich_key_saved': True}

    def set_immich(self, payload):
        self.calls.append(('immich', payload))
        if payload.get('key') == 'bad':
            raise dashboard.ActionError('Immich did not accept this API key.')
        return {'ok': True}

    def save_settings(self, payload):
        self.calls.append(('settings', payload))
        return {'ok': True}


class LanTests(unittest.TestCase):
    """Bound to 127.0.0.2 with a page name, standing in for a LAN address. No password."""

    def setUp(self):
        self.status = status.Status()
        self.actions = FakeActions()
        try:
            self.server = dashboard.start(self.status, 0, '127.0.0.2', self.actions, names=('eos-to-immich.local',))
        except OSError as exc:
            self.skipTest(f'127.0.0.2 not usable here: {exc}')
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]
        self.host = f'127.0.0.2:{self.port}'

    def request(self, path, method='GET', host=None, body=None, headers=None):
        conn = http.client.HTTPConnection('127.0.0.2', self.port, timeout=5)
        try:
            all_headers = {'Host': host or self.host, **(headers or {})}
            conn.request(method, path, body=body, headers=all_headers)
            res = conn.getresponse()
            return res.status, dict(res.getheaders()), res.read()
        finally:
            conn.close()

    def post(self, path, payload, origin='same', content_type='application/json', host=None):
        headers = {'Content-Type': content_type}
        if origin == 'same':
            headers['Origin'] = f'http://{host or self.host}'
        elif origin:
            headers['Origin'] = origin
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        code, _, raw = self.request(path, 'POST', host, body, headers)
        return code, json.loads(raw) if raw else None

    def test_page_is_open_on_the_lan_address_and_name(self):
        for host in (self.host, f'eos-to-immich.local:{self.port}', 'EOS-to-Immich.local'):
            self.assertEqual(self.request('/status.json', host=host)[0], 200, host)
        code, _, body = self.request('/settings.json')
        self.assertEqual((code, json.loads(body)['settings']), (200, {'include': ['jpeg']}))

    def test_host_must_name_this_server(self):
        for host in ('evil.example', '192.0.2.77', f'eos-to-immich.local.evil.example:{self.port}'):
            self.assertEqual(self.request('/status.json', host=host)[0], 403, host)
            self.assertEqual(self.post('/api/settings', {}, host=host)[0], 403, host)
        self.assertEqual(self.actions.calls, [])

    def test_changes_only_from_this_page(self):
        cases = [(None, 'application/json', 403), ('http://evil.example', 'application/json', 403),
                 (f'https://{self.host}', 'application/json', 403), ('null', 'application/json', 403),
                 ('same', 'text/plain', 415), ('same', 'application/x-www-form-urlencoded', 415)]
        for origin, kind, expected in cases:
            code, body = self.post('/api/settings', {'include': ['raw']}, origin, kind)
            self.assertEqual(code, expected, (origin, kind))
            self.assertIn('error', body)
        self.assertEqual(self.actions.calls, [])

    def test_bad_bodies(self):
        self.assertEqual(self.post('/api/settings', b'{not json')[0], 400)
        self.assertEqual(self.post('/api/settings', [1, 2])[0], 400)
        self.assertEqual(self.post('/api/settings', b'x' * (dashboard.MAX_BODY + 1))[0], 413)
        self.assertEqual(self.post('/api/reboot', {})[0], 404)
        self.assertEqual(self.actions.calls, [])

    def test_actions_run_and_errors_are_shown(self):
        self.assertEqual(self.post('/api/settings', {'include': ['raw']}), (200, {'ok': True}))
        code, body = self.post('/api/immich', {'url': 'http://x', 'key': 'bad'})
        self.assertEqual((code, body), (400, {'error': 'Immich did not accept this API key.'}))
        self.assertEqual([c[0] for c in self.actions.calls], ['settings', 'immich'])

    def test_bind_rules(self):
        for host in ('0.0.0.0', 'myhost', '::', '239.255.255.250'):
            with self.assertRaises(ValueError, msg=host):
                dashboard.start(self.status, 0, host)

    def test_lan_address_is_an_ipv4_address(self):
        import ipaddress
        ipaddress.IPv4Address(dashboard.lan_address('127.0.0.1'))


class PasswordTests(LanTests):
    """The optional page password (the LanTests above also run here, with none set)."""

    def setUp(self):
        self.data = tempfile.TemporaryDirectory()
        self.addCleanup(self.data.cleanup)
        self.lock = dashboard.PageLock(self.data.name)
        self.status = status.Status()
        self.actions = FakeActions()
        try:
            self.server = dashboard.start(self.status, 0, '127.0.0.2', self.actions, lock=self.lock)
        except OSError as exc:
            self.skipTest(f'127.0.0.2 not usable here: {exc}')
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]
        self.host = f'127.0.0.2:{self.port}'
        patcher = mock.patch('dashboard.time.sleep')
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_page_is_open_on_the_lan_address_and_name(self):
        self.assertEqual(self.request('/status.json')[0], 200)

    def session_post(self, path, payload, cookie):
        headers = {'Content-Type': 'application/json', 'Origin': f'http://{self.host}'}
        if cookie:
            headers['Cookie'] = cookie
        code, hdrs, raw = self.request(path, 'POST', None, json.dumps(payload).encode(), headers)
        return code, json.loads(raw), hdrs.get('Set-Cookie', '').split(';')[0]

    def settings(self, cookie=None):
        return json.loads(self.request('/settings.json', headers={'Cookie': cookie} if cookie else {})[2])

    def test_no_password_by_default(self):
        self.assertIs(self.settings()['password'], False)
        self.assertEqual(self.post('/api/settings', {'include': ['raw']}), (200, {'ok': True}))

    def test_password_locks_the_status_and_settings_but_not_the_page_files(self):
        code, body, cookie = self.session_post('/api/password', {'password': 'hunter22'}, None)
        self.assertEqual((code, body['password']), (200, True))
        self.assertTrue(cookie.startswith(dashboard.COOKIE + '='))
        stored = Path(self.data.name, dashboard.PASSWORD_FILE)
        self.assertEqual(stored.stat().st_mode & 0o777, 0o600)
        self.assertNotIn('hunter22', stored.read_text())
        # The one who set it stays logged in; anyone else gets only the page itself.
        self.assertIs(self.settings(cookie)['password'], True)
        self.assertEqual(self.request('/status.json', headers={'Cookie': cookie})[0], 200)
        self.assertEqual(self.settings(), {'locked': True})
        code, _, body = self.request('/status.json')
        self.assertEqual((code, json.loads(body)), (401, {'locked': True}))
        for path in ('/', '/app.js', '/setup.js', '/style.css', '/icon-180.png'):
            self.assertEqual(self.request(path)[0], 200, path)
        for path in ('/api/settings', '/api/immich', '/api/forget-camera', '/api/password'):
            code, body = self.post(path, {'password': ''} if path == '/api/password' else {})
            self.assertEqual((code, body.get('locked')), (401, True), path)
        self.assertEqual(self.actions.calls, [])
        self.assertTrue(stored.exists())
        # Wrong password, a forged session, then the right password.
        self.assertEqual(self.session_post('/api/login', {'password': 'nope'}, None)[:2],
                         (403, {'error': 'Wrong password.'}))
        self.assertEqual(self.settings(dashboard.COOKIE + '=forged'), {'locked': True})
        code, _, second = self.session_post('/api/login', {'password': 'hunter22'}, None)
        self.assertEqual(code, 200)
        self.assertEqual(self.session_post('/api/settings', {'include': ['raw']}, second)[0], 200)

    def test_changing_the_password_ends_other_logins_and_removing_it_unlocks(self):
        _, _, first = self.session_post('/api/password', {'password': 'one-pass'}, None)
        _, _, other = self.session_post('/api/login', {'password': 'one-pass'}, None)
        _, _, first = self.session_post('/api/password', {'password': 'two-pass'}, first)
        self.assertEqual(self.settings(other), {'locked': True})
        self.assertEqual(self.session_post('/api/password', {'password': 'ab'}, first)[0], 400)
        code, body, _ = self.session_post('/api/password', {'password': ''}, first)
        self.assertEqual((code, body['password']), (200, False))
        self.assertIs(self.settings()['password'], False)

    def test_deleting_the_file_removes_a_forgotten_password(self):
        self.session_post('/api/password', {'password': 'forgotten'}, None)
        self.assertEqual(self.settings(), {'locked': True})
        Path(self.data.name, dashboard.PASSWORD_FILE).unlink()
        self.assertIs(self.settings()['password'], False)

    def test_unreadable_password_file_keeps_it_locked(self):
        Path(self.data.name, dashboard.PASSWORD_FILE).write_text('garbage')
        self.assertEqual(self.session_post('/api/login', {'password': 'garbage'}, None)[0], 403)
        self.assertEqual(self.settings(), {'locked': True})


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
        self.assertIn('cannot serve the page', result.stderr)
        self.assertNotIn('Traceback', result.stderr)


if __name__ == '__main__':
    unittest.main()
