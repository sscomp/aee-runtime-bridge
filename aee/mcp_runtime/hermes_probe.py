"""Verify an operator-pinned, profile-independent Hermes package for probes."""

import hashlib
import json
import os
from pathlib import Path
import re
import stat

from .store import JobError


def _stamp(info):
    # Ignore atime: verification itself may update it.
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


def _verified_file(path, owners, *, directory=None, limit, read=False):
    info = os.stat(path, dir_fd=directory, follow_symlinks=False)
    if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022
            or info.st_uid not in owners or info.st_size > limit):
        raise ValueError('untrusted package file')
    before = _stamp(info)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, 'rb') as stream:
        if _stamp(os.fstat(stream.fileno())) != before:
            raise ValueError('package file replaced before verification')
        value = stream.read(limit + 1) if read else hashlib.file_digest(stream, 'sha256').hexdigest()
        if (_stamp(os.fstat(stream.fileno())) != before
                or _stamp(os.stat(path, dir_fd=directory, follow_symlinks=False)) != before):
            raise ValueError('package file changed during verification')
        if read and len(value) > limit:
            raise ValueError('package file exceeds bound')
        return value


def _directory_stamp(info, owners):
    if (not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o022
            or info.st_uid not in owners):
        raise ValueError('untrusted package directory')
    return _stamp(info)


def _verify_inventory(root, files, owners):
    observed = set()
    config = None
    # Use directory descriptors to check files without resolving every path
    # from the filesystem root. Hash the same inode whose metadata we checked.
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        directories = {'.': _directory_stamp(os.fstat(root_fd), owners)}
        for parent, dirs, names, fd in os.fwalk('.', dir_fd=root_fd, onerror=_walk_error):
            if _directory_stamp(os.fstat(fd), owners) != directories[parent]:
                raise ValueError('package directory changed during verification')
            for name in dirs:
                rel = os.path.join(parent, name)
                directories[rel] = _directory_stamp(os.stat(name, dir_fd=fd, follow_symlinks=False), owners)
            for name in names:
                relative = os.path.join(parent, name).removeprefix('./')
                if len(observed) >= len(files) or relative not in files or name.endswith('.pth'):
                    raise ValueError('unexpected package file or .pth loader')
                if relative == 'pyvenv.cfg':
                    value = _verified_file(name, owners, directory=fd, limit=65536, read=True)
                    digest = hashlib.sha256(value).hexdigest()
                    config = value.decode('utf-8')
                else:
                    digest = _verified_file(name, owners, directory=fd, limit=512 * 1024 * 1024)
                if digest != files[relative]:
                    raise ValueError('package file mismatch')
                observed.add(relative)
        for relative, expected in directories.items():
            if _stamp(os.stat(relative, dir_fd=root_fd, follow_symlinks=False)) != expected:
                raise ValueError('package directory changed during verification')
        if root.resolve(strict=True) != root or _stamp(root.lstat()) != directories['.']:
            raise ValueError('package root replaced during verification')
    finally:
        os.close(root_fd)
    if observed != files.keys() or config is None:
        raise ValueError('incomplete venv package')
    return config


def pinned_package():
    """Return interpreter/entrypoint paths or None for legacy native installations."""
    path = os.environ.get('AEE_HERMES_PROBE_MANIFEST')
    pin = os.environ.get('AEE_HERMES_PROBE_MANIFEST_SHA256')
    if path is None and pin is None:
        return None
    try:
        owners = (0, os.getuid())
        manifest = Path(path or '')
        if not manifest.is_absolute() or manifest.resolve(strict=True) != manifest:
            raise ValueError('invalid manifest')
        data = _verified_file(manifest, owners, limit=2 * 1024 * 1024, read=True)
        if manifest.resolve(strict=True) != manifest or hashlib.sha256(data).hexdigest() != pin:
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
        config = _verify_inventory(root, files, owners)
        interpreter, entrypoint = data['python'], data['entrypoint']
        if (interpreter not in files or entrypoint not in files
                or Path(interpreter).parent != Path('bin') or Path(entrypoint).parent != Path('bin')
                or Path(entrypoint).name != 'hermes' or not os.access(root / interpreter, os.X_OK)):
            raise ValueError('incomplete venv package')
        if not re.search(r'^include-system-site-packages\s*=\s*false\s*$', config, re.M | re.I):
            raise ValueError('system site-packages are not allowed')
        return str(root / interpreter), str(root / entrypoint)
    except (OSError, KeyError, TypeError, ValueError):
        raise JobError('ADAPTER_UNSUPPORTED', 'Hermes probe dependency closure missing or invalid') from None


def _walk_error(error):
    raise error
