import hashlib
import json
import os
from dataclasses import replace
from pathlib import Path
import subprocess
import tempfile
from threading import Event, RLock, Thread
import unittest

from aee.mcp_runtime.cancel_intent import CancelIntentGate, ProcessIdentity, Scope, WorkerSnapshot


class CancelIntentTests(unittest.TestCase):
    def setUp(self):
        self.now = 10
        self.lock = RLock()
        self.generation = object()
        self.observer = object()
        self.flag = Event()
        self.scope = Scope("operator-fixture", "nonce", "task-digest", "/scratch/l06", (4, 20))
        self.guard = ProcessIdentity("boot-fixture", 123, 456, 1000)
        self.worker = WorkerSnapshot("job-a", self.generation, "running", self.guard, self.flag)
        self.gate = self.new_gate(enabled=True)

    def new_gate(self, *, enabled=False):
        return CancelIntentGate(self.lock, lambda _: self.worker, enabled=enabled,
                                clock=lambda: self.now)

    def arm(self):
        self.handle = self.gate.register(self.scope, self.observer, 20)
        self.assertIsNotNone(self.handle)
        self.assertTrue(self.gate.bind(self.handle, self.scope, "job-a", self.generation))

    def decide(self, **overrides):
        arguments = dict(handle=self.handle, observer_session=self.observer,
                         job_id="job-a", nonce=self.scope.nonce, guard=self.guard)
        return self.gate.decide(**(arguments | overrides))

    def test_default_closed(self):
        self.assertIsNone(self.new_gate().register(self.scope, self.observer, 20))
        for scope in (replace(self.scope, agent="codex"), replace(self.scope, mode="read_only")):
            self.assertIsNone(self.gate.register(scope, self.observer, 20))
        for ttl in (0, -1, 181, float("inf"), float("nan")):
            self.assertIsNone(self.gate.register(self.scope, self.observer, ttl))

    def test_binding_requires_exact_scope_and_one_job(self):
        self.handle = self.gate.register(self.scope, self.observer, 20)
        self.assertIsNone(self.gate.register(self.scope, self.observer, 20))
        self.assertFalse(self.decide())
        for changed in (
            replace(self.scope, principal="other"),
            replace(self.scope, nonce="other"),
            replace(self.scope, task_sha256="other"),
            replace(self.scope, cwd="/other"),
            replace(self.scope, directory_identity=(4, 21)),
        ):
            self.assertFalse(self.gate.bind(self.handle, changed, "job-a", self.generation))
        self.assertTrue(self.gate.bind(self.handle, self.scope, "job-a", self.generation))
        self.assertFalse(self.gate.bind(self.handle, self.scope, "job-b", self.generation))

    def test_valid_event_and_replay(self):
        self.arm()
        self.assertTrue(self.decide())
        self.assertTrue(self.flag.is_set())
        self.flag.clear()
        self.assertFalse(self.decide())
        self.assertFalse(self.flag.is_set())
        self.assertIsNone(self.gate.register(self.scope, self.observer, 20))

    def test_wrong_event_or_worker_leaves_flag_clear(self):
        self.arm()
        for changed in (
            {"job_id": "job-b"},
            {"nonce": "other"},
            {"observer_session": object()},
            {"handle": object()},
            {"guard": replace(self.guard, start_ticks=457)},
        ):
            self.assertFalse(self.decide(**changed))
        worker = self.worker
        for changed in (None, replace(worker, generation=object()), replace(worker, guard=None),
                        replace(worker, job_id="job-b"), replace(worker, status="queued"),
                        replace(worker, status="completed")):
            self.worker = changed
            self.assertFalse(self.decide())
        self.assertFalse(self.flag.is_set())
        self.worker = worker
        self.assertTrue(self.decide())

    def test_expiration_after_validation_also_refuses(self):
        def snapshot(_):
            self.now = 30
            return self.worker

        self.gate = CancelIntentGate(self.lock, snapshot, enabled=True, clock=lambda: self.now)
        self.arm()
        self.assertFalse(self.decide())
        self.assertFalse(self.flag.is_set())

    def test_expired_intent_cannot_bind_or_decide(self):
        self.arm()
        self.now = 30
        self.assertFalse(self.decide())
        self.assertFalse(self.gate.bind(self.handle, self.scope, "job-a", self.generation))
        self.assertFalse(self.flag.is_set())

    def test_revoke_requires_owner_and_prevents_decision(self):
        self.arm()
        self.assertFalse(self.gate.revoke(self.handle, "other"))
        self.assertTrue(self.gate.revoke(self.handle, self.scope.principal))
        self.assertFalse(self.decide())
        self.assertFalse(self.flag.is_set())

    def test_disconnect_or_restart_invalidates_intent(self):
        self.arm()
        self.gate.disconnect(object())
        self.gate.disconnect(self.observer)
        self.assertFalse(self.decide())
        self.arm()
        self.gate = self.new_gate(enabled=True)
        self.assertFalse(self.decide())
        self.assertFalse(self.flag.is_set())

    def test_existing_manual_cancel_prevents_second_request(self):
        self.arm()
        with self.lock:
            self.flag.set()
        self.assertFalse(self.decide())

    def test_terminal_transition_wins_under_same_lock(self):
        self.arm()
        attempted = Event()
        result = []

        def decide():
            attempted.set()
            result.append(self.decide())

        with self.lock:
            contender = Thread(target=decide)
            contender.start()
            self.assertTrue(attempted.wait(5))
            self.worker = replace(self.worker, status="completed")
        contender.join(5)
        self.assertFalse(contender.is_alive())
        self.assertEqual(result, [False])
        self.assertFalse(self.flag.is_set())

    def test_two_concurrent_decisions_set_flag_once(self):
        self.arm()
        result = []
        contenders = [Thread(target=lambda: result.append(self.decide())) for _ in range(2)]
        for contender in contenders:
            contender.start()
        for contender in contenders:
            contender.join(5)
            self.assertFalse(contender.is_alive())
        self.assertCountEqual(result, [True, False])
        self.assertTrue(self.flag.is_set())

    def test_fixture_reaps_test_pid_and_preserves_ready_and_spool(self):
        output = os.environ.get("L06_OFFLINE_FIXTURE_DIR")
        if output:
            root = Path(output)
            root.mkdir(mode=0o700)
        else:
            temporary = tempfile.TemporaryDirectory()
            self.addCleanup(temporary.cleanup)
            root = Path(temporary.name)
        spool = root / "spool"
        spool.mkdir()
        pid_file = root / "test.pid"
        ready = root / "ready.json"
        with subprocess.Popen(["/usr/bin/sleep", "30"], start_new_session=True) as child:
            try:
                stat_tail = Path(f"/proc/{child.pid}/stat").read_text().rsplit(") ", 1)[1].split()
                self.guard = ProcessIdentity(
                    Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                    child.pid, int(stat_tail[19]), os.getuid(),
                )
                self.worker = replace(self.worker, guard=self.guard)
                pid_file.write_text(f"{child.pid}\n")
                ready.write_text(json.dumps({"fixture": True, "pid": child.pid}) + "\n")
                self.arm()
                self.assertTrue(self.decide())
                self.assertTrue(self.flag.is_set())
                child.terminate()
                exit_code = child.wait(timeout=5)
                self.assertNotEqual(exit_code, 0)
                (spool / "stdout").write_bytes(b"fixture cancel flag observed\n")
                (spool / "stderr").write_bytes(b"")
                pid_file.unlink()
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)
        self.assertFalse(pid_file.exists())
        self.assertTrue(ready.is_file())
        self.assertTrue((spool / "stdout").is_file())
        self.assertTrue((spool / "stderr").is_file())
        preserved = [ready, spool / "stdout", spool / "stderr"]
        (root / "cleanup.json").write_text(json.dumps({
            "fixture_only": True,
            "wait_confirmed": child.returncode is not None,
            "test_pid_file_removed": not pid_file.exists(),
            "preserved_sha256": {
                str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in preserved
            },
        }, indent=2) + "\n")
