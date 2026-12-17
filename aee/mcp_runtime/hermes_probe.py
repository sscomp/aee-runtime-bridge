"""Verify an operator-pinned, profile-independent Hermes package for probes."""

import hashlib
import json
import os
from pathlib import Path
import re
import stat

from .store import JobError


def _safe_file(path):
    if path.resolve(strict=True) != path:
        raise ValueError('noncanonical path')
    info = path.stat()
    if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022
            or info.st_uid not in {0, os.getuid()}):
        raise ValueError('untrusted package file')
    return info


def _digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def pinned_package():
    """Return interpreter/entrypoint paths or None for legacy native installations."""
    path = os.environ.get('AEE_HERMES_PROBE_MANIFEST')
    pin = os.environ.get('AEE_HERMES_PROBE_MANIFEST_SHA256')
    if path is None and pin is None:
        return None
    try:
        manifest = Path(path or '')
        if not manifest.is_absolute() or _safe_file(manifest).st_size > 2 * 1024 * 1024:
            raise ValueError('invalid manifest')
        data = manifest.read_bytes()
        if hashlib.sha256(data).hexdigest() != pin:
            raise ValueError('manifest digest mismatch')
        data = json.loads(data)
        root = Path(data['root'])
        if data['schema'] != 1 or not root.is_absolute() or root.resolve(strict=True) != root:
            raise ValueError('invalid package root')
        if manifest.is_relative_to(root):
            raise ValueError('manifest must live outside the package')
        files = data['files']
        if not isinstance(files, dict) or not (1 <= len(files) <= 10000):
            raise ValueError('invalid file inventory')
        observed = set()
        for parent, dirs, names in os.walk(root, followlinks=False, onerror=_walk_error):
            directory = Path(parent)
            for part in [directory, *(directory / name for name in dirs)]:
                info = part.lstat()
                if (not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o022
                        or info.st_uid not in {0, os.getuid()}):
                    raise ValueError('untrusted package directory')
            for name in names:
                item = directory / name
                relative = item.relative_to(root).as_posix()
                if len(observed) >= len(files) or relative not in files or item.suffix == '.pth':
                    raise ValueError('unexpected package file or .pth loader')
                if _safe_file(item).st_size > 512 * 1024 * 1024 or _digest(item) != files[relative]:
                    raise ValueError('package file mismatch')
                observed.add(relative)
        interpreter, entrypoint = data['python'], data['entrypoint']
        if (observed != files.keys() or interpreter not in observed or entrypoint not in observed
                or 'pyvenv.cfg' not in observed or Path(interpreter).parent != Path('bin')
                or Path(entrypoint).parent != Path('bin') or Path(entrypoint).name != 'hermes'
                or not os.access(root / interpreter, os.X_OK)):
            raise ValueError('incomplete venv package')
        config = (root / 'pyvenv.cfg').read_text(encoding='utf-8')
        if not re.search(r'^include-system-site-packages\s*=\s*false\s*$', config, re.M | re.I):
            raise ValueError('system site-packages are not allowed')
        return str(root / interpreter), str(root / entrypoint)
    except (OSError, KeyError, TypeError, ValueError):
        raise JobError('ADAPTER_UNSUPPORTED', 'Hermes probe dependency closure missing or invalid') from None


def _walk_error(error):
    raise error
