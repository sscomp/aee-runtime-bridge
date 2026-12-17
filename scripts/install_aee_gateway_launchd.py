"""User-session deployment for the restricted MCP surface on macOS."""

import fcntl
from contextlib import nullcontext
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
from aee.mcp_runtime.store import JobError, maintenance_lease


class RecoveryFailed(RuntimeError):
    pass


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
    job_store_identity(data)
    if 'AEE_RUNTIME_MANIFEST' in data:
        raise ValueError('The Linux ELF/broker deployment manifest is unsupported by launchd')
    if policy := data.get('AEE_TRUSTED_DISPATCH_POLICY'):
        from aee.mcp_runtime.trusted_dispatch import TrustedDispatch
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


def job_store_identity(config):
    store = Path(config.get('A3_JOB_STORE_DIR', ''))
    if not store.is_absolute() or store.resolve(strict=True) != store:
        raise ValueError('An existing canonical absolute job store is required')
    info = store.stat()
    if info.st_uid != os.getuid() or not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError('The job store must be owned by the gateway UID with mode 0700')
    return {'root': str(store), 'device': info.st_dev, 'inode': info.st_ino}


def configuration_identity(path):
    info = path.lstat()
    if path.resolve(strict=True) != path or not stat.S_ISREG(info.st_mode):
        raise ValueError('Use a canonical regular gateway environment file')
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def interpreter_identity(python):
    return {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in (
        ('executable', python.resolve(strict=True)), ('pyvenv_cfg', python.parent.parent / 'pyvenv.cfg'))}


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


def bootstrap(domain, unit):
    service = domain + '/' + unit.stem
    # On Darwin bootout can return before launchd has retired the previous
    # label and released all service bookkeeping. Retry only while the
    # expected label is absent. Never adopt a service that appeared meanwhile.
    for _ in range(10):
        result = launchd('bootstrap', domain, str(unit))
        if result.returncode == 0:
            return
        if result.returncode != 5 or launchd('print', service).returncode != 113:
            raise RuntimeError(f'LaunchAgent bootstrap failed (exit {result.returncode})')
        time.sleep(.2)
    else:
        raise RuntimeError('LaunchAgent bootstrap failed after bounded retry')


def wait_ready(service, port, unit):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for _ in range(35):
        report = launchd('print', service)
        pid = re.search(r'^\s*pid = (\d+)\s*$', report.stdout, re.M)
        try:
            if not report.returncode and pid and service_path_matches(report, unit):
                with opener.open(f'http://127.0.0.1:{port}/health', timeout=1) as response:
                    health = json.load(response)
                    if isinstance(health, dict) and health.get('pid') == int(pid[1]):
                        return
        except (OSError, ValueError):
            pass
        time.sleep(.25)
    raise RuntimeError('LaunchAgent did not pass PID-matched loopback readiness')


def deployment(args, python_literal):
    try:
        return _deployment(args, python_literal), 0
    except RecoveryFailed as exc:
        return {'result': 'ROLLBACK_FAILED', 'errors': [str(exc)], 'platform': 'darwin'}, 1
    except JobError as exc:
        return {'result': 'APPLY_FAILED', 'errors': [exc.message], 'platform': 'darwin'}, 1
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
    attestation = getattr(args, 'legacy_store_identity', None)
    if attestation and args.uninstall:
        raise ValueError('Legacy store attestation is for migration or rollback')
    changing = args.apply or args.rollback_last or args.uninstall
    if not changing:
        return receipt | inspect_plan(args, python_literal, unit, mark, domain)
    fd = os.open(state / (label + '.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current, loaded = ownership(unit, mark, domain)
        service = domain + '/' + label
        offline_store = None
        if args.uninstall:
            if loaded:
                with maintenance_lease(**managed_store(current)):
                    if ownership(unit, mark, domain) != (current, True):
                        raise ValueError('Managed LaunchAgent changed before maintenance')
                    stop_generation(service, current['port'])
            unit.unlink(missing_ok=True)
            mark.unlink(missing_ok=True)
            return receipt | {'result': 'UNINSTALL_OK'}
        if args.rollback_last:
            if not current or not previous.is_file():
                raise ValueError('No managed LaunchAgent rollback generation')
            target = json.loads(private_file(previous))
            if target['unit'] != str(unit):
                raise ValueError('Rollback generation belongs to another LaunchAgent')
            if 'job_store' in target:
                if attestation:
                    raise ValueError('Legacy store attestation requires an offline legacy generation')
                valid_generation(target)
                target_loaded = target['active']
            else:
                offline_store = legacy_store_attestation(target, loaded, attestation)
                if target.get('legacy_store_attestation') != offline_store:
                    raise ValueError('Rollback lacks a matching offline legacy migration receipt')
                if not current or managed_store(current) != offline_store:
                    raise ValueError('Legacy rollback job store differs from the current generation')
                target_loaded = False
        else:
            plan = inspect_plan(args, python_literal, unit, mark, domain)
            target = plan.pop('generation')
            target_loaded = loaded or args.start
            if current and 'job_store' not in current:
                offline_store = legacy_store_attestation(current, loaded, attestation)
                if managed_store(target) != offline_store:
                    raise ValueError('Migration target differs from the attested legacy job store')
            if current and current['definition'] == target['definition'] and loaded == target_loaded:
                return receipt | plan | {'result': 'APPLY_OK', 'changed': False, 'active': loaded}
            if attestation and offline_store is None:
                raise ValueError('Legacy store attestation requires an offline legacy generation')
        store = offline_store or managed_store(target)
        if loaded:
            if managed_store(current) != store:
                raise ValueError('An active LaunchAgent cannot change its job store')
            valid_generation(current)
        lease = (maintenance_lease(**store, create=not loaded and offline_store is None)
                 if loaded or target_loaded or offline_store else nullcontext())
        with lease:
            if ownership(unit, mark, domain) != (current, loaded):
                raise ValueError('Managed LaunchAgent changed before maintenance')
            if offline_store:
                wait_stopped(service, current['port'])
            replace_generation(unit, mark, previous, domain, current, loaded, target, target_loaded,
                               legacy_store=offline_store)
        return receipt | {'result': 'ROLLBACK_OK' if args.rollback_last else 'APPLY_OK',
                          'changed': True, 'active': target_loaded, 'source_sha': target['source_sha'],
                          'offline_legacy_transition': offline_store is not None}


def managed_store(generation):
    if 'job_store' not in generation:
        raise ValueError('Legacy LaunchAgent has no verified job-store binding; migrate it offline')
    return generation['job_store']


def legacy_store_attestation(generation, loaded, attestation):
    if loaded or not attestation:
        raise ValueError('Legacy LaunchAgent has no verified job-store binding; migrate it offline')
    reported = json.loads(attestation)
    if (not isinstance(reported, dict) or set(reported) != {'root', 'device', 'inode'}
            or not isinstance(reported['root'], str) or type(reported['device']) is not int
            or type(reported['inode']) is not int or reported != valid_generation(generation)):
        raise ValueError('Legacy job store does not match the independently recorded identity')
    return reported


def replace_generation(unit, mark, previous, domain, current, loaded, target, target_loaded,
                       *, legacy_store=None):
    service = domain + '/' + unit.stem
    installing = registered = False
    try:
        if loaded:
            stop_generation(service, current['port'])
        installing = True
        install_generation(unit, mark, target)
        if target_loaded:
            bootstrap(domain, unit)
            registered = True
            wait_ready(service, target['port'], unit)
        if current:
            rollback = current | {'active': loaded}
            if legacy_store is not None and 'job_store' not in current:
                rollback['legacy_store_attestation'] = legacy_store
            atomic_write(previous, json.dumps(rollback).encode())
    except BaseException as failure:
        try:
            if installing:
                if registered and ownership(unit, mark, domain)[1]:
                    stop_generation(service, target['port'])
                elif launchd('print', service).returncode != 113:
                    raise RuntimeError('LaunchAgent registration state is ambiguous')
                if current:
                    install_generation(unit, mark, current)
                else:
                    unit.unlink(missing_ok=True)
                    mark.unlink(missing_ok=True)
            if loaded:
                if not ownership(unit, mark, domain)[1]:
                    wait_stopped(service, current['port'])
                    bootstrap(domain, unit)
                wait_ready(service, current['port'], unit)
        except BaseException as recovery:
            # Keep the last known good definition available even when launchd
            # cannot be safely brought back by this transaction.
            message = (f'LaunchAgent update failed ({failure_label(failure)}); '
                       f'previous generation recovery failed ({failure_label(recovery)})')
            if current:
                try:
                    atomic_write(mark.with_suffix('.recovery.json'),
                                 json.dumps(current | {'active': loaded}).encode())
                except OSError:
                    message += '; recovery definition could not be saved'
            raise RecoveryFailed(message) from None
        raise


def failure_label(error):
    return str(error) if isinstance(error, RuntimeError) else type(error).__name__


def stop_generation(service, port):
    result = launchd('bootout', service)
    if result.returncode:
        raise RuntimeError(f'Could not boot out managed LaunchAgent (exit {result.returncode})')
    wait_stopped(service, port)


def wait_stopped(service, port):
    for _ in range(24):
        if launchd('print', service).returncode == 113:
            with socket.socket() as probe:
                # Closed HTTP connections can remain in TIME_WAIT.
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    probe.bind(('127.0.0.1', port))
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
        if detail.returncode or not service_path_matches(detail, unit):
            raise ValueError('Loaded LaunchAgent does not match the managed unit path')
    return current, loaded


def service_path_matches(report, unit):
    return re.search(r'^\s*path = ' + re.escape(str(unit)) + r'\s*$', report.stdout, re.M)


def valid_generation(target):
    release = Path(target['release'])
    git = ('/usr/bin/git', '--no-optional-locks', '-c', 'core.fsmonitor=false', '-C', str(release))
    head = command(*git, 'rev-parse', 'HEAD')
    status = command(*git, 'status', '--porcelain')
    if (head.returncode or head.stdout.strip() != target['source_sha'] or status.returncode
            or status.stdout):
        raise ValueError('Release must be a clean checkout at the explicit source SHA')
    python = Path(target['python'])
    if (python.parent.parent != release / '.venv' or not python.is_file()
            or not (release / '.venv/pyvenv.cfg').is_file()):
        raise ValueError('Use the release-local venv interpreter')
    if 'interpreter' in target and target['interpreter'] != interpreter_identity(python):
        raise ValueError('Gateway interpreter differs from the managed generation')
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
    env = Path(target['env'])
    before = configuration_identity(env)
    store = job_store_identity(gateway_env(env, target['port']))
    if target.get('job_store', store) != store:
        raise ValueError('Gateway environment differs from the managed job store')
    if before != configuration_identity(env) or before != target.get('configuration', before):
        raise ValueError('Gateway configuration changed since generation validation')
    return store


def inspect_plan(args, python_literal, unit, mark, domain):
    if not re.fullmatch(r'[0-9a-f]{40}', args.source_sha or '') or not (1024 <= args.port <= 65535):
        raise ValueError('Provide a full --source-sha and a nonprivileged TCP port')
    release = Path(args.release_dir).expanduser().resolve()
    env = Path(os.path.abspath(Path(args.env_path).expanduser()))
    if env.is_relative_to(release):
        raise ValueError('Gateway environment must live outside the release')
    current, loaded = ownership(unit, mark, domain)
    target = {'source_sha': args.source_sha, 'release': str(release), 'python': python_literal,
              'env': str(env), 'port': args.port, 'unit': str(unit),
              'configuration': configuration_identity(env), 'interpreter': interpreter_identity(Path(python_literal))}
    target['job_store'] = valid_generation(target)
    if loaded and managed_store(current) != target['job_store']:
        raise ValueError('An active LaunchAgent cannot change its job store')
    if not (loaded and current['port'] == args.port):
        with socket.socket() as checker:
            # A retired loopback connection may still be in TIME_WAIT.
            checker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            checker.bind(('127.0.0.1', args.port))
    runner = str(release / 'scripts/install_aee_gateway_launchd.py')
    target['definition'] = plistlib.dumps({
        'Label': unit.stem, 'ProgramArguments': [python_literal, '-E', '-s', '-B',
            runner, 'run', str(env), str(args.port), str(release), json.dumps({
                key: target[key] for key in ('job_store', 'configuration', 'interpreter')})],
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
    if len(sys.argv) not in (5, 6) or sys.argv[1] != 'run':
        sys.exit('Use install-aee-gateway.sh for LaunchAgent management')
    _, _, env_path, port_number, release_dir, *binding = sys.argv
    sys.path.insert(0, release_dir)
    try:
        env_file = Path(env_path)
        expected = json.loads(binding[0]) if binding else None
        if expected and 'job_store' in expected:
            if configuration_identity(env_file) != expected['configuration']:
                raise ValueError('Gateway configuration changed since generation validation')
            if interpreter_identity(Path(sys.executable)) != expected['interpreter']:
                raise ValueError('Gateway interpreter differs from the managed generation')
        config = gateway_env(env_file, int(port_number))
        if expected and job_store_identity(config) != expected.get('job_store', expected):
            raise ValueError('Gateway environment differs from the managed job store')
        if expected and 'job_store' in expected and configuration_identity(env_file) != expected['configuration']:
            raise ValueError('Gateway configuration changed during startup')
    except (OSError, ValueError):
        sys.exit('Private gateway environment failed startup validation')
    env = {key: os.environ[key] for key in ('HOME', 'USER', 'LOGNAME', 'PATH', 'TMPDIR')
           if key in os.environ}
    env.update(config)
    os.chdir(release_dir)
    os.execve(sys.executable, [sys.executable, '-E', '-s', '-B', 'mcp_gateway.py'], env)
