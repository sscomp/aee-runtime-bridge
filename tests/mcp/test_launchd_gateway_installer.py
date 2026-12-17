"""LaunchAgent plan safety checks. Native activation is qualified separately."""
from argparse import Namespace
import json
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from aee.mcp_runtime.store import JobStore, JobError
from scripts import install_aee_gateway_launchd as launchd


class LaunchdInstaller(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='aee install test ')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.state = self.root / 'installer state'
        self.state.mkdir(mode=0o700)
        self.units = self.root / 'LaunchAgents'
        self.units.mkdir(mode=0o700)
        self.jobs = self.root / 'jobs'
        self.jobs.mkdir(mode=0o700)
        self.env = self.root / 'gateway env'
        self.env.write_text('AEE_MCP_HOST=127.0.0.1\nAEE_MCP_PORT=17779\nAEE_MCP_SURFACE=restricted\n'
                            'AEE_MCP_REQUIRE_AUTH=true\nMCP_BRIDGE_API_KEY=fixture-bearer\n'
                            f'A3_JOB_STORE_DIR={self.jobs}\n')
        self.env.chmod(0o600)
        self.label = 'org.aee.fixture'
        self.unit = self.units / (self.label + '.plist')
        self.mark = self.state / (self.label + '.json')
        self.previous = self.state / (self.label + '.previous.json')
        self.store = JobStore(self.jobs, job_id_prefix='N2FIXJOB')
        self.addCleanup(self.store.close)

    def test_private_config_with_spaces(self):
        self.assertEqual(launchd.gateway_env(self.env, 17779)['A3_JOB_STORE_DIR'], str(self.jobs))
        self.env.chmod(0o644)
        with self.assertRaisesRegex(ValueError, 'private gateway environment'):
            launchd.gateway_env(self.env, 17779)

    def test_unsafe_bind_and_loader_overrides_are_rejected(self):
        good = self.env.read_text()
        for contents in (good.replace('127.0.0.1', '0.0.0.0'), good + 'PYTHONPATH=/fixture\n',
                         good + 'PATH=/usr/bin:.\n', good + 'AEE_RUNTIME_MANIFEST=/tmp/manifest\n'):
            with self.subTest(contents=contents.splitlines()[-1]):
                self.env.write_text(contents)
                with self.assertRaises(ValueError):
                    launchd.gateway_env(self.env, 17779)

    def test_unmanaged_definition_rejected(self):
        unit = self.units / 'org.aee.fixture.plist'
        unit.write_text('foreign')
        with patch.object(launchd, 'launchd', return_value=subprocess.CompletedProcess([], 113)):
            with self.assertRaisesRegex(ValueError, 'label collision'):
                launchd.ownership(unit, self.state / 'missing.json', 'gui/501')
        self.assertEqual(unit.read_text(), 'foreign')

    def test_no_gui_session_fails_before_files_or_launchd_mutation(self):
        args = Namespace(profile='os-native', unit_mode_user=True, systemd_bin=None,
                         user_unit_name=None, staging_dir=None, backup_dir=None,
                         launchd_label='org.aee.fixture', apply=False)
        with patch.object(launchd.os, 'getuid', return_value=501), \
                patch.object(launchd.platform, 'machine', return_value='arm64'), \
                patch.object(launchd, 'launchd', return_value=subprocess.CompletedProcess([], 113)) as ipc:
            result, code = launchd.deployment(args, 'unused')
        self.assertEqual(code, 1)
        self.assertIn('GUI session', result['errors'][0])
        ipc.assert_called_once_with('print', 'gui/501')
        self.assertEqual(list(self.state.iterdir()), [])

    def test_busy_service_is_not_booted_out(self):
        record = self.store.create('codex', 'fixture', str(self.root), 'read_only')
        binding = launchd.job_store_identity({'A3_JOB_STORE_DIR': str(self.jobs)})
        other = self.root / 'other-jobs'
        other.mkdir(mode=0o700)
        self.env.write_text(self.env.read_text().replace(str(self.jobs), str(other)))
        current = {'unit': str(self.unit), 'definition': 'old', 'job_store': binding, 'port': 17779}
        launchd.install_generation(self.unit, self.mark, current)
        with patch.object(launchd, 'launchd', return_value=self.loaded()) as ipc:
            receipt, code = launchd.deployment(self.args(uninstall=True), 'unused')
        self.assertEqual(code, 1)
        self.assertIn('queue is busy', receipt['errors'][0])
        self.assertTrue(all(call.args[0] == 'print' for call in ipc.call_args_list))
        self.assertEqual(self.store.get(record['job_id'])['status'], 'queued')
        self.assertEqual(self.unit.read_text(), 'old')

    def test_maintenance_uses_real_store_record_validation(self):
        record = self.store.create('codex', 'fixture', str(self.root), 'read_only')
        path = self.jobs / (record['job_id'] + '.json')
        queued = path.read_bytes()
        self.store.close()
        binding = launchd.job_store_identity({'A3_JOB_STORE_DIR': str(self.jobs)})
        with self.assertRaisesRegex(JobError, 'queue is not drained'):
            with launchd.maintenance_lease(**binding):
                self.fail('maintenance admitted over an active record')
        self.assertEqual(path.read_bytes(), queued)
        alternate = self.root / 'alternate-record'
        alternate.write_bytes(queued)
        path.unlink()
        path.symlink_to(alternate)
        with self.assertRaises(JobError) as caught:
            with launchd.maintenance_lease(**binding):
                self.fail('maintenance skipped a linked record')
        self.assertEqual(caught.exception.code, 'JOB_STORE_CORRUPT')

    def test_maintenance_refuses_replaced_directory_and_legacy_binding(self):
        binding = launchd.job_store_identity({'A3_JOB_STORE_DIR': str(self.jobs)})
        self.jobs.rename(self.root / 'moved-jobs')
        self.jobs.mkdir(mode=0o700)
        with self.assertRaisesRegex(JobError, 'identity changed'):
            with launchd.maintenance_lease(**binding, create=True):
                self.fail('maintenance admitted over a replacement store')
        launchd.install_generation(self.unit, self.mark, {'unit': str(self.unit), 'definition': 'old'})
        with patch.object(launchd, 'launchd', return_value=self.loaded()) as ipc:
            receipt, code = launchd.deployment(self.args(uninstall=True), 'unused')
        self.assertEqual(code, 1)
        self.assertIn('migrate it offline', receipt['errors'][0])
        self.assertTrue(all(call.args[0] == 'print' for call in ipc.call_args_list))

    def args(self, **overrides):
        values = dict(profile='os-native', unit_mode_user=True, systemd_bin=None, user_unit_name=None,
                      staging_dir=None, backup_dir=None, launchd_label=self.label, apply=False, start=False,
                      enable=False, uninstall=False, rollback_last=False, user_unit_dir=str(self.units),
                      state_dir=str(self.state))
        return Namespace(**(values | overrides))

    def loaded(self):
        return subprocess.CompletedProcess([], 0, f'path = {self.unit}\npid = 7100\n')

    def test_failed_update_restores_unit_marker_service_and_older_rollback(self):
        for failure in ('stop-convergence', 'bootstrap', 'readiness', 'partial-write', 'recovery'):
            with self.subTest(failure=failure):
                self.assert_update_recovery(failure)

    def assert_update_recovery(self, failure):
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            port = listener.getsockname()[1]
        # The fixture's manager records service state without starting any process.
        binding = launchd.job_store_identity({'A3_JOB_STORE_DIR': str(self.jobs)})
        current = {'unit': str(self.unit), 'definition': 'original', 'env': str(self.env),
                   'job_store': binding, 'port': port, 'source_sha': 'a' * 40}
        target = current | {'definition': 'candidate', 'source_sha': 'b' * 40}
        launchd.install_generation(self.unit, self.mark, current)
        launchd.atomic_write(self.previous, b'older rollback generation')
        loaded = current['definition']
        attempts = []
        stopped = 0
        recovery_path = self.mark.with_suffix('.recovery.json')
        recovery_path.unlink(missing_ok=True)

        def manager(action, *_):
            nonlocal loaded
            if action == 'print':
                return self.loaded() if loaded else subprocess.CompletedProcess([], 113, '')
            if action == 'bootout':
                attempts.append(('bootout', loaded))
                loaded = None
            if action == 'bootstrap':
                definition = self.unit.read_text()
                attempts.append(('bootstrap', definition))
                if failure == 'bootstrap' and definition == 'candidate':
                    return subprocess.CompletedProcess([], 1)
                loaded = definition
            return subprocess.CompletedProcess([], 0)

        def ready(*_):
            with self.assertRaisesRegex(JobError, 'already active'):
                self.store.create('codex', 'fixture', str(self.root), 'read_only')
            if (loaded == 'candidate' and failure in {'readiness', 'recovery'}
                    or loaded == 'original' and failure == 'recovery'):
                raise RuntimeError('fixture readiness failure')

        def retired(*_):
            nonlocal stopped
            stopped += 1
            if failure == 'stop-convergence' and stopped == 1:
                raise RuntimeError('fixture retirement timeout after bootout')

        atomic_write = launchd.atomic_write

        def write(path, data):
            if failure == 'partial-write' and path == self.mark and b'candidate' in data:
                raise OSError('fixture marker write failure')
            atomic_write(path, data)

        args = self.args(apply=True)
        with patch.object(launchd, 'launchd', side_effect=manager), \
                patch.object(launchd, 'valid_generation', return_value=binding), \
                patch.object(launchd, 'inspect_plan', return_value={'generation': target}), \
                patch.object(launchd, 'wait_ready', side_effect=ready), \
                patch.object(launchd, 'wait_stopped', side_effect=retired), \
                patch.object(launchd, 'atomic_write', side_effect=write):
            receipt, code = launchd.deployment(args, 'unused')
        self.assertEqual(code, 1)
        self.assertEqual(receipt['result'], 'ROLLBACK_FAILED' if failure == 'recovery' else 'APPLY_FAILED')
        self.assertEqual(self.unit.read_text(), current['definition'])
        self.assertEqual(json.loads(self.mark.read_bytes()), current)
        self.assertEqual(self.previous.read_bytes(), b'older rollback generation')
        self.assertEqual(loaded, current['definition'])
        self.assertEqual(attempts[-1], ('bootstrap', 'original'))
        self.assertEqual(recovery_path.exists(), failure == 'recovery')
        if failure in ('readiness', 'recovery'):
            self.assertIn(('bootout', 'candidate'), attempts)

    def test_public_dry_run_does_not_compile_checkout_imports(self):
        source = Path(launchd.__file__).resolve().parents[1]
        for directory in ('aee', 'scripts', 'config'):
            shutil.copytree(source / directory, self.root / directory,
                            ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        wrapper = self.root / 'scripts' / 'install-aee-gateway.sh'
        result = subprocess.run([str(wrapper), '--dry-run', '--profile', 'os-native'],
                                env={'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': str(self.root)},
                                capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 2, result.stderr.decode())
        self.assertEqual(list(self.root.rglob('*.pyc')), [])

    def test_interpreter_tamper_is_rejected_before_running_it(self):
        release = self.root / 'release'
        python = release / '.venv/bin/python'
        python.parent.mkdir(parents=True)
        (python.parent.parent / 'pyvenv.cfg').write_text('fixture venv\n')
        python.write_text('prior interpreter')
        target = {'release': str(release), 'python': str(python), 'source_sha': 'a' * 40,
                  'interpreter': launchd.interpreter_identity(python)}
        python.write_text('replacement interpreter')
        with patch.object(launchd, 'command', side_effect=[
                subprocess.CompletedProcess([], 0, target['source_sha']),
                subprocess.CompletedProcess([], 0, '')]) as invoke:
            with self.assertRaisesRegex(ValueError, 'interpreter differs'):
                launchd.valid_generation(target)
            self.assertTrue(all(call.args[0] == '/usr/bin/git' for call in invoke.call_args_list))
