"""LaunchAgent plan safety checks. Native activation is qualified separately."""
from argparse import Namespace
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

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
        lease = self.jobs / '.active.lock'
        lease.touch()
        import fcntl
        with lease.open('rb') as holder, patch.object(launchd, 'launchd') as ipc:
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(ValueError, 'queue is busy'):
                launchd.stop_generation({'env': str(self.env), 'port': 17779}, 'gui/501', 'org.aee.fixture')
        ipc.assert_not_called()
