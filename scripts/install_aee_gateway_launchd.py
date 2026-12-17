"""User-session deployment for the restricted MCP surface on macOS."""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.validate_profiles import parse_env


def command(*argv):
    return subprocess.run(argv, capture_output=True, text=True, timeout=30)


def private_file(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as handle:
        info = os.fstat(handle.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 256 * 1024):
            raise ValueError('Expected an owner-only regular configuration file (0600)')
        return handle.read(256 * 1024 + 1)


def gateway_env(path, port):
    try:
        data = parse_env(private_file(path).decode())
    except (OSError, ValueError):
        raise ValueError('Unreadable private gateway environment') from None
    if (data.get('AEE_MCP_HOST') != '127.0.0.1' or data.get('AEE_MCP_PORT') != str(port)
            or data.get('AEE_MCP_SURFACE') != 'restricted'
            or data.get('AEE_MCP_REQUIRE_AUTH', '').lower() != 'true'
            or not data.get('MCP_BRIDGE_API_KEY', '').strip()
            or data['MCP_BRIDGE_API_KEY'].startswith('<')):
        raise ValueError('Gateway configuration must use authenticated restricted loopback MCP')
    if any(not re.fullmatch(r'[A-Z_][A-Z0-9_]*', key) or '\0' in value
           for key, value in data.items()):
        raise ValueError('Invalid environment assignment')
    if any(key.startswith(('DYLD_', 'LD_', 'PYTHON')) or key in {'ENV', 'BASH_ENV'} for key in data):
        raise ValueError('Loader and Python overrides are not supported in the gateway environment')
    if 'PATH' in data and any(not Path(part).is_absolute() for part in data['PATH'].split(os.pathsep)):
        raise ValueError('Gateway PATH must contain only absolute directories')
    store = Path(data.get('A3_JOB_STORE_DIR', ''))
    if not store.is_absolute() or not store.is_dir() or store.resolve() != store:
        raise ValueError('An existing canonical absolute job store is required')
    info = store.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError('The job store must be owned by the gateway UID with mode 0700')
    if 'AEE_RUNTIME_MANIFEST' in data:
        raise ValueError('The Linux ELF/broker deployment manifest is unsupported by launchd')
    if policy := data.get('AEE_TRUSTED_DISPATCH_POLICY'):
        from aee.mcp_runtime.trusted_dispatch import TrustedDispatch
        from aee.mcp_runtime.store import JobError
        try:
            principal = hashlib.sha256(data['MCP_BRIDGE_API_KEY'].strip().encode()).hexdigest()
            if not Path(policy).is_absolute() or principal not in TrustedDispatch(policy).policy()['principals']:
                raise ValueError('Invalid private trusted dispatch policy')
        except JobError:
            raise ValueError('Invalid private trusted dispatch policy') from None
    if 'AEE_JOB_ID_PREFIX' in data:
        from aee.mcp_runtime.job_identity import validate_job_id_prefix
        validate_job_id_prefix(data['AEE_JOB_ID_PREFIX'])
    from aee.mcp_runtime.runtime import RESTRICTED_TOOLS
    if ('AEE_MCP_EXPOSED_TOOLS' in data
            and set(data['AEE_MCP_EXPOSED_TOOLS'].split(',')) != RESTRICTED_TOOLS):
        raise ValueError('Unexpected MCP tool exposure')
    return data


def atomic_write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        scratch = Path(handle.name)
        try:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(scratch, path)
        finally:
            scratch.unlink(missing_ok=True)


def launchd(*argv):
    return command('/bin/launchctl', *argv)


def bootstrap(domain, unit, port):
    service = domain + '/' + unit.stem
    # On Darwin bootout can return before launchd has retired the previous
    # label and released all service bookkeeping. Retry only while the
    # expected label is absent. Never adopt a service that appeared meanwhile.
    for _ in range(10):
        result = launchd('bootstrap', domain, str(unit))
        if result.returncode == 0:
            break
        if result.returncode != 5 or launchd('print', service).returncode != 113:
            raise RuntimeError(f'LaunchAgent bootstrap failed (exit {result.returncode})')
        time.sleep(.2)
    else:
        raise RuntimeError('LaunchAgent bootstrap failed after bounded retry')
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for _ in range(35):
        report = launchd('print', service)
        pid = re.search(r'^\s*pid = (\d+)\s*$', report.stdout, re.M)
        try:
            if pid:
                with opener.open(f'http://127.0.0.1:{port}/health', timeout=1) as response:
                    if json.load(response).get('pid') == int(pid[1]):
                        return
        except (OSError, ValueError):
            pass
        time.sleep(.25)
    launchd('bootout', service)
    raise RuntimeError('LaunchAgent did not pass PID-matched loopback readiness')


def deployment(args, python_literal):
    try:
        return _deployment(args, python_literal), 0
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        # OSError includes paths and subprocess exceptions may include argv.
        msg = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else type(exc).__name__
        return {'result': 'APPLY_FAILED' if args.apply else 'PREFLIGHT_FAILED',
                'errors': [msg], 'platform': 'darwin'}, 1


def _deployment(args, python_literal):
    if os.getuid() == 0 or platform.machine() not in {'x86_64', 'arm64'}:
        raise ValueError('LaunchAgents require a supported native macOS user session')
    if args.profile != 'os-native' or not args.unit_mode_user:
        raise ValueError('macOS supports the os-native user LaunchAgent profile')
    if any((args.systemd_bin, args.user_unit_name, args.staging_dir, args.backup_dir)):
        raise ValueError('Systemd options are not supported by launchd')
    label = args.launchd_label or ''
    if not re.fullmatch(r'[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+){2,}', label):
        raise ValueError('Specify a unique reverse-DNS --launchd-label')
    domain = f'gui/{os.getuid()}'
    if launchd('print', domain).returncode:
        raise ValueError('No launchd GUI session for this UID')
    units = Path(args.user_unit_dir or Path.home() / 'Library/LaunchAgents').expanduser().resolve()
    state = Path(args.state_dir or '').expanduser()
    if not state.is_absolute() or not state.is_dir() or state.resolve() != state:
        raise ValueError('Specify an existing private canonical --state-dir')
    if state.stat().st_uid != os.getuid() or stat.S_IMODE(state.stat().st_mode) != 0o700:
        raise ValueError('LaunchAgent state directory must be owned by the UID with mode 0700')
    if (not units.is_dir() or units.stat().st_uid != os.getuid()
            or units.stat().st_mode & 0o022):
        raise ValueError('LaunchAgent directory must exist and be owner writable only')
    unit = units / (label + '.plist')
    mark = state / (label + '.json')
    previous = state / (label + '.previous.json')
    receipt = {'platform': 'darwin', 'architecture': platform.machine(),
               'manager': domain, 'label': label, 'unit': str(unit), 'state_dir': str(state)}
    changing = args.apply or args.rollback_last or args.uninstall
    if not changing:
        return receipt | inspect_plan(args, python_literal, unit, mark, domain)
    fd = os.open(state / (label + '.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current, loaded = ownership(unit, mark, domain)
        if args.uninstall:
            if loaded:
                stop_generation(current, domain, label)
            unit.unlink(missing_ok=True)
            mark.unlink(missing_ok=True)
            return receipt | {'result': 'UNINSTALL_OK'}
        if args.rollback_last:
            if not current or not previous.is_file():
                raise ValueError('No managed LaunchAgent rollback generation')
            target = json.loads(private_file(previous))
            if target['unit'] != str(unit):
                raise ValueError('Rollback generation belongs to another LaunchAgent')
            valid_generation(target)
            target_loaded = target['active']
        else:
            plan = inspect_plan(args, python_literal, unit, mark, domain)
            target = plan.pop('generation')
            target_loaded = loaded or args.start
            if current and current['definition'] == target['definition'] and loaded == target_loaded:
                return receipt | plan | {'result': 'APPLY_OK', 'changed': False, 'active': loaded}
        if loaded:
            stop_generation(current, domain, label)
        try:
            if current:
                atomic_write(previous, json.dumps(current | {'active': loaded}).encode())
            install_generation(unit, mark, target)
            if target_loaded:
                bootstrap(domain, unit, target['port'])
        except BaseException:
            # Restore only the installer-managed generation and service.
            if current:
                install_generation(unit, mark, current)
                if loaded:
                    bootstrap(domain, unit, current['port'])
            else:
                unit.unlink(missing_ok=True)
                mark.unlink(missing_ok=True)
            raise
        return receipt | {'result': 'ROLLBACK_OK' if args.rollback_last else 'APPLY_OK',
                          'changed': True, 'active': target_loaded, 'source_sha': target['source_sha']}


def stop_generation(generation, domain, label):
    # Hold the same lease admission uses while shutting down the managed service.
    env = gateway_env(Path(generation['env']), generation['port'])
    store = Path(env['A3_JOB_STORE_DIR'])
    fd = os.open(store / '.active.lock', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as lock:
        if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
            raise ValueError('Invalid job lease')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('Gateway queue is busy') from None
        if any(json.loads(item.read_bytes())['status'] in {'queued', 'running'}
               for item in store.glob('*JOB-*.json') if not item.is_symlink()):
            raise ValueError('Gateway queue is not drained')
        service = domain + '/' + label
        result = launchd('bootout', service)
        if result.returncode:
            raise RuntimeError(f'Could not boot out managed LaunchAgent (exit {result.returncode})')
        for _ in range(24):
            if launchd('print', service).returncode == 113:
                with socket.socket() as probe:
                    # Uvicorn also uses SO_REUSEADDR. A closed HTTP connection
                    # may remain in TIME_WAIT after the listener has exited.
                    probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    try:
                        probe.bind(('127.0.0.1', generation['port']))
                    except OSError:
                        pass
                    else:
                        return
            time.sleep(.2)
        raise RuntimeError('Managed LaunchAgent did not release the label and listener')


def ownership(unit, mark, domain):
    status = launchd('print', domain + '/' + unit.stem).returncode
    if status not in (0, 113):
        raise ValueError('Unable to establish launchd service identity')
    loaded = status == 0
    if not unit.exists() and not unit.is_symlink() and not mark.exists() and not loaded:
        return None, False
    if not unit.is_file() or unit.is_symlink() or not mark.is_file():
        raise ValueError('LaunchAgent label collision; refusing to adopt an unmanaged service')
    current = json.loads(private_file(mark))
    if current['unit'] != str(unit) or unit.read_bytes() != current['definition'].encode():
        raise ValueError('LaunchAgent definition drift; refusing to modify it')
    if loaded:
        detail = launchd('print', domain + '/' + unit.stem)
        if not re.search(r'^\s*path = ' + re.escape(str(unit)) + r'\s*$', detail.stdout, re.M):
            raise ValueError('Loaded LaunchAgent does not match the managed unit path')
    return current, loaded


def valid_generation(target):
    release = Path(target['release'])
    head = command('/usr/bin/git', '-C', str(release), 'rev-parse', 'HEAD')
    status = command('/usr/bin/git', '-C', str(release), 'status', '--porcelain')
    if (head.returncode or head.stdout.strip() != target['source_sha'] or status.returncode
            or status.stdout):
        raise ValueError('Release must be a clean checkout at the explicit source SHA')
    python = Path(target['python'])
    if (python.parent.parent != release / '.venv' or not python.is_file()
            or not (release / '.venv/pyvenv.cfg').is_file()):
        raise ValueError('Use the release-local venv interpreter')
    inventory = ('import importlib.metadata as m, json, platform; '
                 'print(json.dumps([platform.machine(), '
                 '{d.metadata["Name"].lower().replace("_", "-"): d.version for d in m.distributions()}]))')
    check = command(str(python), '-I', '-B', '-c', inventory)
    if check.returncode:
        raise ValueError('Release dependencies or interpreter are unavailable')
    arch, installed = json.loads(check.stdout)
    locked = dict(re.findall(r'^([a-z0-9-]+)==([^\s;]+)',
                             (release / 'requirements-mcp.lock').read_text(), re.M))
    if arch != platform.machine() or not locked or installed != locked:
        raise ValueError('Release dependency versions or interpreter architecture differ from the lock')
    gateway_env(Path(target['env']), target['port'])


def inspect_plan(args, python_literal, unit, mark, domain):
    if not re.fullmatch(r'[0-9a-f]{40}', args.source_sha or '') or not (1024 <= args.port <= 65535):
        raise ValueError('Provide a full --source-sha and a nonprivileged TCP port')
    release = Path(args.release_dir).expanduser().resolve()
    env = Path(os.path.abspath(Path(args.env_path).expanduser()))
    if env.is_relative_to(release):
        raise ValueError('Gateway environment must live outside the release')
    current, loaded = ownership(unit, mark, domain)
    target = {'source_sha': args.source_sha, 'release': str(release), 'python': python_literal,
              'env': str(env), 'port': args.port, 'unit': str(unit)}
    valid_generation(target)
    if not (loaded and current['port'] == args.port):
        with socket.socket() as checker:
            checker.bind(('127.0.0.1', args.port))
    runner = str(release / 'scripts/install_aee_gateway_launchd.py')
    target['definition'] = plistlib.dumps({
        'Label': unit.stem, 'ProgramArguments': [python_literal, '-E', '-s', '-B',
            runner, 'run', str(env), str(args.port), str(release)],
        'WorkingDirectory': str(release), 'RunAtLoad': bool(args.enable or args.start or loaded),
        'KeepAlive': bool(args.enable or args.start or loaded), 'ThrottleInterval': 10, 'Umask': 0o077,
        'StandardOutPath': str(mark.with_suffix('.stdout.log')),
        'StandardErrorPath': str(mark.with_suffix('.stderr.log')),
    }).decode()
    result = {'result': 'CHECK_OK' if args.check else 'DRY_RUN_OK', 'source_sha': args.source_sha,
              'port': args.port, 'release': str(release), 'active': loaded,
              'lock_sha256': hashlib.sha256((release / 'requirements-mcp.lock').read_bytes()).hexdigest()}
    if args.apply:
        result['generation'] = target
    return result


def install_generation(unit, mark, target):
    atomic_write(unit, target['definition'].encode())
    atomic_write(mark, json.dumps(target).encode())


if __name__ == '__main__':
    if len(sys.argv) != 5 or sys.argv[1] != 'run':
        sys.exit('Use install-aee-gateway.sh for LaunchAgent management')
    _, _, env_path, port_number, release_dir = sys.argv
    sys.path.insert(0, release_dir)
    try:
        config = gateway_env(Path(env_path), int(port_number))
    except (OSError, ValueError):
        sys.exit('Private gateway environment failed startup validation')
    env = {key: os.environ[key] for key in ('HOME', 'USER', 'LOGNAME', 'PATH', 'TMPDIR')
           if key in os.environ}
    env.update(config)
    os.chdir(release_dir)
    os.execve(sys.executable, [sys.executable, '-E', '-s', '-B', 'mcp_gateway.py'], env)
