"""Verify an operator-pinned, profile-independent Hermes package for probes."""

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import NamedTuple

from .registry import registry_checkpoint
from .store import JobError


class HermesPackage(NamedTuple):
    python: str
    entrypoint: str
    root: Path
    manifest_sha256: str
    python_home: Path | None


def _stamp(info):
    # Ignore atime: verification itself may update it.
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


def _verified_file(path, owners, *, directory=None, limit, read=False):
    expiry = registry_checkpoint()
    info = os.stat(path, dir_fd=directory, follow_symlinks=False)
    if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022
            or info.st_uid not in owners or info.st_size > limit):
        raise ValueError('untrusted package file')
    before = _stamp(info)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, 'rb') as stream:
        if _stamp(os.fstat(stream.fileno())) != before:
            raise ValueError('package file replaced before verification')
        if read:
            value = stream.read(limit + 1)
        elif expiry is None:
            value = hashlib.file_digest(stream, 'sha256').hexdigest()
        else:
            digest = hashlib.sha256()
            for chunk in iter(lambda: stream.read(256 * 1024), b''):
                registry_checkpoint()
                digest.update(chunk)
            value = digest.hexdigest()
        registry_checkpoint()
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


def _ancestry(path, owners):
    ancestry = []
    for parent in path.parents:
        registry_checkpoint()
        info = parent.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in owners
                or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)):
            raise ValueError('untrusted Hermes package ancestor')
        ancestry.append((info.st_dev, info.st_ino, info.st_uid, info.st_mode))
    return ancestry


def _verify_inventory(root, files, owners):
    observed = set()
    config = None
    # Use directory descriptors to check files without resolving every path
    # from the filesystem root. Hash the same inode whose metadata we checked.
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        directories = {'.': _directory_stamp(os.fstat(root_fd), owners)}
        for parent, dirs, names, fd in os.fwalk('.', dir_fd=root_fd, onerror=_walk_error):
            registry_checkpoint()
            if _directory_stamp(os.fstat(fd), owners) != directories[parent]:
                raise ValueError('package directory changed during verification')
            for name in dirs:
                registry_checkpoint()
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
            registry_checkpoint()
            if _stamp(os.stat(relative, dir_fd=root_fd, follow_symlinks=False)) != expected:
                raise ValueError('package directory changed during verification')
        if root.resolve(strict=True) != root or _stamp(root.lstat()) != directories['.']:
            raise ValueError('package root replaced during verification')
    finally:
        os.close(root_fd)
    if observed != files.keys() or config is None:
        raise ValueError('incomplete venv package')
    return config


def pinned_package(executable=None):
    """Verify the package and, when supplied, bind it to the selected entrypoint."""
    path = os.environ.get('AEE_HERMES_PROBE_MANIFEST')
    pin = os.environ.get('AEE_HERMES_PROBE_MANIFEST_SHA256')
    if path is None and pin is None:
        return None
    try:
        owners = (0, os.getuid())
        manifest = Path(path or '')
        if not manifest.is_absolute() or manifest.resolve(strict=True) != manifest:
            raise ValueError('invalid manifest')
        manifest_ancestry = _ancestry(manifest, owners)
        data = _verified_file(manifest, owners, limit=2 * 1024 * 1024, read=True)
        if manifest.resolve(strict=True) != manifest or hashlib.sha256(data).hexdigest() != pin:
            raise ValueError('manifest digest mismatch')
        data = json.loads(data)
        root = Path(data['root'])
        if data['schema'] != 1 or not root.is_absolute() or root.resolve(strict=True) != root:
            raise ValueError('invalid package root')
        if manifest.is_relative_to(root):
            raise ValueError('manifest must live outside the package')
        package_ancestry = _ancestry(root, owners)
        files = data['files']
        if not isinstance(files, dict) or not (1 <= len(files) <= 10000):
            raise ValueError('invalid file inventory')
        config = _verify_inventory(root, files, owners)
        if (_ancestry(manifest, owners) != manifest_ancestry
                or _ancestry(root, owners) != package_ancestry):
            raise ValueError('Hermes package ancestry changed during verification')
        interpreter, entrypoint = data['python'], data['entrypoint']
        if (interpreter not in files or entrypoint not in files
                or Path(interpreter).parent != Path('bin') or Path(entrypoint).parent != Path('bin')
                or Path(entrypoint).name != 'hermes' or not os.access(root / interpreter, os.X_OK)):
            raise ValueError('incomplete venv package')
        if not re.search(r'^include-system-site-packages\s*=\s*false\s*$', config, re.M | re.I):
            raise ValueError('system site-packages are not allowed')
        selected = str(root / entrypoint)
        home = re.search(r'^home\s*=\s*(.+)$', config, re.M)
        python_home = Path(home[1].strip()) if home else None
    except (OSError, KeyError, TypeError, ValueError):
        raise JobError('ADAPTER_UNSUPPORTED', 'Hermes probe dependency closure missing or invalid') from None
    if executable is not None and executable != selected:
        raise JobError('ADAPTER_UNSUPPORTED', 'Hermes executable differs from the pinned entrypoint')
    return HermesPackage(str(root / interpreter), selected, root, pin, python_home)


def darwin_probe_profile(home, executable, package):
    """Allow probe file contents only from its CLI, runtime and disposable HOME."""
    trees = {Path('/System'), Path('/usr/lib'), Path('/usr/share'), Path('/usr/bin'), Path('/bin'),
             Path('/private/var/db/timezone'), Path(home)}
    files = {Path(executable).resolve(strict=True), Path(sys._base_executable).resolve(strict=True)}
    runtimes = {Path(sys.base_prefix)}
    if package is not None:
        trees.add(package.root)
        if package.python_home is not None:
            base = package.python_home
            if not base.is_absolute() or base.name != 'bin':
                raise JobError('ADAPTER_UNSUPPORTED', 'Hermes probe Python runtime path is invalid')
            runtimes.add(base.resolve(strict=True).parent)
    for runtime in runtimes:
        lib = runtime / 'lib'
        if lib.is_dir():
            trees.add(lib.resolve(strict=True))
        # Framework Python's executable can load its sibling Python dylib.
        framework = runtime / 'Python'
        if framework.is_file():
            files.add(framework.resolve(strict=True))
    reads = ' '.join(f'({kind} {json.dumps(str(path), ensure_ascii=False)})'
                     for kind, paths in (('subpath', trees), ('literal', files)) for path in sorted(paths))
    # Restrict regular file data while retaining inherited stdin/stdout pipes
    # and system path metadata needed by dyld and the Python runtime.
    return ('(version 1) (allow default) (deny network*) (deny file-write*) '
            '(deny file-read-xattr) (deny file-read-data '
            f'(require-all (vnode-type REGULAR-FILE) (require-not (require-any {reads}))))')


def _walk_error(error):
    raise error
