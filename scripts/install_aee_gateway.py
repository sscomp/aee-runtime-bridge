#!/usr/bin/env python3
"""Canonical AEE MCP gateway installer (os-native / restricted profiles).

Idempotent, preflighted, receipt-producing, rollback-capable installation of
the AEE MCP gateway for one of the two first-class deployment profiles
(`config/profiles/profile-schema-v1`).

Design boundaries (work order AEE_V2_PHASE3_* / Phase 4 remediation):
- user-scope actions only: never acquires privileges (no sudo/setuid). The
  restricted profile's system units are STAGED plus printed as operator
  commands, never installed by this tool.
- secret VALUES are never generated, printed, or copied by this tool: the
  operator's env file (0600) is validated by name schema only. Backups cover
  installer-managed unit files ONLY — the operator env is never copied into
  backups or staging areas (its values are operator data; a mode correction
  is recorded, not archived).
- idempotent: re-running with unchanged inputs rewrites nothing (unit and
  sidecar are hash-compared) and never restarts or reloads.
- rollback: an apply backs up ONLY files it is about to change (timestamped,
  provenance-stamped stamps); `--rollback-last` restores the most recent
  matching stamp; `--uninstall` removes the unit and sidecar only.
- SSH is never used or required by this installer.
- fresh-host prerequisites (release tree with locked venv, operator-written
  0600 env, adapter toolchain, cold-boot lingering) are enforced fail-closed
  by preflight and documented in docs/deployment-profiles.md.

Exit codes: 0 ok, 1 preflight/validation failure (nothing written), 2 apply
failure or receipt-write failure (backups preserved; `APPLY_OK_RECEIPT_FAILED`
means the installation itself completed and only the receipt file could not
be written).
"""
import argparse
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if __name__ == '__main__':
    sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT))

from scripts.validate_profiles import (  # noqa: E402
    load_schema, validate_env_path, validate_examples, parse_env)

RECEIPT_SCHEMA = 'aee-gateway-installer-receipt-v1'


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for chunk in iter(lambda: handle.read(65536), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _default_units_dir():
    """Systemd user-manager unit dir; honors XDG_CONFIG_HOME like systemd does."""
    xdg = os.environ.get('XDG_CONFIG_HOME')
    base = Path(xdg).expanduser() if xdg else Path.home() / '.config'
    return base / 'systemd' / 'user'


def _python_literal(args):
    """Interpreter path exactly as the rendered unit must name it.

    A release venv interpreter is a symlink into the shared toolchain, so it
    must never be resolved: pyvenv.cfg lives beside the symlink, and systemd
    launching the resolved interpreter would skip venv activation entirely.
    """
    path = Path(args.python or (Path(args.release_dir) / '.venv' / 'bin' / 'python')).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    return str(path)


# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------

def preflight(args, *, identity_report=None):
    """Return (errors, warnings, facts). Never writes. Fail before any change."""
    errors, warnings, facts = [], [], []
    profile = args.profile

    if not sys.platform.startswith('linux'):
        errors.append(f'unsupported platform {sys.platform!r}; AEE gateway targets Linux')
    facts.append(f'platform={sys.platform}')
    facts.append(f'arch={os.uname().machine}')
    facts.append(f'uid={os.getuid()} user={os.environ.get("USER", "?")}')
    facts.append(f'host={socket.gethostname()}')

    # Schema contract itself must be internally consistent.
    schema_errors = validate_examples()
    if schema_errors:
        errors.append(f'profile schema contract invalid: {schema_errors}')

    # Release tree sanity.
    release = Path(args.release_dir).resolve()
    gateway = release / 'mcp_gateway.py'
    if not gateway.is_file():
        errors.append(f'release tree invalid: {gateway} missing '
                      '(build an immutable release per docs/deployment.md §3 or pass --release-dir)')
    else:
        facts.append(f'release_dir={release}')
        facts.append(f'gateway_script_sha256={_sha256(gateway)}')
    py_literal = Path(_python_literal(args))
    py_bin = py_literal.resolve()
    if not py_bin.is_file():
        errors.append(f'interpreter missing: {py_bin} (release build should contain .venv/bin/python)')
    else:
        facts.append(f'python={py_bin}')
        if args.python is None:
            # A release venv interpreter is normally a symlink into the shared
            # toolchain: resolving it in the rendered unit would bypass the
            # venv (pyvenv.cfg sits beside the symlink, not beside the target)
            # and the gateway would import nothing. The unit must name the
            # venv wrapper path as-is; require venv evidence for it.
            if not (py_literal.parent.parent / 'pyvenv.cfg').is_file():
                errors.append(f'release interpreter is not a venv wrapper: '
                              f'no pyvenv.cfg beside {py_literal} '
                              '(build the release venv per docs/deployment.md §3)')

    # Env file: schema-conformant (var names/shape only; values are not recorded).
    env_path = Path(args.env_path).expanduser().resolve()
    env_fields = None
    if not env_path.is_file():
        errors.append(
            f'env file missing: {env_path}. Start from '
            f'config/profiles/{profile}.env.example, replace placeholders with '
            'host-owned values, chmod 0600, then re-run. Secret VALUES are never '
            'generated by this installer.')
    else:
        env_findings = validate_env_path(env_path, profile)
        if env_findings:
            errors.extend(env_findings)
        mode = env_path.stat().st_mode & 0o777
        if mode != 0o600:
            errors.append(f'env file mode is {oct(mode)}; must be 0600 (operator-owned secrets)')
        facts.append(f'env_path={env_path}')
        try:
            env_fields = parse_env(env_path.read_text())
            facts.append('env_keys=' + ','.join(sorted(env_fields)))
        except (OSError, ValueError) as exc:
            errors.append(f'env file unreadable or malformed: {exc}')

    # Port availability: bind probe, never reads credential material. The
    # probe port must agree with the env's own AEE_MCP_PORT when present.
    if env_fields and 'AEE_MCP_PORT' in env_fields:
        try:
            env_port = int(env_fields['AEE_MCP_PORT'])
        except ValueError:
            errors.append(f"env AEE_MCP_PORT is not an integer: {env_fields['AEE_MCP_PORT']!r}")
        else:
            if env_port != args.port:
                errors.append(f'--port {args.port} does not match env AEE_MCP_PORT={env_port}; '
                              'pass the same --port the gateway env declares')
    probe = socket.socket()
    try:
        probe.bind(('127.0.0.1', args.port))
        probe.close()
        facts.append(f'port={args.port} free=true')
    except OSError as exc:
        probe.close()
        errors.append(f'port {args.port} unavailable ({exc.errno}: {os.strerror(exc.errno)})')
        facts.append(f'port={args.port} free=false')

    # Disk headroom.
    root_free = shutil.disk_usage(Path.home()).free
    facts.append(f'home_free_bytes={root_free}')
    if root_free < 512 * 1024 * 1024:
        errors.append('less than 512MB free under the installation root')

    # systemd reachability (user scope) — read-only probe.
    if profile == 'os-native':
        if not getattr(args, 'unit_mode_user', True):
            errors.append('os-native profile installs a user unit; use --unit-mode user')
        units_dir = Path(args.user_unit_dir or _default_units_dir()).expanduser()
        if not units_dir.is_dir():
            warnings.append(f'systemd user unit dir {units_dir} does not exist yet (created on apply)')
        if args.systemd_bin and shutil.which(args.systemd_bin) is None:
            warnings.append(f'systemctl not found at {args.systemd_bin}; '
                            'unit will be written but enable/daemon-reload steps will be reported pending')
        linger = Path('/var/lib/systemd/linger') / os.environ.get('USER', Path.home().name)
        facts.append(f'user_lingering={"enabled" if linger.exists() else "disabled"}')
        if not linger.exists():
            warnings.append(
                'user lingering is NOT enabled: the user gateway unit will not survive '
                'logout or cold boot. Enable ONLY by explicit operator choice: '
                '`loginctl enable-linger <user>` (this installer never does it).')

    # Restricted profile: staging-only, no privilege acquisition.
    if profile == 'restricted':
        if not args.staging_dir:
            errors.append('restricted profile requires --staging-dir for staged artifacts')
        if args.apply and args.unit_mode_user:
            errors.append('restricted profile installs system units; the installer only '
                          'stages artifacts and prints operator commands')
        facts.append('restricted_system_units=staged-only')

    # Adapter discovery report (non-fatal; surfaced in receipt + aee_agents).
    adapter_facts, adapter_warnings = _adapter_discovery_report()
    facts.extend(adapter_facts)
    warnings.extend(adapter_warnings)

    # Trusted dispatch presence (os-native): report, never enforce.
    policy = os.getenv('AEE_TRUSTED_DISPATCH_POLICY')
    if policy:
        p = Path(policy)
        facts.append(f'trusted_dispatch_policy={p} exists={p.is_file()}')
        if not p.is_file():
            warnings.append('AEE_TRUSTED_DISPATCH_POLICY points at a missing file: '
                            'admission policy() raises at runtime and write/autonomous '
                            'dispatch fails closed (the gateway never runs degraded)')
    else:
        warnings.append('AEE_TRUSTED_DISPATCH_POLICY not set in this environment: '
                        'without the trusted policy, write/autonomous stay subject to '
                        'legacy per-job fail-closed gates (never silently enabled)')

    # Install collision: distinguish this installer's own units (verified
    # sidecar marker + unit hash) from unmanaged pre-existing units.
    unit_path = _unit_path(args)
    sidecar = Path(str(unit_path) + '.aee-installer.json')
    if unit_path.exists() and not _sidecar_matches(unit_path, sidecar) and not args.upgrade_authorized:
        errors.append(f'existing unmanaged installation found: {unit_path}; this installer is '
                      'idempotent for its own units but an unmanaged unit is present — '
                      'pass --upgrade-authorized after review, or --check to inspect')
    elif unit_path.exists() and _sidecar_matches(unit_path, sidecar):
        warnings.append(f'existing own installation {unit_path}; idempotent re-run '
                        '(byte-identical unit produces no change; changes take a backup)')
    elif unit_path.exists():
        warnings.append(f'upgrading over existing unit {unit_path} (pre-change backup taken)')
    return errors, warnings, facts


def _sidecar_matches(unit_path, sidecar):
    """True only when the sidecar is this installer's intact marker FOR this unit.

    Existence alone is not enough: the marker must parse, carry this receipt
    schema, and its recorded unit_sha256 must equal the on-disk unit — a
    planted or stale marker does not make a foreign unit 'managed'.
    """
    if not sidecar.is_file():
        return False
    try:
        data = json.loads(sidecar.read_text())
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict) or data.get('marker') != RECEIPT_SCHEMA:
        return False
    recorded = data.get('unit_sha256')
    if not recorded:
        return False
    try:
        return recorded == _sha256(unit_path)
    except OSError:
        return False


def _adapter_discovery_report():
    facts, warnings = [], []
    try:
        from aee.mcp_runtime.job_adapters import adapter_specs, resolve_adapter, JobError
    except Exception as exc:  # pragma: no cover - defensive
        return [f'adapter_registry_unavailable={type(exc).__name__}'], \
               ['adapter discovery report unavailable in this environment']
    from aee.mcp_runtime.job_adapters import AGENT_NAMES
    for agent in sorted(AGENT_NAMES):
        try:
            _spec, executable = resolve_adapter(agent)
            facts.append(f'adapter[{agent}]=resolved:{executable}')
        except JobError as exc:
            code = getattr(exc, 'code', None) or getattr(exc, 'error_code', 'unknown')
            facts.append(f'adapter[{agent}]=not_resolved:{code}')
            warnings.append(str(exc))
    return facts, warnings


def _unit_path(args):
    if args.profile == 'os-native':
        unit_name = args.user_unit_name or 'aee-gateway.service'
        return Path(args.user_unit_dir or _default_units_dir()).expanduser().resolve() / unit_name
    staging = Path(args.staging_dir).expanduser().resolve() if args.staging_dir \
        else Path('/tmp/aee-restricted-staging')
    return staging / 'aee-p2c-gateway@.service'


# ---------------------------------------------------------------------------
# Rendering / apply
# ---------------------------------------------------------------------------

def _render_unit(args, env_path, workdir):
    if args.profile == 'os-native':
        template = ROOT / 'config' / 'profiles' / 'systemd' / 'aee-gateway-user.service.example'
        text = template.read_text()
        substitutions = {
            '<RELEASE_DIR>': str(Path(args.release_dir).resolve()),
            # The venv wrapper path must survive symlink resolution intact:
            # unit ExecStart names the release venv script, never the resolved
            # interpreter (see the preflight venv-evidence rule).
            '<PYTHON>': _python_literal(args),
            '<ENV_FILE>': str(env_path),
            '<STATE_DIR>': str(Path(args.state_dir or Path(args.env_path).expanduser().parent).resolve()),
        }
        for key, value in substitutions.items():
            text = text.replace(key, value)
        left = sorted({m[1:] for m in __import__('re').findall(r'<[A-Z_]+>', text)})
        if left:
            raise ValueError(f'unfilled placeholders remain in rendered unit: {left}')
        return text
    # restricted: reuse the canonical reviewed P2C unit template verbatim
    # (static paths; the operator places env/units/account prerequisites).
    template = ROOT / 'config' / 'p2c' / 'systemd' / 'aee-p2c-gateway@.service'
    return template.read_text()


def _backup(paths, backup_root, *, provenance=None):
    """Copy ONLY the named managed files into a provenance-stamped backup."""
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S.%f')  # microsecond
    dest = Path(backup_root).expanduser().resolve() / stamp
    made = []
    for p in paths:
        p = Path(p)
        if p.exists():
            dest.mkdir(parents=True, exist_ok=True)
            target = dest / p.name
            shutil.copy2(p, target)
            os.chmod(target, 0o644)
            made.append({'original': str(p), 'backup': str(target),
                         'sha256': _sha256(p), 'mode': oct(p.stat().st_mode & 0o777)})
    if not made:
        return None, []  # nothing to back up => no stamp, no churn (F-4)
    (dest / 'BACKUP-META.json').write_text(json.dumps(
        {'created_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
         'profile': (provenance or {}).get('profile'),
         'unit_path': (provenance or {}).get('unit_path'),
         'env_path': (provenance or {}).get('env_path'),
         'entries': made}, indent=1))
    return str(dest), made


def apply_args(args):
    """Execute or dry-run the transaction. Returns receipt dict."""
    env_path = Path(args.env_path).expanduser().resolve()
    workdir = Path(args.state_dir or env_path.parent).resolve()
    unit_path = _unit_path(args)
    try:
        unit_text = _render_unit(args, env_path, workdir)
    except (OSError, ValueError, KeyError, IndexError) as exc:
        return {'result': 'PREFLIGHT_FAILED',
                'errors': [f'unit render failed: {type(exc).__name__}: {exc}'],
                'warnings': [], 'facts': []}, 1
    errors, warnings, facts = preflight(args)
    if errors:
        return {'result': 'PREFLIGHT_FAILED', 'errors': errors, 'warnings': warnings,
                'facts': facts}, 1

    changed = []
    backups_dir = Path(args.backup_dir or '~/.local/state/aee-installer/backups').expanduser()
    unit_sha = hashlib.sha256(unit_text.encode()).hexdigest()
    existing_sha = _sha256(unit_path) if unit_path.exists() else None
    sidecar_path = Path(str(unit_path) + '.aee-installer.json')
    unit_changed = existing_sha != unit_sha
    prefix = '' if args.apply else 'would-'

    # Backups: only files about to change are copied (never the operator env).
    backup_ref, made_backups = None, []
    if args.apply and unit_changed:
        provenance = {'profile': args.profile, 'unit_path': str(unit_path),
                      'env_path': str(env_path)}
        backup_ref, made_backups = _backup([unit_path], backups_dir, provenance=provenance)

    try:
        if args.apply:
            # env file: only permissions are managed (values are operator-
            # owned; the prior mode is recorded, never copied or archived).
            if (env_path.stat().st_mode & 0o777) != 0o600:
                prior_mode = oct(env_path.stat().st_mode & 0o777)
                os.chmod(env_path, 0o600)
                changed.append(f'chmod 0600 {env_path} (prior mode {prior_mode})')

        # Apply-time TOCTOU guard: refuse to write over a unit whose
        # managed-ness changed between preflight and this write.
        if (args.apply and unit_path.exists() and existing_sha is not None
                and not _sidecar_matches(unit_path, sidecar_path)
                and not args.upgrade_authorized):
            return {'result': 'APPLY_FAILED',
                    'errors': ['unit/its marker changed between preflight and '
                               'apply; refusing write (re-run to re-preflight)'],
                    'note': 'the env file mode was already corrected to 0600 as '
                            'part of this transaction (fail-closed direction; '
                            'only permissions, values untouched)',
                    'backups_dir': backup_ref,
                    'backups': [b['original'] for b in made_backups]}, 2

        # Unit mode is idempotently corrected even when bytes are identical
        # (a drifted 0600 unit must not stay 0600 with changed: []); dry-run
        # reports the same would-be correction.
        if unit_path.exists() and (unit_path.stat().st_mode & 0o777) != 0o644:
            if args.apply:
                os.chmod(unit_path, 0o644)
            changed.append(f'{prefix}chmod 0644 {unit_path}')

        # Parsed once inside the guarded region; values are used only for
        # the job-store path, never recorded in the receipt.
        env_fields = parse_env(env_path.read_text())

        if args.profile == 'os-native':
            if args.apply and unit_changed:
                unit_path.parent.mkdir(parents=True, exist_ok=True)
                unit_path.write_text(unit_text)
                os.chmod(unit_path, 0o644)
            if unit_changed:
                changed.append(f'{prefix}write unit {unit_path}')
            jobs_dir = env_fields.get('A3_JOB_STORE_DIR')
            if jobs_dir and not Path(jobs_dir).exists():
                if args.apply:
                    Path(jobs_dir).mkdir(parents=True, exist_ok=True)
                    os.chmod(jobs_dir, 0o700)
                changed.append(f'{prefix}create operator job-store dir {jobs_dir} '
                               '(A3_JOB_STORE_DIR, 0700)')
            systemctl_actions = _maybe_systemctl(args, unit_path)
        else:
            # restricted: stage the canonical P2C unit + print operator
            # commands; the operator's env is installed BY THE OPERATOR
            # (never copied here). Sidecar marker applies to staging too, so
            # a re-run is idempotent rather than refused as unmanaged.
            if args.apply and unit_changed:
                staging = Path(args.staging_dir).expanduser().resolve()
                staging.mkdir(parents=True, exist_ok=True, mode=0o700)
                unit_path.write_text(unit_text)
                os.chmod(unit_path, 0o644)
            if unit_changed:
                changed.append(f'{prefix}stage restricted unit → {unit_path}')
            elif args.apply:
                changed.append('stage restricted unit: byte-identical, '
                               f'{unit_path} left untouched (no backup taken)')
            systemctl_actions = ['operator commands printed; no systemctl action taken',
                                 f'sudo install -o root -g root -m 0644 {unit_path} /etc/systemd/system/aee-p2c-gateway@.service',
                                 f'sudo install -o root -g root -m 0600 {env_path} /etc/aee/gateway-restricted.env',
                                 'sudo systemctl daemon-reload && sudo systemctl enable --now aee-p2c-gateway@restricted.service',
                                 'broker unit + runtime slice + accounts + manifests + deployment gate '
                                 'are prerequisites: docs/deployment.md §3–4 and docs/fresh-host-bootstrap.md']

        # Sidecar marker, both profiles (written next to the managed unit;
        # for restricted it lives in the staging dir): makes a re-run an
        # idempotent no-op instead of an unmanaged-collision refusal.
        try:
            prior_marker = json.loads(sidecar_path.read_text())
        except (OSError, ValueError):
            prior_marker = None
        marker_changed = not (isinstance(prior_marker, dict)
                              and prior_marker.get('marker') == RECEIPT_SCHEMA
                              and prior_marker.get('unit_sha256') == unit_sha)
        if marker_changed:
            if args.apply:
                if args.profile == 'restricted' and not unit_path.parent.exists():
                    unit_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                sidecar_path.write_text(json.dumps(
                    {'marker': RECEIPT_SCHEMA,
                     'installed_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                     'unit_sha256': unit_sha}, indent=1))
                os.chmod(sidecar_path, 0o644)
            changed.append(f'{prefix}write sidecar {sidecar_path.name}')
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        # N-4: no bare traceback on apply; the APPLY_FAILED receipt (exit 2)
        # preserves the backup pointer so the operator can roll back.
        return {'result': 'APPLY_FAILED',
                'errors': [f'{type(exc).__name__}: {exc}'],
                'backups_dir': backup_ref,
                'backups': [b['original'] for b in made_backups],
                'note': 'backups (if any) are preserved; recover with --rollback-last'}, 2

    receipt = {
        'result': 'OK',
        'schema': RECEIPT_SCHEMA,
        'created_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        'profile': args.profile,
        'mode': 'apply' if args.apply else ('check' if getattr(args, 'check', False) else 'dry-run'),
        'release_dir': str(Path(args.release_dir).resolve()),
        'env_path': str(env_path),
        'env_keys': sorted(env_fields),
        'unit_path': str(unit_path),
        'unit_sha256': unit_sha,
        'changed': changed,
        'unchanged': ['env values (operator-owned; installer touches permissions only)',
                      'existing jobs/state', 'credentials of any kind'],
        'backups_dir': backup_ref,
        'backups': [b['original'] for b in made_backups],
        'systemctl': systemctl_actions,
        'warnings': warnings,
        'facts': facts,
        'rollback_command': f'{Path(__file__).name} --profile {args.profile} --rollback-last '
                            f'--backup-dir {backups_dir}',
        'rollback_scope': 'restores installer-managed unit files changed by the last apply; '
                          'env values and job state are operator data and are never backed up '
                          'or altered by this tool',
        'cold_boot_note': ('os-native: survives reboot only with user lingering '
                           '(loginctl enable-linger) - operator decision, never automatic'
                           if args.profile == 'os-native' else
                           'restricted: system units enabled by operator commands'),
        'idempotency': 'safe to re-run; byte-identical inputs rewrite nothing '
                       '(unit and sidecar hash-compared) and never restart or reload',
    }
    if args.receipt:
        try:
            Path(args.receipt).expanduser().resolve().write_text(json.dumps(receipt, indent=1))
        except OSError as exc:
            # R3-N3: the installation itself COMPLETED — do not report
            # APPLY_FAILED, or automation would roll back a good install.
            return {'result': 'APPLY_OK_RECEIPT_FAILED',
                    'errors': [f'receipt write failed: {type(exc).__name__}: {exc}'],
                    'backups_dir': backup_ref,
                    'backups': [b['original'] for b in made_backups],
                    'note': 'the installation itself completed; re-run with a '
                            'writable receipt path if a receipt is required'}, 2
    return receipt, 0


def _maybe_systemctl(args, unit_path):
    """Run user-scope systemctl steps if requested and available; never fails apply."""
    actions = []
    if not args.apply or args.profile != 'os-native':
        return actions
    systemctl = args.systemd_bin or shutil.which('systemctl')
    if args.enable and systemctl:
        for cmd in (['systemctl', '--user', 'daemon-reload'],
                    ['systemctl', '--user', 'enable', unit_path.name]):
            proc = subprocess.run([systemctl, *cmd[1:]], capture_output=True, text=True)
            actions.append(f"{'ok' if proc.returncode == 0 else 'failed'}: {cmd} "
                           f"rc={proc.returncode}")
    else:
        actions.append('enable step skipped (pass --enable to run `systemctl --user '
                       f'daemon-reload && systemctl --user enable {unit_path.name}`)')
    if args.start and systemctl:
        proc = subprocess.run([systemctl, '--user', 'restart', unit_path.name],
                              capture_output=True, text=True)
        actions.append(f"{'ok' if proc.returncode == 0 else 'failed'}: user restart {unit_path.name} "
                       f"rc={proc.returncode} — restart only on explicit --start")
    return actions


def rollback_last(args):
    """Restore the most recent backup stamp that matches the requested profile.

    Hardened: profile is REQUIRED (no cross-profile restore by omission); a
    stamp's entries are restored only to the manifest's own provenance
    unit path, with backup content verified against the recorded sha256
    before any copy — a tampered or foreign BACKUP-META.json cannot be used
    to overwrite arbitrary files or apply arbitrary modes.
    """
    if not args.profile:
        return {'result': 'ROLLBACK_REQUIRES_PROFILE',
                'note': 'pass the profile(s) recorded in the BACKUP-META.json of '
                        'the backups to restore; refusing a profile-less '
                        'rollback over a shared backup root'}, 1
    backup_root = Path(args.backup_dir or '~/.local/state/aee-installer/backups').expanduser()
    stamps = sorted((d for d in backup_root.iterdir() if d.is_dir()),
                    key=lambda d: d.name, reverse=True) if backup_root.is_dir() else []
    for stamp in stamps:
        try:
            meta = json.loads((stamp / 'BACKUP-META.json').read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(meta, dict):
            continue  # a non-dict BACKUP-META is not one of our stamps; skip
                      # it (and keep scanning older stamps) instead of raising
        if meta.get('profile') != args.profile:
            continue  # never cross-profile restore (shared backup roots happen)
        if not meta.get('unit_path'):
            continue  # legacy/foreign stamp without provenance: fail closed
        restored, declined = [], []
        for entry in meta.get('entries') or []:
            try:
                mode = int(entry.get('mode', '0o644'), 8)
            except (AttributeError, ValueError, TypeError):
                declined.append(f'declined malformed entry {entry!r} (unparseable mode)')
                continue
            # R3-N1: bounds must be checked on BOTH sides — Python's os.chmod
            # wraps negative ints into a 32-bit payload (setgid/sticky bits),
            # so a negative mode would silently mangle the restored unit.
            if mode < 0 or mode > 0o7777:
                declined.append(f'declined out-of-range mode {entry.get("mode")!r}')
                continue
            try:
                src, dst = Path(entry['backup']), Path(entry['original'])
            except (KeyError, TypeError):
                declined.append("declined malformed entry (missing or invalid "
                                "'backup'/'original' keys)")
                continue
            if str(dst) != str(meta['unit_path']):
                declined.append(f'declined out-of-provenance restore target: {dst}')
                continue
            if not src.is_file():
                declined.append(f'backup copy missing: {src}')
                continue
            try:
                if _sha256(src) != entry.get('sha256'):
                    declined.append(f'backup integrity mismatch (sha256): {src}')
                    continue
            except OSError as exc:
                declined.append(f'backup unreadable: {src} ({exc})')
                continue
            # copy LAST: every validation that can decline has passed, so a
            # half-completed restore on a malformed entry is impossible
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            os.chmod(dst, mode)
            restored.append({'restored': str(dst), 'from': str(src),
                             'mode': entry.get('mode', '0o644')})
        if not restored:
            if declined:
                return {'result': 'ROLLBACK_BLOCKED', 'stamp': stamp.name,
                        'declined': declined,
                        'note': 'backup stamp failed integrity/provenance checks; '
                                'nothing was modified'}, 1
            continue
        return {'result': 'ROLLBACK_OK', 'stamp': stamp.name,
                'profile': meta.get('profile'), 'restored': restored,
                'declined': declined}, 0
    if not stamps:
        return {'result': 'ROLLBACK_NOTHING_TO_RESTORE'}, 1
    return {'result': 'ROLLBACK_NOTHING_TO_RESTORE',
            'note': f'no backup stamps matching profile {args.profile!r} under '
                    f'{backup_root} (never crossing profiles)'}, 1


def uninstall(args):
    if not args.profile:
        args.profile = 'os-native'  # default: the os-native user unit
    unit_path = _unit_path(args)
    sidecar = Path(str(unit_path) + '.aee-installer.json')
    removed, would = [], []
    for path in (unit_path, sidecar):
        if path.exists():
            if args.apply:
                path.unlink()
                removed.append(str(path))
            else:
                would.append(f'would-remove {path}')
        else:
            would.append(f'{path} (absent)')
    if args.apply:
        state = 'UNINSTALL_OK'
        listed = removed
    elif any('would-remove' in w for w in would):
        state = 'UNINSTALL_DRY_RUN'
        listed = would
    else:
        state = 'UNINSTALL_NOTHING_INSTALLED'
        listed = would
    return {'result': state, 'removed': listed,
            'note': 'env file and job state are operator data; never auto-removed'}, 0


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--profile', choices=sorted(load_schema()['profiles']),
                        help='deployment profile name (required for check/dry-run/apply)')
    parser.add_argument('--release-dir',
                        help='prepared immutable release tree containing mcp_gateway.py '
                             '(required for check/dry-run/apply)')
    parser.add_argument('--python', help='interpreter path (default <release>/.venv/bin/python)')
    parser.add_argument('--env-path', help='operator-owned env file (0600) '
                                           '(required for check/dry-run/apply)')
    parser.add_argument('--port', type=int, default=8791)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--check', action='store_true', help='preflight only; no writes')
    mode.add_argument('--dry-run', action='store_true', help='full plan without writes')
    mode.add_argument('--apply', action='store_true', help='perform the installation transaction')
    parser.add_argument('--user-unit-dir', help='override the systemd user unit dir '
                                                '(default: XDG_CONFIG_HOME or ~/.config + /systemd/user)')
    parser.add_argument('--user-unit-name', help='override aee-gateway.service unit name')
    parser.add_argument('--state-dir', help='mutable state hint recorded in receipt')
    parser.add_argument('--staging-dir', help='restricted profile: staging directory')
    parser.add_argument('--unit-mode', choices=['user', 'system'], default='user',
                        help='target unit scope: user (os-native default) or system '
                             '(restricted profile; installer only stages artifacts — '
                             'an --apply at the restricted/user combination is refused)')
    parser.add_argument('--systemd-bin', help='systemctl path (default: PATH)')
    parser.add_argument('--enable', action='store_true', help='also daemon-reload + enable (user scope)')
    parser.add_argument('--start', action='store_true', help='ALSO restart the user unit (explicit opt-in)')
    parser.add_argument('--upgrade-authorized', action='store_true',
                        help='acknowledge replacing a pre-existing/foreign unit (backup taken)')
    parser.add_argument('--rollback-last', action='store_true')
    parser.add_argument('--uninstall', action='store_true')
    parser.add_argument('--backup-dir', help='backup root (default ~/.local/state/aee-installer/backups)')
    parser.add_argument('--receipt', help='write receipt JSON to this path')
    parser.add_argument('--launchd-label', help='unique reverse-DNS macOS LaunchAgent label')
    parser.add_argument('--source-sha', help='full SHA of the prepared macOS release checkout')
    parser.add_argument('--legacy-store-identity',
                        help='reviewed JSON job-store identity for offline macOS migration or rollback')
    args = parser.parse_args()
    args.unit_mode_user = args.unit_mode == 'user'

    selected = [n for n in ('check', 'dry_run', 'apply', 'rollback_last', 'uninstall')
                if getattr(args, n)]
    if len(selected) > 1:
        parser.error('at most one of --check/--dry-run/--apply/--rollback-last/'
                     '--uninstall may be given')

    if sys.platform == 'darwin':
        from scripts import install_aee_gateway_launchd
        if not selected or (not (args.rollback_last or args.uninstall)
                            and not all((args.profile, args.release_dir, args.env_path))):
            parser.error('macOS requires a mode, profile, release and env (except maintenance modes)')
        receipt, code = install_aee_gateway_launchd.deployment(
            args, _python_literal(args) if args.release_dir else None)
        if args.receipt:
            try:
                with open(args.receipt, 'x', encoding='utf-8') as output:
                    json.dump(receipt, output, indent=2)
            except OSError:
                receipt['receipt_error'] = 'Could not create receipt file'
                code = 2
        print(json.dumps(receipt, indent=1))
        sys.exit(code)
    if args.launchd_label or args.source_sha or args.legacy_store_identity:
        parser.error('launchd options require macOS')

    if args.rollback_last or args.uninstall:
        # Maintenance modes: provenance comes from backup METAs; the release
        # tree and env are irrelevant. Rollback MUST carry the profile (the
        # BACKUP-META profile filter is fail-closed otherwise).
        if args.rollback_last and not args.profile:
            parser.error('--rollback-last requires --profile (os-native or '
                         'restricted) so a shared backup root never restores '
                         'another profile\'s stamp')
        if args.rollback_last:
            receipt, code = rollback_last(args)
        else:
            receipt, code = uninstall(args)
    else:
        if not (args.check or args.dry_run or args.apply):
            parser.error('one of --check, --dry-run or --apply is required')
        missing = [n for n in ('profile', 'release_dir', 'env_path')
                   if getattr(args, n) is None]
        if missing:
            parser.error('the following are required for ' +
                         ('--check/--dry-run/--apply: ' + ', '.join(missing)))
        receipt, code = apply_args(args)
    print(json.dumps(receipt, indent=1))
    sys.exit(code)


if __name__ == '__main__':
    main()
