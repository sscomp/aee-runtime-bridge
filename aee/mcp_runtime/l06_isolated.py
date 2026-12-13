"""Explicitly attached, loopback-only integration for the L06 test fixture."""

import asyncio
import hmac
import json
import re
from pathlib import Path
from time import monotonic, monotonic_ns

from .cancel_intent import CancelIntentGate, ProcessIdentity, Scope, WorkerSnapshot
from .store import JobError, read_job_record
from .trusted_dispatch import PROOF, TrustedDispatch


def live_identity(pid):
    proc = Path('/proc') / str(pid)
    try:
        def stat_tail():
            return (proc / 'stat').read_text().rsplit(') ', 1)[1].split()

        before = stat_tail()
        uid = next(line for line in (proc / 'status').read_text().splitlines()
                   if line.startswith('Uid:')).split()[2]
        boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        after = stat_tail()
        if before[19] == after[19] and after[0] not in {'Z', 'X', 'D'}:
            return ProcessIdentity(boot, pid, int(after[19]), int(uid))
    except (OSError, ValueError, IndexError, StopIteration):
        pass
    return None


class IsolatedL06:
    """One test window. The Observer protocol has no generic RPC verb."""

    def __init__(self, gateway, dispatcher_digest, observer_key, *, clock=monotonic):
        if (gateway.AEE_MCP_HOST != '127.0.0.1' or not gateway.AEE_MCP_REQUIRE_AUTH
                or gateway.AEE_MCP_SURFACE != 'restricted'
                or len(observer_key) < 32):
            raise ValueError('Isolated L06 requires authenticated restricted loopback')
        self.gateway = gateway
        self.lock = gateway._l06_lock
        self.dispatcher_digest = dispatcher_digest
        self.observer_key = observer_key
        self.observer = None
        self.handle = None
        self.nonce = None
        self.guards = {}
        self.connections = {}
        self.gate = CancelIntentGate(self.lock, self.snapshot, enabled=True, clock=clock)

    def snapshot(self, job_id):
        flag = self.gateway._cancel_events.get(job_id)
        guard = self.guards.get(job_id)
        if flag is None or guard is None or live_identity(guard.pid) != guard:
            return None
        try:
            record = read_job_record(self.gateway.JOB_STORE._root, job_id)
            trusted = TrustedDispatch.configured()
            if trusted is None:
                return None
            trusted.check_start(record['execution']['authorization'], record['agent'],
                                record['mode'], record['task'], record['working_directory'])
        except JobError:
            return None
        return WorkerSnapshot(job_id, flag, record['status'], guard, flag)

    def capture_guard(self, job_id, pid):
        with self.lock:
            self.guards[job_id] = live_identity(pid)

    def attach(self):
        if self.gateway._l06 is not None:
            raise RuntimeError('L06 fixture already attached')
        self.gateway._l06 = self
        self.gateway.mcp.tool()(self.l06_register)
        self.gateway.mcp.tool()(self.l06_revoke)

    def dispatcher(self):
        trusted = TrustedDispatch.configured()
        if trusted is None:
            return None
        key, principal = trusted.identity('autonomous', 'hermes')
        return (trusted, principal) if key == self.dispatcher_digest else None

    async def l06_register(self, nonce: str, task: str, working_directory: str,
                           ttl_seconds: float) -> dict:
        """Register an isolated, single-job Hermes cancellation intent."""
        try:
            dispatcher = self.dispatcher()
            if dispatcher is not None and re.fullmatch('[0-9a-f]{32}', nonce):
                trusted, _ = dispatcher
                cwd = self.gateway._validate_working_directory(working_directory, 'autonomous')
                proof = trusted.admit('hermes', 'autonomous', task, cwd)
                with self.lock:
                    handle = self.gate.register(self.scope(proof, nonce), self.observer, ttl_seconds)
                    if handle is not None:
                        self.handle, self.nonce = handle, nonce
                        return {'ok': True}
        except JobError:
            pass
        return {'ok': False}

    async def l06_revoke(self, nonce: str) -> dict:
        """Revoke this isolated intent before it takes effect."""
        try:
            dispatcher = self.dispatcher()
            with self.lock:
                if dispatcher is not None and nonce == self.nonce:
                    return {'ok': self.gate.revoke(self.handle, dispatcher[1])}
        except JobError:
            pass
        return {'ok': False}

    @staticmethod
    def scope(proof, nonce):
        directory = proof['directory_identity']
        return Scope(proof['principal'], nonce, proof['task_sha256'], proof['working_directory'],
                     (directory['device'], directory['inode']), proof['agent'], proof['mode'])

    def bind(self, record, nonce, flag):
        proof = (record.get('execution') or {}).get('authorization') or {}
        if (self.handle is not None and nonce == self.nonce and proof.get('schema') == PROOF
                and proof.get('principal_key_sha256') == self.dispatcher_digest):
            self.gate.bind(self.handle, self.scope(proof, nonce), record['job_id'], flag)

    async def start_observer(self):
        return await asyncio.start_server(self._observe, '127.0.0.1', 0, limit=2048)

    async def _observe(self, reader, writer):
        session = object()
        self.connections[writer] = asyncio.current_task()
        try:
            key = await asyncio.wait_for(reader.readline(), timeout=2)
            if not hmac.compare_digest(key, self.observer_key + b'\n') or self.observer is not None:
                return
            with self.lock:
                self.observer = session
            writer.write(b'{"ok":true}\n')
            await writer.drain()
            while line := await reader.readline():
                received = monotonic_ns()
                ok = self._apply_event(session, line, received, reader.at_eof())
                accepted = monotonic_ns()
                writer.write(json.dumps({'ok': ok, 'received_ns': received,
                                         'decision_ns': accepted}).encode() + b'\n')
                await writer.drain()
        except (OSError, ValueError, asyncio.TimeoutError):
            pass
        finally:
            with self.lock:
                self.gate.disconnect(session)
                if self.observer is session:
                    self.observer = None
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
            finally:
                self.connections.pop(writer, None)

    def _apply_event(self, session, line, received, disconnected):
        try:
            event = json.loads(line)
            if (disconnected or set(event) != {'job_id', 'nonce', 'guard', 'sent_ns'}
                    or not isinstance(event['job_id'], str) or not isinstance(event['nonce'], str)
                    or type(event['sent_ns']) is not int
                    or not 0 <= received - event['sent_ns'] <= 5_000_000_000):
                return False
            guard = ProcessIdentity(**event['guard'])
            if (not isinstance(guard.boot_id, str)
                    or any(type(value) is not int or value < 0
                           for value in (guard.pid, guard.start_ticks, guard.uid))):
                return False
            return self.gate.decide(self.handle, session, event['job_id'], event['nonce'], guard)
        except (ValueError, TypeError):
            return False

    async def close_observer(self):
        connections = tuple(self.connections.items())
        for writer, task in connections:
            writer.close()
            task.cancel()
        await asyncio.gather(*(task for _, task in connections), return_exceptions=True)
