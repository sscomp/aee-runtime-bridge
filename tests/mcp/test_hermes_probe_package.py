"""Package provenance and disposable-profile tests with a deterministic CLI."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from aee.mcp_runtime.hermes_probe import pinned_package
from aee.mcp_runtime import job_adapters
from aee.mcp_runtime.job_adapters import _hermes_probe, resolve_adapter, verify_autonomous_capabilities
from aee.mcp_runtime.process import Limits
from aee.mcp_runtime.store import JobError


class HermesProbePackage(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.package = self.root / 'Hermes package'
        (self.package / 'bin').mkdir(parents=True)
        # The small driver is a deterministic stand-in for the provisioned
        # interpreter. The real interpreter still runs the fixture process.
        interpreter = self.package / 'bin/python'
        interpreter.write_text(f'#!/bin/sh\nexec "{sys._base_executable}" "$@"\n')
        interpreter.chmod(0o700)
        (self.package / 'pyvenv.cfg').write_text('include-system-site-packages = false\n')
        self.entry = self.package / 'bin/hermes'
        self.entry.write_text(textwrap.dedent("""
            import os, pathlib, sys, time
            home = pathlib.Path.home()
            assert home == pathlib.Path.cwd() == pathlib.Path(os.environ['HERMES_HOME'])
            assert not os.environ.get('SYNTHETIC_PROFILE_SECRET')
            assert not list(home.iterdir())
            if sys.argv[1:] == ['chat', '--help']:
                print('--yolo --toolsets --query-file {-} --format {stream-json}')
            elif sys.argv[1:] == ['--version']:
                print('hermes v0.0.0-fixture')
            elif sys.argv[1:] == ['--sleep-fixture']:
                time.sleep(10)
            else:
                sys.exit(7)
            """))
        self.manifest = self.root / 'package.json'
        self.provision()
        self.addCleanup(self.env.stop)

    def provision(self):
        self.manifest.write_text(json.dumps({
            'schema': 1, 'root': str(self.package), 'python': 'bin/python', 'entrypoint': 'bin/hermes',
            'files': {p.relative_to(self.package).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                      for p in self.package.rglob('*') if p.is_file()}}))
        self.env = patch.dict(os.environ, {
            'AEE_HERMES_PROBE_MANIFEST': str(self.manifest),
            'AEE_HERMES_PROBE_MANIFEST_SHA256': hashlib.sha256(self.manifest.read_bytes()).hexdigest(),
            'SYNTHETIC_PROFILE_SECRET': 'not-for-probe',
        })
        self.env.start()

    def test_native_flags_and_parallel_profiles(self):
        _, selected = resolve_adapter('hermes')
        self.assertEqual(selected, str(self.entry))
        self.assertIsNone(verify_autonomous_capabilities('hermes', selected))
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: _hermes_probe([selected, '--version'], Limits(timeout=5)), range(4)))
        self.assertTrue(all(r.returncode == 0 and r.stdout == b'hermes v0.0.0-fixture\n' for r in results))

    def test_tamper_is_rejected_before_execution(self):
        self.entry.write_text('raise RuntimeError("must never execute")')
        with self.assertRaisesRegex(JobError, 'closure missing or invalid'):
            resolve_adapter('hermes')

    def test_writable_nonsticky_ancestor_is_not_trusted(self):
        self.root.chmod(0o770)
        try:
            with self.assertRaisesRegex(JobError, 'closure missing or invalid'):
                resolve_adapter('hermes')
        finally:
            self.root.chmod(0o700)

    def test_path_replacement_during_hash_does_not_pass(self):
        original = hashlib.file_digest
        replacement = self.root / 'replacement'
        replacement.write_bytes(self.entry.read_bytes())

        def replace_entry(handle, algorithm):
            digest = original(handle, algorithm)
            if handle.name == tested_fd[0]:
                os.replace(replacement, self.entry)
            return digest

        real_open = os.open
        tested_fd = [None]

        def observe_open(path, *args, **kwargs):
            fd = real_open(path, *args, **kwargs)
            if path == 'hermes' and kwargs.get('dir_fd') is not None:
                tested_fd[0] = fd
            return fd

        with patch('aee.mcp_runtime.hermes_probe.os.open', side_effect=observe_open), \
                patch('aee.mcp_runtime.hermes_probe.hashlib.file_digest', side_effect=replace_entry):
            with self.assertRaisesRegex(JobError, 'closure missing or invalid'):
                resolve_adapter('hermes')

    def test_manifest_changes_and_symlink_replacements_stay_rejected(self):
        interpreter = self.package / 'bin/python'
        original = interpreter.read_bytes()
        interpreter.write_bytes(b'X' + original[1:])
        with self.assertRaisesRegex(JobError, 'closure missing or invalid'):
            pinned_package()
        interpreter.write_bytes(original)
        external = self.root / 'identical'
        external.write_bytes(self.entry.read_bytes())
        self.entry.unlink()
        self.entry.symlink_to(external)
        with self.assertRaisesRegex(JobError, 'closure missing or invalid'):
            pinned_package()
        self.entry.unlink()
        self.entry.write_bytes(external.read_bytes())
        self.manifest.write_bytes(self.manifest.read_bytes() + b' ')
        with self.assertRaisesRegex(JobError, 'closure missing or invalid'):
            pinned_package()

    def test_probe_rejects_unsupported_reaping_before_running_oneshot_checks(self):
        with patch('aee.mcp_runtime.job_adapters.supports_descendant_reaping', return_value=False), \
                patch('aee.mcp_runtime.job_adapters._hermes_help', return_value='--yolo --toolsets') as help_probe:
            with self.assertRaisesRegex(JobError, 'requires Linux descendant cleanup'):
                verify_autonomous_capabilities('hermes', str(self.entry))
        help_probe.assert_called_once_with([str(self.entry)], 'chat')

    def test_missing_and_ambiguous_paths_fail_closed(self):
        with patch.dict(os.environ, {'AEE_HERMES_PROBE_MANIFEST': str(self.root / 'missing')}):
            with self.assertRaisesRegex(JobError, 'closure missing or invalid'):
                pinned_package()
        with patch.dict(os.environ, {'A3_ADAPTER_HERMES_BIN': shutil.which('true')}):
            with self.assertRaisesRegex(JobError, 'differs from the pinned entrypoint'):
                resolve_adapter('hermes')

    def test_valid_manifest_cannot_attest_to_a_different_executable(self):
        other = self.root / 'other-hermes'
        other.write_bytes(self.entry.read_bytes())
        with patch.object(job_adapters, 'run_bounded') as spawn:
            with self.assertRaisesRegex(JobError, 'differs from the pinned entrypoint'):
                _hermes_probe([str(other), '--version'], Limits(timeout=3))
            spawn.assert_not_called()

    def test_pinned_wrapper_probe_refuses_a_removed_manifest(self):
        for name in ('AEE_HERMES_PROBE_MANIFEST', 'AEE_HERMES_PROBE_MANIFEST_SHA256'):
            os.environ.pop(name)
        prefix = [sys._base_executable, '-I', '-B', str(job_adapters._HERMES_WRAPPER)]
        with patch.object(job_adapters, 'run_bounded') as spawn:
            with self.assertRaisesRegex(JobError, 'differs from the pinned interpreter'):
                _hermes_probe([*prefix, '--help'], Limits(timeout=3), selected=str(self.entry))
            spawn.assert_not_called()

    def test_worker_rejects_manifest_change_during_capability_check(self):
        spec, executable = resolve_adapter('hermes')
        execution = {'adapter': job_adapters.adapter_identity('hermes'),
                     'authorization': {'working_directory': str(self.root)}}

        def change_manifest(*args):
            self.manifest.write_bytes(self.manifest.read_bytes() + b'\n')
            os.environ['AEE_HERMES_PROBE_MANIFEST_SHA256'] = hashlib.sha256(self.manifest.read_bytes()).hexdigest()

        with patch.object(job_adapters, 'verify_autonomous_capabilities', side_effect=change_manifest), \
                patch('aee.mcp_runtime.trusted_dispatch.check_execution'), \
                patch.object(job_adapters, 'run_bounded') as spawn:
            with self.assertRaisesRegex(JobError, 'provenance changed'):
                job_adapters._execute_adapter_job(
                    spec, executable, execution, 'fixture', str(self.root),
                    limits=Limits(timeout=3), mode='autonomous')
            spawn.assert_not_called()

    @unittest.skipUnless(sys.platform == 'darwin', 'native Darwin probe sandbox')
    def test_probe_reads_only_approved_files_and_cannot_write_or_connect(self):
        self.env.stop()
        live = self.root / 'synthetic-live-home'
        live.mkdir()
        canary = live / 'profile'
        canary.write_text('fixture-profile-content')
        self.entry.write_text(textwrap.dedent(f"""
            import pathlib, socket
            canary = pathlib.Path({str(canary)!r})
            for operation in (canary.read_text, lambda: canary.write_text('tampered'),
                              lambda: pathlib.Path.home().joinpath('probe').touch()):
                try:
                    operation()
                except PermissionError:
                    pass
                else:
                    raise AssertionError('probe escaped its file policy')
            with socket.socket() as client:
                try:
                    client.connect(('127.0.0.1', 9))
                except PermissionError:
                    pass
                else:
                    raise AssertionError('probe escaped its network policy')
            print('probe-isolated')
            """))
        self.provision()
        self.addCleanup(self.env.stop)
        result = _hermes_probe([str(self.entry), '--version'], Limits(timeout=5))
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(result.stdout, b'probe-isolated\n')
        self.assertEqual(canary.read_text(), 'fixture-profile-content')

    def test_nonzero_and_timeout_are_distinguishable(self):
        self.assertEqual(_hermes_probe([str(self.entry), '--unexpected'], Limits(timeout=3)).returncode, 7)
        with self.assertRaises(JobError) as caught:
            _hermes_probe([str(self.entry), '--sleep-fixture'], Limits(timeout=.15))
        self.assertEqual(caught.exception.code, 'EXECUTION_TIMEOUT')

    def test_unexpected_help_does_not_qualify(self):
        self.env.stop()
        self.entry.write_text('print("unexpected help")\n')
        self.provision()
        self.addCleanup(self.env.stop)
        with self.assertRaises(JobError) as caught:
            verify_autonomous_capabilities('hermes', str(self.entry))
        self.assertEqual(caught.exception.code, 'ADAPTER_UNSUPPORTED')
