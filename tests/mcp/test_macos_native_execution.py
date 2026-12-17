"""Exercise native ownership and guardian behavior on macOS."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from aee.mcp_runtime.store import owner_identity

GUARD = Path(__file__).resolve().parents[2] / 'aee/mcp_runtime/process_guard.py'


@unittest.skipUnless(sys.platform == 'darwin', 'macOS native runtime')
class MacOSExecution(unittest.TestCase):
    def test_owner_identity_is_stable_and_observed(self):
        identity = owner_identity()
        self.assertEqual(identity, owner_identity())
        self.assertEqual(identity['pid'], os.getpid())
        self.assertTrue(identity['start_ticks'])
        self.assertTrue(identity['boot_id'])

    def test_guard_enters_pinned_directory_after_rename(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / 'original'
            directory.mkdir()
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                directory.rename(Path(tmp) / 'moved')
                directory.mkdir()
                result = subprocess.run([sys.executable, str(GUARD), str(os.getpid()),
                    '--cwd-fd', str(fd), '--', sys.executable, '-c',
                    "from pathlib import Path;Path('proof').write_text('pinned')"],
                    pass_fds=(fd,), start_new_session=True, capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr.decode())
                self.assertEqual((Path(tmp) / 'moved/proof').read_text(), 'pinned')
                self.assertFalse((directory / 'proof').exists())
            finally:
                os.close(fd)

    def test_parent_crash_stops_child_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            heartbeat = Path(tmp) / 'heartbeat'
            child = (f"import time;f=open({str(heartbeat)!r},'ab',buffering=0);"
                     "\nwhile True:f.write(b'x');time.sleep(.02)")
            script = ("import os,subprocess,sys,time;"
                      f"p=subprocess.Popen([sys.executable,{str(GUARD)!r},str(os.getpid()),"
                      f"sys.executable,'-c',{child!r}],start_new_session=True);"
                      "print(p.pid,flush=True);time.sleep(60)")
            parent = subprocess.Popen([sys.executable, '-c', script], stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, text=True)
            group = int(parent.stdout.readline())
            try:
                deadline = time.monotonic() + 5
                while not heartbeat.exists() and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertTrue(heartbeat.exists())
                parent.kill()
                parent.wait(timeout=5)
                time.sleep(.2)
                size = heartbeat.stat().st_size
                time.sleep(.2)
                self.assertEqual(heartbeat.stat().st_size, size)
            finally:
                if parent.poll() is None:
                    parent.kill()
                    parent.wait(timeout=5)
                try:
                    os.killpg(group, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                parent.stdout.close()
                parent.stderr.close()

    def test_guard_refuses_escaped_descendant_guarantee_before_spawn(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / 'child-started'
            result = subprocess.run(
                [sys.executable, str(GUARD), str(os.getpid()), '--reap-descendants',
                 sys.executable, '-c', f'from pathlib import Path; Path({str(marker)!r}).touch()'],
                start_new_session=True, capture_output=True, timeout=3)
            self.assertEqual(result.returncode, 125)
            self.assertFalse(marker.exists())

    def test_process_group_limit_with_a_self_expiring_detached_child(self):
        from aee.mcp_runtime.process import Limits, run_bounded
        from aee.mcp_runtime.store import JobError

        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp)
            parent_marker = scratch / 'group-survived'
            detached_marker = scratch / 'detached-survived'
            child = ("import os, time; from pathlib import Path; "
                     f"os.setsid(); time.sleep(.7); Path({str(detached_marker)!r}).touch()")
            parent = ("import subprocess, sys, time; from pathlib import Path; "
                      f"subprocess.Popen([sys.executable, '-c', {child!r}]); "
                      f"time.sleep(.8); Path({str(parent_marker)!r}).touch()")
            with self.assertRaises(JobError) as caught:
                run_bounded([sys.executable, '-c', parent], env={}, limits=Limits(timeout=.30))
            self.assertEqual(caught.exception.code, 'EXECUTION_TIMEOUT')
            deadline = time.monotonic() + 3
            while not detached_marker.exists() and time.monotonic() < deadline:
                time.sleep(.05)
            self.assertTrue(detached_marker.exists())
            self.assertFalse(parent_marker.exists())


if __name__ == '__main__':
    unittest.main()
