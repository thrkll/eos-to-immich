"""User settings saved in DATA_DIR/config.json (written by the setup page).

Each setting is the default for the command-line option of the same name; an
option given on the command line wins. Unknown keys are refused, not ignored, so
a typo cannot silently change behavior. The Immich API key is not stored here
but in its own file (DATA_DIR/immich-api-key).
"""
import json
import os
from pathlib import Path

CONFIG_FILE = 'config.json'
PHOTO_FORMATS = ('both', 'jpeg', 'raw')

# name -> (type, check(value) -> error or None)
SETTINGS = {
    'immich_url': (str, lambda v: None if v.startswith(('http://', 'https://')) else 'must start with http:// or https://'),
    'immich_allow_http': (bool, None),
    'immich_day_albums': (bool, None),
    'photo_format': (str, lambda v: None if v in PHOTO_FORMATS else f'must be one of {", ".join(PHOTO_FORMATS)}'),
    'delete_after_upload': (bool, None),
    'output': (str, lambda v: None if v else 'must not be empty'),
    'min_free_gb': ((int, float), lambda v: None if v >= 0 else 'must be nonnegative'),
    'include': (list, lambda v: None if v and all(k in ('jpeg', 'raw', 'video') for k in v)
                and len(set(v)) == len(v) else 'must list one or more of jpeg, raw, video'),
    'clock_24h': (bool, None),   # times on the page only; None follows the browser
    'backlog': (str, lambda v: None if v in ('skip', 'download') else 'must be skip or download'),
}


def explicit_options(parser, argv=None):
    """Destinations given on the command line (they win over saved settings)."""
    import argparse
    import copy
    quiet = copy.copy(parser)
    quiet._actions = [copy.copy(a) for a in parser._actions]
    for action in quiet._actions:
        action.default = argparse.SUPPRESS
    quiet._defaults = {}
    given, _ = quiet.parse_known_args(argv)
    return set(vars(given))


def apply(args, settings, explicit):
    """Copy saved settings onto args, except options given on the command line."""
    for name, value in settings.items():
        if name in explicit:
            continue
        if name == 'output':
            value = Path(value)
        elif name == 'min_free_gb':
            value = float(value)
        setattr(args, name, value)



def validate(settings):
    """Return the settings with checked types, or raise ValueError naming the first problem."""
    if not isinstance(settings, dict):
        raise ValueError('settings must be a JSON object')
    clean = {}
    for name, value in settings.items():
        if name not in SETTINGS:
            raise ValueError(f'unknown setting {name!r}')
        kind, check = SETTINGS[name]
        if isinstance(value, bool) and kind is not bool or not isinstance(value, kind):
            raise ValueError(f'setting {name!r} has the wrong type')
        problem = check(value) if check else None
        if problem:
            raise ValueError(f'setting {name!r} {problem}')
        clean[name] = value
    return clean


def load(data_dir):
    """Settings from DATA_DIR/config.json; {} if there is none. Raises ValueError if invalid."""
    path = Path(data_dir) / CONFIG_FILE
    try:
        text = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ValueError(f'cannot read {path}: {exc}') from exc
    try:
        return validate(json.loads(text))
    except ValueError as exc:
        raise ValueError(f'invalid {path}: {exc}') from exc


def save(data_dir, settings):
    """Validate and write atomically (mode 600). Returns the saved settings."""
    clean = validate(settings)
    os.makedirs(data_dir, exist_ok=True)
    path = Path(data_dir) / CONFIG_FILE
    temp = path.with_name(CONFIG_FILE + '.tmp')
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
        json.dump(clean, handle, indent=2, sort_keys=True)
        handle.write('\n')
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)
    return clean
