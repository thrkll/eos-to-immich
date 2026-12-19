"""Setup and settings changes made from the web page (run in the web server's threads).

Each change is checked, then written to DATA_DIR (config.json, immich-api-key).
The sync worker picks the new settings up at the start of its next pass; the
page never talks to the camera. Saving the Immich URL and key contacts Immich
once to check them. The key is never returned to the page.
"""
import os
from pathlib import Path

import config
import immich
import watch
from catalog import STATE_FILE, Catalog
from dashboard import ActionError

KEY_FILE = 'immich-api-key'
# Settings the page may change. 'output' is left to the command line or the
# container's volume, where it belongs.
PAGE_SETTINGS = ('include', 'immich_day_albums', 'delete_after_upload', 'backlog', 'clock_24h')


class Unreachable(ActionError):
    """Immich did not answer at this address."""


def normalise_url(text):
    """The address(es) to try, in order: without http:// or https://, HTTPS first."""
    url = (text or '').strip().rstrip('/')
    if not url:
        raise ActionError('Enter the address of your Immich server.')
    if url.endswith('/api'):
        url = url[:-4]
    if '://' not in url:
        return ['https://' + url, 'http://' + url]
    if not url.startswith(('http://', 'https://')):
        raise ActionError('The Immich address must start with http:// or https://.')
    return [url]


def write_key(data_dir, key):
    os.makedirs(data_dir, exist_ok=True)
    path = Path(data_dir) / KEY_FILE
    temp = path.with_name(KEY_FILE + '.tmp')
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, 'w') as handle:
        handle.write(key + '\n')
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)


class Actions:
    """data_dir: where settings live. explicit: options given on the command line (they win).
    status: the shared status.Status. request_sync(): ask the worker for a pass soon."""

    def __init__(self, data_dir, explicit, status, request_sync=lambda: None, client=immich.ImmichClient,
                 forget_camera=lambda: None):
        self.data_dir, self.explicit, self.status = Path(data_dir), set(explicit), status
        self.request_sync, self.client = request_sync, client
        self.forget_hook = forget_camera   # resets the watcher's remembered camera

    def _saved(self):
        try:
            return config.load(self.data_dir)
        except ValueError as exc:
            raise ActionError(f'The saved settings are invalid: {exc}', 500) from None

    def _key(self):
        try:
            return immich.read_api_key(self.data_dir / KEY_FILE)
        except (OSError, ValueError, immich.ImmichError):
            return None

    def view(self):
        """What the page shows: saved settings, without the key, plus what is fixed by options."""
        saved = self._saved()
        return {
            'settings': {name: saved.get(name) for name in
                         ('immich_url', *PAGE_SETTINGS)},
            'immich_key_saved': self._key() is not None,
            'fixed_by_options': sorted(n for n in ('immich_url', *PAGE_SETTINGS) if n in self.explicit),
        }

    def _check(self, url, key, albums):
        """Contact Immich; -> (version, key name, permissions) or ActionError with a plain reason."""
        try:
            client = self.client(url, key, allow_http=url.startswith('http://'), timeout=10)
            version = client.version()
            name, permissions = client.key_info()
        except immich.ImmichConfigError as exc:
            text = str(exc)
            if '401' in text:
                raise ActionError('Immich did not accept this API key. Check that you copied all of it.')
            if '403' in text:
                raise ActionError('This API key may not read its own permissions. Create a key with '
                                  'the permissions listed below.')
            raise ActionError(f'Immich refused the request: {text}')
        except (immich.ImmichError, OSError, ValueError, KeyError) as exc:
            raise Unreachable(f"Couldn't reach Immich at {url}. Check the address and that this "
                              f'server can reach it. ({exc})')
        needed = ['asset.upload'] + (list(immich.ALBUM_PERMISSIONS) if albums else [])
        missing = [] if 'all' in permissions else [p for p in needed if p not in permissions]
        if missing:
            raise ActionError('The API key is missing these permissions: ' + ', '.join(missing)
                              + '. Edit the key in Immich (Account settings → API keys) and add them.')
        return version, name, permissions

    def set_immich(self, payload):
        if 'immich_url' in self.explicit:
            raise ActionError('The Immich address is set by a command-line option and cannot be '
                              'changed here.')
        urls = normalise_url(payload.get('url'))
        saved = self._saved()
        key = (payload.get('key') or '').strip()
        if not key and saved.get('immich_url') in urls:
            key = self._key()   # the saved key goes only to the address it was saved for
        if not key:
            raise ActionError('Paste an Immich API key.' if not self._key() else
                              'Paste the API key again: a saved key is only used with the same address.')
        for url in urls:
            try:
                version, name, permissions = self._check(url, key, saved.get('immich_day_albums', False))
                break
            except Unreachable:
                if url == urls[-1]:
                    raise
        write_key(self.data_dir, key)
        saved.update(immich_url=url, immich_allow_http=url.startswith('http://'))
        config.save(self.data_dir, saved)
        self.status.update('immich', enabled=True)
        self.status.event('Connected to Immich', summary=True)
        self.request_sync()
        return {'ok': True, 'version': version, 'key_name': name,
                'albums_allowed': 'all' in permissions or all(p in permissions for p in immich.ALBUM_PERMISSIONS)}

    def forget_camera(self, payload):
        """Pair a different camera: forget the current one and ask about its card again.

        Removes DATA_DIR/camera.json and the record of the first sync, so setup's camera
        and card steps run again and the next Canon camera in smartphone mode is adopted.
        Downloaded files, upload state and the client identity are kept.
        """
        if 'ip' in self.explicit:
            raise ActionError('The camera address is set by a command-line option (--ip).')
        if self.status.snapshot()['camera']['state'] in ('connecting', 'scanning', 'downloading', 'watching'):
            raise ActionError('The camera is connected. Switch it off first, then try again.')
        try:
            (self.data_dir / watch.CAMERA_FILE).unlink()
        except FileNotFoundError:
            pass
        catalog = Catalog(self.data_dir / STATE_FILE)
        try:
            for key in ('paired', 'baseline', 'full_scan'):
                catalog.set_meta(key, None)
        finally:
            catalog.close()
        if 'backlog' not in self.explicit:
            saved = self._saved()
            if saved.pop('backlog', None) is not None:
                config.save(self.data_dir, saved)
        self.forget_hook()
        self.status.update('camera', ip=None, state='unknown', model=None, services=[])
        self.status.event('Ready to pair a camera', summary=True)
        return {'ok': True}

    def save_settings(self, payload):
        unknown = set(payload) - set(PAGE_SETTINGS)
        if unknown:
            raise ActionError('Unknown setting: ' + ', '.join(sorted(unknown)))
        fixed = [n for n in payload if n in self.explicit]
        if fixed:
            raise ActionError('Set by a command-line option, cannot be changed here: ' + ', '.join(fixed))
        saved = self._saved()
        if payload.get('immich_day_albums') and not saved.get('immich_day_albums'):
            key, url = self._key(), saved.get('immich_url')
            if key and url:
                self._check(url, key, albums=True)
        merged = dict(saved, **payload)
        try:
            config.save(self.data_dir, merged)
        except ValueError as exc:
            raise ActionError(str(exc)) from None
        self.status.event('Settings saved', summary=True)
        if 'backlog' in payload and 'backlog' not in saved:
            self.request_sync()
        return {'ok': True, 'settings': {n: merged.get(n) for n in PAGE_SETTINGS}}
