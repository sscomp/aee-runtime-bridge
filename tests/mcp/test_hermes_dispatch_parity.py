"""Hermes launch detection and local dispatch contract using synthetic fixtures."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from aee.mcp_runtime.authorization import digest
from aee.mcp_runtime.budget import ExecutionBudget
from aee.mcp_runtime import job_adapters, process
from aee.mcp_runtime.store import JobError
from aee.mcp_runtime.trusted_dispatch import PROOF, VerifiedSecureMCP, secure_mcp_transport

ROOT = Path(__file__).resolve().parents[2]

CLI = '''
import json, os, subprocess, sys
if '--help' in sys.argv:
    print('--query-file --format {stream-json,text} --yolo --toolsets')
elif '--version' in sys.argv:
    print('Hermes fixture')
else:
    task = sys.stdin.read().split('Dispatched task:\\n', 1)[1]
    assert task not in sys.argv
    assert not any(k.startswith(('AEE_', 'A3_', 'MCP_BRIDGE_')) for k in os.environ)
    from pathlib import Path
    if task == 'sleep':
        # Native terminal tools use their own start_new_session.
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(90)'],
                                 start_new_session=True)
        ready = Path('pids.tmp')
        ready.write_text(f'{os.getpid()} {child.pid}')
        ready.rename('pids')
        child.wait()
    if task == 'oversize':
        print('x' * 8192)
    if task == 'process-failed':
        sys.exit(19)
    print(json.dumps({'type': 'tool_use', 'tool_id': 'local'}))
    print(json.dumps({'type': 'tool_result', 'tool_id': 'local',
                      'is_error': task == 'tool-failed'}))
    answer = 'x' * 100 if task == 'large-final' else os.getcwd()
    print(json.dumps({'type': 'result', 'text': answer,
                      'exit_code': int(task == 'provider-failed')}))
    print('provider diagnostic ' + 'sk-' + 'synthetic-canary-token', file=sys.stderr)
'''

FAILING_GUARD = '''
import json, signal, sys, time
from pathlib import Path

signal.signal(signal.SIGTERM, lambda *_: sys.exit(125))
task = sys.stdin.read().split('Dispatched task:\\n', 1)[1]
if task == 'guard-exits':
    print(json.dumps({'type': 'result', 'text': 'would-be success', 'exit_code': 0}))
    sys.exit(125)
Path('guard-ready').touch()
if task == 'oversize':
    print('x' * 8192, flush=True)
time.sleep(90)
'''


class HermesDispatchParity(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.cwd = self.root / 'work'
        self.cwd.mkdir()
        self.cli = self.root / 'hermes'
        self.cli.write_text(f'#!{sys._base_executable}\n' + CLI)
        self.cli.chmod(0o700)
        self.policy = self.root / 'policy.json'
        self.principal = digest('fixture-bridge')
        self.config = {'schema': "aee-secure-mcp-trusted-dispatch-v1",
                       'policy': 'secure_mcp_trusted_dispatch', 'transport': 'secure_mcp',
                       'enabled': True, 'principals': {self.principal: 'fixture'}, 'agents': ['hermes']}
        self.save_policy()
        env = patch.dict(os.environ, {
            'AEE_TRUSTED_DISPATCH_POLICY': str(self.policy),
            'A3_ADAPTER_HERMES_BIN': str(self.cli),
            'A3_JOB_STORE_DIR': str(self.root / 'jobs'),
            'AEE_MCP_PORT': '8791', 'AEE_MCP_HOST': '127.0.0.1', 'AEE_MCP_REQUIRE_AUTH': 'true',
            'MCP_BRIDGE_API_KEY': 'fixture-bridge',
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)
        spec = importlib.util.spec_from_file_location('hermes_parity_gateway', ROOT / 'mcp_gateway.py')
        self.gateway = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.gateway)
        self.addCleanup(self.gateway.JOB_STORE.close)
        self.gateway.AEE_TERMINAL_NOTIFY_ENABLED = False
        token = secure_mcp_transport.set(VerifiedSecureMCP(self.principal))
        self.addCleanup(secure_mcp_transport.reset, token)

    def save_policy(self):
        self.policy.write_text(json.dumps(self.config))
        self.policy.chmod(0o600)

    def dispatch(self, task, mode='autonomous', **kwargs):
        return json.loads(asyncio.run(self.gateway.aee_dispatch(
            agent='hermes', task=task, mode=mode, working_directory=str(self.cwd), **kwargs)))

    def read(self, job_id, *, timeout=7):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = json.loads(asyncio.run(self.gateway.aee_job_status(job_id)))
            if status['status'] in {'completed', 'failed', 'cancelled', 'timed_out'}:
                # The shared worker publishes terminal state before releasing its lease.
                while job_id in self.gateway._dispatch_pool and time.monotonic() < deadline:
                    time.sleep(.02)
                return json.loads(asyncio.run(self.gateway.aee_job_result(job_id)))
            time.sleep(.02)
        self.fail('Hermes fixture did not reach a terminal state')

    def wait_ready(self, marker, *, timeout):
        deadline = time.monotonic() + timeout
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(marker.exists(), f'Child did not publish {marker.name}')

    def test_modes_policy_and_cwd_refuse_before_start(self):
        for mode in ('read_only', 'write'):
            self.assertEqual(self.dispatch('sleep', mode)['error_code'], 'ADAPTER_UNSUPPORTED')
        self.assertEqual(self.dispatch('ok', model='unsupported')['error_code'], 'INVALID_PROFILE')
        token = secure_mcp_transport.set(None)
        try:
            result = self.dispatch('sleep', metadata={'principal': 'fixture'})
            self.assertEqual(result['error_code'], 'TRUSTED_DISPATCH_CALLER_UNVERIFIED')
        finally:
            secure_mcp_transport.reset(token)
        self.config['agents'] = ['codex']
        self.save_policy()
        self.assertEqual(self.dispatch('sleep')['error_code'], 'TRUSTED_DISPATCH_AGENT_UNAPPROVED')
        self.assertEqual(self.gateway.JOB_STORE.list_ids(), [])
        self.assertEqual(list(self.cwd.iterdir()), [])

    def test_public_lifecycle_result_redaction_and_reopened_store(self):
        entry = self.gateway.discover_agent('hermes')
        self.assertEqual(entry['executable'], str(self.cli))
        admitted = self.dispatch('ok')
        self.assertTrue(admitted['ok'], admitted)
        result = self.read(admitted['job_id'])
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['summary'], str(self.cwd))
        self.assertNotIn('synthetic-canary-token', json.dumps(result))
        self.assertIn('[REDACTED]', result['log_excerpt'])
        execution = result['execution']
        self.assertEqual(execution['authorization']['schema'], PROOF)
        self.assertEqual(execution['authorization']['os_identity']['uid'], os.getuid())
        self.assertNotIn('grant_id', execution['authorization'])
        self.assertEqual(execution['tool_event_record']['tools_completed'], 1)
        with_spool = execution['streaming']
        manifests = list((self.root / 'jobs/spool').glob('*/manifest.json'))
        self.assertEqual(len(manifests), 1)
        manifest = json.loads(manifests[0].read_text())
        self.assertEqual(manifest['streams']['stdout']['sha256'], with_spool['streams']['stdout']['sha256'])
        self.assertEqual(manifests[0].stat().st_mode & 0o777, 0o600)
        reopened = self.gateway.JobStore(self.root / 'jobs')
        try:
            self.assertEqual(reopened.get(admitted['job_id'])['status'], 'completed')
        finally:
            reopened.close()

    def test_failure_mapping_and_output_cap(self):
        for task, code in [('process-failed', 'EXECUTION_FAILED'),
                           ('provider-failed', 'EXECUTION_FAILED'),
                           ('tool-failed', 'REQUIRED_TOOL_FAILED')]:
            result = self.read(self.dispatch(task)['job_id'])
            self.assertEqual((result['status'], result['error_code']), ('failed', code))
            if task == 'process-failed':
                self.assertEqual(result['exit_code'], 19)
        with patch.object(self.gateway.EXECUTION_POLICY, 'for_agent',
                          return_value=ExecutionBudget(spool_max_bytes_per_stream=1024)):
            result = self.read(self.dispatch('oversize')['job_id'])
        self.assertEqual((result['status'], result['error_code']), ('failed', 'SPOOL_QUOTA_EXCEEDED'))
        with patch.object(self.gateway.EXECUTION_POLICY, 'for_agent',
                          return_value=ExecutionBudget(result_inline_bytes=64)):
            result = self.read(self.dispatch('large-final')['job_id'])
        self.assertEqual((result['status'], result['error_code']), ('failed', 'OUTPUT_LIMIT_EXCEEDED'))

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux descendant reaper')
    def test_cancel_and_timeout_kill_separate_tool_session(self):
        for cancel in (True, False):
            pids = self.cwd / 'pids'
            with patch.object(self.gateway.EXECUTION_POLICY, 'for_agent',
                              return_value=ExecutionBudget(wall_timeout_seconds=15 if cancel else 6)):
                job_id = self.dispatch('sleep')['job_id']
            self.wait_ready(pids, timeout=8 if cancel else 3)
            worker, tool = [int(pid) for pid in pids.read_text().split()]
            self.assertNotEqual(os.getpgid(worker), os.getpgid(tool))
            if cancel:
                pending = json.loads(asyncio.run(self.gateway.aee_job_result(job_id)))
                self.assertEqual(pending['error_code'], 'JOB_NOT_COMPLETE')
                self.assertTrue(json.loads(asyncio.run(self.gateway.aee_job_cancel(job_id)))['ok'])
            result = self.read(job_id, timeout=10)
            self.assertEqual(result['status'], 'cancelled' if cancel else 'timed_out')
            self.assertEqual(result['error_code'], 'EXECUTION_CANCELLED' if cancel else 'EXECUTION_TIMEOUT')
            for pid in (worker, tool):
                self.assertFalse(Path(f'/proc/{pid}').exists())
            pids.unlink()

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux descendant reaper')
    def test_guard_failure_preserves_terminal_reason_and_records_cleanup(self):
        (self.root / 'process_guard.py').write_text(FAILING_GUARD)
        ready = self.cwd / 'guard-ready'
        cases = [('guard-exits', 'failed', 'EXECUTION_FAILED'),
                 ('oversize', 'failed', 'SPOOL_QUOTA_EXCEEDED'),
                 ('cancel', 'cancelled', 'EXECUTION_CANCELLED'),
                 ('timeout', 'timed_out', 'EXECUTION_TIMEOUT')]
        with patch.object(process, '__file__', str(self.root / 'process.py')):
            for task, status, code in cases:
                with self.subTest(task=task):
                    budget = ExecutionBudget(wall_timeout_seconds=5 if task == 'timeout' else 15,
                                             spool_max_bytes_per_stream=1024)
                    with patch.object(self.gateway.EXECUTION_POLICY, 'for_agent', return_value=budget):
                        job_id = self.dispatch(task)['job_id']
                    if task == 'cancel':
                        self.wait_ready(ready, timeout=5)
                        self.assertTrue(json.loads(asyncio.run(self.gateway.aee_job_cancel(job_id)))['ok'])
                    result = self.read(job_id, timeout=10)
                    self.assertFalse(result['ok'])
                    self.assertEqual((result['status'], result['error_code'], result['exit_code']),
                                     (status, code, 125))
                    diagnostic = 'Hermes process guard could not verify cleanup'
                    if task == 'guard-exits':
                        self.assertEqual(result['error'], diagnostic)
                    else:
                        self.assertTrue(result['error'].startswith(diagnostic + '. '))
                    self.assertEqual(result['execution']['streaming']['failure_stage'], code)
                    self.assertEqual(self.gateway.JOB_STORE.get(job_id)['error'], result['error'])
                    ready.unlink(missing_ok=True)

    def test_mise_target_is_selected_outside_job_and_pinned(self):
        mise = self.root / 'mise'
        alternate = self.cwd / 'other-hermes'
        alternate.write_text('#!/bin/sh\nexit 31\n')
        alternate.chmod(0o700)
        (self.cwd / 'mise.toml').write_text('[tools]\nhermes = "other"\n')
        mise.write_text(f'''#!/bin/sh
if [ "$1" = which ]; then
    if [ -f mise.toml ]; then printf '%s\\n' '{alternate}'
    else printf '%s\\n' '{self.cli}'; fi
else
    exec '{alternate}' "$@"
fi
''')
        mise.chmod(0o700)
        path = f'{self.root}:/usr/bin:/bin'
        with patch.dict(job_adapters._VERSION_ENV, {'PATH': path}):
            for directory, hard_link in [('shims', False), ('custom-bin', False), ('hard-links', True)]:
                with self.subTest(directory=directory):
                    shim = self.root / directory / 'hermes'
                    shim.parent.mkdir()
                    (shim.hardlink_to if hard_link else shim.symlink_to)(mise)
                    os.environ['A3_ADAPTER_HERMES_BIN'] = str(shim)
                    if sys.platform == 'darwin':
                        with patch.object(job_adapters, 'run_bounded') as probe:
                            self.assertEqual(self.gateway.discover_agent('hermes')['error_code'],
                                             'ADAPTER_NOT_INSTALLED')
                            probe.assert_not_called()
                        continue
                    self.assertEqual(self.gateway.discover_agent('hermes')['executable'], str(self.cli))
                    result = self.read(self.dispatch('ok')['job_id'])
                    self.assertTrue(result['ok'], result)
                    self.assertEqual(result['summary'], str(self.cwd))

    def test_mise_ambiguous_and_recursive_targets_are_refused(self):
        mise = self.root / 'mise'
        shim = self.root / 'hermes-aee'
        mise.write_text(f'#!/bin/sh\nprintf "%s\\n" "{shim}"\n')
        mise.chmod(0o700)
        shim.symlink_to(mise)
        os.environ['A3_ADAPTER_HERMES_BIN'] = str(shim)
        for path in (str(self.cwd), str(self.root)):
            with self.subTest(path=path), patch.dict(job_adapters._VERSION_ENV, {'PATH': path}):
                with self.assertRaises(JobError) as refused:
                    job_adapters.resolve_adapter('hermes')
                self.assertEqual(refused.exception.code, 'ADAPTER_NOT_INSTALLED')

    def test_oneshot_platform_gate_preserves_legacy_launch_contracts(self):
        for platform in ('linux', 'darwin', 'win32'):
            with self.subTest(platform=platform), patch.object(process, 'sys', SimpleNamespace(platform=platform)):
                launch = {'prefix': ['fixture-python', '-I', 'fixture-wrapper']}
                with patch.object(job_adapters, '_hermes_launch', return_value=launch):
                    capability = job_adapters.autonomous_capability('hermes')
                    self.assertEqual(capability['autonomous_supported'], platform == 'linux')
                    if platform == 'linux':
                        metadata = job_adapters.adapter_execution_metadata('hermes', 'autonomous')
                        self.assertEqual(metadata['adapter']['hermes_launch'], launch)
                    else:
                        self.assertEqual(capability['reason'], 'ADAPTER_UNSUPPORTED')
                        self.assertEqual(self.dispatch('ok')['error_code'], 'ADAPTER_UNSUPPORTED')
                        self.assertEqual(self.gateway.JOB_STORE.list_ids(), [])
                        with self.assertRaisesRegex(JobError, 'Descendant cleanup requires Linux'):
                            process.run_streamed([], env={}, stdin=b'', budget=None, spool=None,
                                                 parser=None, reap_descendants=True)
                if platform == 'win32':
                    continue
                explicit = self.root / 'hermes-aee'
                if not explicit.exists():
                    explicit.symlink_to(self.cli)
                for cli in (self.cli, explicit):
                    os.environ['A3_ADAPTER_HERMES_BIN'] = str(cli)
                    spec, executable = job_adapters.resolve_adapter('hermes')
                    self.assertEqual(executable, str(cli))
                    if cli == explicit and platform != 'linux':
                        with self.assertRaisesRegex(JobError, 'requires Linux descendant cleanup'):
                            job_adapters.verify_autonomous_capabilities('hermes', executable)
                        continue
                    self.assertIsNone(job_adapters.verify_autonomous_capabilities('hermes', executable))
                    argv = spec.build_argv(str(self.cwd), executable, 'autonomous')
                    self.assertEqual('--toolsets' in argv, cli == self.cli)

    @unittest.skipUnless(sys.platform == 'darwin', 'native Darwin admission')
    def test_explicit_wrapper_is_refused_by_registry_admission_and_worker(self):
        explicit = self.root / 'hermes-aee'
        explicit.symlink_to(self.cli)
        os.environ['A3_ADAPTER_HERMES_BIN'] = str(explicit)
        entry = next(entry for entry in self.gateway.discover_agents() if entry['agent'] == 'hermes')
        self.assertFalse(entry['autonomous_supported'])
        self.assertNotIn('autonomous', entry['dispatch_modes'])
        self.assertEqual(self.dispatch('fixture')['error_code'], 'ADAPTER_UNSUPPORTED')
        self.assertFalse(self.gateway.JOB_STORE.list_ids())
        spec, executable = job_adapters.resolve_adapter('hermes')
        identity = job_adapters.adapter_identity('hermes')
        with patch.object(job_adapters, 'run_streamed') as worker:
            with self.assertRaisesRegex(JobError, 'requires Linux descendant cleanup'):
                job_adapters._execute_adapter_job(spec, executable, {'adapter': identity}, 'fixture',
                    str(self.cwd), limits=process.Limits(timeout=3), mode='autonomous')
            worker.assert_not_called()

    @patch.object(job_adapters, '_check_hermes_runtime')
    def test_oneshot_uses_packaged_interpreter_and_refuses_false_positives(self, runtime):
        reaping = patch.object(job_adapters, 'supports_descendant_reaping', return_value=True)
        reaping.start()
        self.addCleanup(reaping.stop)
        help_text = ('--query-file {-} --yolo --toolsets --format {text}', '--oneshot')
        launcher = f'#!{sys.executable}\nfrom hermes_cli.main import main\n'
        self.cli.write_text(launcher)
        with patch.object(job_adapters, '_hermes_help',
                          side_effect=[*help_text, '--query-file --yolo --format']):
            metadata = job_adapters.verify_autonomous_capabilities('hermes', str(self.cli))
        self.assertEqual(metadata['prefix'][:2], [sys.executable, '-I'])
        self.assertEqual(Path(metadata['prefix'][2]), ROOT / 'deploy/hermes-aee')
        runtime.assert_called_once_with(metadata['prefix'])
        runtime.side_effect = ValueError('fixture API missing')
        with patch.object(job_adapters, '_hermes_help',
                          side_effect=[*help_text, '--query-file --yolo --format']):
            with self.assertRaisesRegex(JobError, 'lacks verified'):
                job_adapters.verify_autonomous_capabilities('hermes', str(self.cli))
        for top, final in [('--oneshot-extra', '--query-file --yolo --format'),
                           ('--oneshot', '--query-file --yolo --format-other')]:
            with self.subTest(top=top, final=final):
                with patch.object(job_adapters, '_hermes_help', side_effect=[help_text[0], top, final]):
                    with self.assertRaisesRegex(JobError, 'lacks verified'):
                        job_adapters.verify_autonomous_capabilities('hermes', str(self.cli))
        self.cli.write_text('#!/bin/sh\n')
        with patch.object(job_adapters, '_hermes_help', side_effect=help_text):
            with self.assertRaisesRegex(JobError, 'lacks verified'):
                job_adapters.verify_autonomous_capabilities('hermes', str(self.cli))
