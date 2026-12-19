"""What this camera told us, for compatibility reports (DATA_DIR/compat.json).

Only facts useful to someone checking whether a model works: the name the camera
gives itself, the Canon service types it announces, which file types are on the
card, and how the last session went. Never the camera's uuid, its address, the
client identity, filenames or the Immich address or key.
"""
import json
import os
import platform
import sys
import time

FILE = 'compat.json'


def _path(data_dir):
    return os.path.join(str(data_dir), FILE)


def load(data_dir):
    try:
        with open(_path(data_dir), encoding='utf-8') as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def record(data_dir, **fields):
    """Merge fields into the file (atomic write). Errors are not fatal: this is diagnostics."""
    try:
        data = load(data_dir)
        data.update(fields)
        data['updated'] = time.strftime('%Y-%m-%d %H:%M:%S')
        path = _path(data_dir)
        temp = f'{path}.tmp'
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write('\n')
        os.replace(temp, path)
    except OSError:
        pass


def report(data_dir):
    data = load(data_dir)
    if not data:
        return ('No camera session recorded yet. Run a sync (or watch mode) with the camera on, '
                'then run this again.')
    lines = ['EOS to Immich compatibility report',
             f'Model:              {data.get("model") or "not reported"}',
             f'Firmware:           {data.get("firmware") or "not reported"}',
             f'Camera name:        {data.get("camera_name") or "unknown"}'
             '   (the name set on the camera; edit it out if it is personal)',
             f'Card space:         {"reported" if data.get("card_space_reported") else "not reported"}',
             f'Announced services: {", ".join(data.get("services") or []) or "not recorded (watch mode records them)"}',
             f'File types on card: ' + (', '.join(f'{k} {v}' for k, v in sorted((data.get("extensions") or {}).items()))
                                        or 'not recorded'),
             f'Last session:       {data.get("last_session") or "unknown"}',
             f'Last error:         {data.get("last_error") or "none"}',
             f'Recorded:           {data.get("updated", "unknown")}',
             f'Python {platform.python_version()} on {sys.platform}']
    return '\n'.join(lines)
