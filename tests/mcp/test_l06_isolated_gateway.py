import asyncio
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import time
import unittest

import httpx

from aee.mcp_runtime.l06_isolated import IsolatedL06
import test_hermes_dispatch_parity as parity


class IsolatedGatewayL06(unittest.TestCase):
    nonce = 'a' * 32

    def setUp(self):
        self.evidence = os.environ.get("L06_GATEWAY_EVIDENCE")
        fixture = parity.HermesDispatchParity()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.fixture = fixture
        stub = fixture.cli.read_text()
        line = "        ready.rename('pids')"
        assert stub.count(line) == 1
        fixture.cli.write_text(stub.replace(line, """        with Path('ready.json').open('x') as marker:
            json.dump({'fixture': True, 'helper_pid': os.getpid(), 'child_pid': child.pid}, marker)
        print(json.dumps({'type': 'tool_use', 'tool_id': 'fixture'}), flush=True)
        ready.rename('pids')"""))
        self.gateway = fixture.gateway
        self.assertIsNone(self.gateway._l06)
        self.assertFalse(any(tool.name.startswith('l06_')
                             for tool in self.gateway.mcp._tool_manager.list_tools()))
        self.now = 100
        self.key_path = fixture.root / 'observer-test.key'
        fd = os.open(self.key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as handle:
            handle.write(secrets.token_hex(32).encode())
        self.key = self.key_path.read_bytes()
        self.l06 = self.new_l06()
        self.l06.attach()

    def new_l06(self):
        return IsolatedL06(self.gateway, self.fixture.principal, self.key, clock=lambda: self.now)

    async def rpc(self, name, arguments, key='fixture-bridge'):
        headers = {'Accept': 'application/json, text/event-stream',
                   'Authorization': 'Bearer ' + key}
        response = await self.client.post('/mcp', headers=headers, json={
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': name, 'arguments': arguments},
        })
        if response.status_code == 401:
            return {'ok': False, 'http_status': 401}
        response.raise_for_status()
        return json.loads(response.json()['result']['content'][0]['text'])

    async def observer(self, key=None):
        reader, writer = await asyncio.open_connection('127.0.0.1', self.port)
        writer.write((key if key is not None else self.key) + b'\n')
        await writer.drain()
        result = await asyncio.wait_for(reader.readline(), 3)
        return reader, writer, bool(result and json.loads(result)['ok'])

    async def prepared_job(self, task='sleep'):
        self.assertTrue((await self.rpc('l06_register', {
            'nonce': self.nonce, 'task': task,
            'working_directory': str(self.fixture.cwd), 'ttl_seconds': 15,
        }))['ok'])
        result = await self.rpc('aee_dispatch', {
            'agent': 'hermes', 'mode': 'autonomous', 'task': task,
            'working_directory': str(self.fixture.cwd), 'metadata': {'l06_nonce': self.nonce},
        })
        self.assertTrue(result['ok'], result)
        self.job = result['job_id']
        self.flag = self.gateway._cancel_events[self.job]
        if task == 'sleep':
            await asyncio.to_thread(self.fixture.wait_ready, self.fixture.cwd / 'pids', timeout=5)
            self.guard = self.l06.guards[self.job]
            self.pids = [self.guard.pid, *map(int, (self.fixture.cwd / 'pids').read_text().split())]
        return self.job

    async def event(self, reader, writer, **overrides):
        sent = time.monotonic_ns()
        payload = {'job_id': self.job, 'nonce': self.nonce, 'guard': asdict(self.guard),
                   'sent_ns': sent} | overrides
        writer.write(json.dumps(payload).encode() + b'\n')
        await writer.drain()
        response = json.loads(await asyncio.wait_for(reader.readline(), 3))
        response['transport_ns'] = response['received_ns'] - sent
        response['gateway_decision_ns'] = response['decision_ns'] - response['received_ns']
        return response

    async def exercise(self, scenario):
        self.server = await self.l06.start_observer()
        self.port = self.server.sockets[0].getsockname()[1]
        app = self.gateway._build_auth_middleware(self.gateway.mcp.streamable_http_app())
        try:
            async with self.gateway.mcp.session_manager.run():
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                             base_url='http://127.0.0.1:8791') as client:
                    self.client = client
                    try:
                        await scenario()
                    finally:
                        if getattr(self, 'job', None) in self.gateway._dispatch_pool:
                            await self.rpc('aee_job_cancel', {'job_id': self.job})
                            await asyncio.to_thread(self.fixture.read, self.job)
        finally:
            self.server.close()
            await self.server.wait_closed()
            await asyncio.wait_for(self.l06.close_observer(), 3)
            self.assertEqual(self.server.sockets, ())
            self.assertFalse(self.l06.connections)
            self.assertIsNone(self.l06.observer)
            endpoint = await asyncio.gather(asyncio.open_connection('127.0.0.1', self.port),
                                            return_exceptions=True)
            self.assertIsInstance(endpoint[0], ConnectionRefusedError)
            self.key_path.unlink()
            self.assertFalse(self.key_path.exists())

    def test_valid_event_cleanup_and_replay(self):
        async def scenario():
            reader, writer, ok = await self.observer()
            self.assertTrue(ok)
            await self.prepared_job()
            ready = self.fixture.cwd / 'ready.json'
            fixture_ready = json.loads(ready.read_bytes())
            self.assertEqual([fixture_ready['helper_pid'], fixture_ready['child_pid']], self.pids[1:])
            decision = await self.event(reader, writer)
            self.assertTrue(decision['ok'], decision)
            self.assertFalse((await self.event(reader, writer))['ok'])
            outcome = await asyncio.to_thread(self.fixture.read, self.job)
            self.assertEqual((outcome['status'], outcome['error_code']),
                             ('cancelled', 'EXECUTION_CANCELLED'))
            self.assertTrue(self.flag.is_set())
            self.assertTrue(all(not Path(f'/proc/{pid}').exists() for pid in self.pids))
            (self.fixture.cwd / 'pids').unlink()
            artifact = outcome['execution']['streaming']['artifact_id']
            spool = self.fixture.root / 'jobs' / 'spool' / artifact
            self.assertTrue(ready.is_file())
            self.assertTrue((spool / 'manifest.json').is_file())
            self.assertIn(b'fixture', (spool / 'stdout').read_bytes())
            evidence = self.evidence
            if evidence:
                root = Path(evidence)
                root.mkdir(mode=0o700)
                shutil.copyfile(ready, root / 'ready.json')
                shutil.copytree(spool, root / 'spool')
                record = self.fixture.root / 'jobs' / f'{self.job}.json'
                shutil.copyfile(record, root / 'sealed-job.json')
                decision['receipt_to_terminal_observed_upper_ns'] = (
                    time.monotonic_ns() - decision['received_ns']
                )
                (root / 'decision.json').write_text(json.dumps(decision, indent=2) + '\n')
                files = [path for path in root.rglob('*') if path.is_file()]
                (root / 'cleanup.json').write_text(json.dumps({
                    'fixture_only': True, 'owned_processes_absent': True,
                    'pid_file_removed': not (self.fixture.cwd / 'pids').exists(),
                    'sha256': {str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
                               for path in files},
                }, indent=2) + '\n')
            writer.close()
            await writer.wait_closed()
        asyncio.run(self.exercise(scenario))
        evidence = self.evidence
        if evidence:
            (Path(evidence) / 'teardown.json').write_text(json.dumps({
                'listener_closed': True, 'observer_connections_closed': True,
                'observer_test_key_removed': True,
            }) + '\n')

    def test_unauthorized_wrong_job_and_delayed_event_have_no_effect(self):
        async def scenario():
            _, wrong, ok = await self.observer(b'incorrect')
            self.assertFalse(ok)
            wrong.close()
            await wrong.wait_closed()
            reader, writer, ok = await self.observer()
            self.assertTrue(ok)
            unauth = await self.rpc('l06_register', {
                'nonce': self.nonce, 'task': 'sleep', 'working_directory': str(self.fixture.cwd),
                'ttl_seconds': 15,
            }, key=self.key.decode())
            self.assertEqual(unauth, {'ok': False, 'http_status': 401})
            self.assertEqual((await self.rpc('aee_job_cancel', {'job_id': 'irrelevant'},
                                             key=self.key.decode()))['http_status'], 401)
            await self.prepared_job()
            store = self.fixture.root / 'jobs'
            record = store / f'{self.job}.json'
            before, records = record.read_bytes(), set(store.glob('A3JOB-*.json'))
            for wrong in ({'job_id': 'wrong'}, {'nonce': 'wrong'},
                          {'guard': asdict(self.guard) | {'start_ticks': 0}},
                          {'verb': 'cancel'}):
                self.assertFalse((await self.event(reader, writer, **wrong))['ok'])
                self.assertFalse(self.flag.is_set())
                self.assertEqual((await self.rpc('aee_job_status', {'job_id': self.job}))['status'],
                                 'running')
            sent = time.monotonic_ns()
            await asyncio.sleep(5.05)
            self.assertFalse((await self.event(reader, writer, sent_ns=sent))['ok'])
            self.assertEqual(record.read_bytes(), before)
            self.assertEqual(set(store.glob('A3JOB-*.json')), records)
            self.assertFalse(self.flag.is_set())
            writer.close()
            await writer.wait_closed()
        asyncio.run(self.exercise(scenario))

    def test_expiry_revoke_disconnect_restart_and_terminal(self):
        for case in ('expired', 'revoked', 'disconnect', 'restart', 'terminal'):
            with self.subTest(case=case):
                isolated = IsolatedGatewayL06()
                isolated.setUp()
                try:
                    async def scenario():
                        reader, writer, ok = await isolated.observer()
                        self.assertTrue(ok)
                        await isolated.prepared_job('normal' if case == 'terminal' else 'sleep')
                        if case == 'expired':
                            isolated.now += 15
                        elif case == 'revoked':
                            self.assertTrue((await isolated.rpc('l06_revoke', {
                                'nonce': isolated.nonce,
                            }))['ok'])
                        elif case == 'disconnect':
                            writer.close()
                            await writer.wait_closed()
                            for _ in range(100):
                                if isolated.l06.observer is None:
                                    break
                                await asyncio.sleep(.01)
                            self.assertIsNone(isolated.l06.observer)
                            reader, writer, ok = await isolated.observer()
                            self.assertTrue(ok)
                        elif case == 'restart':
                            # A fresh decision service has no prior authorization.
                            replacement = isolated.new_l06()
                            fresh = await replacement.start_observer()
                            old_port = isolated.port
                            isolated.port = fresh.sockets[0].getsockname()[1]
                            new_reader, new_writer, ok = await isolated.observer()
                            try:
                                self.assertTrue(ok)
                                self.assertFalse((await isolated.event(new_reader, new_writer))['ok'])
                            finally:
                                new_writer.close()
                                await new_writer.wait_closed()
                                fresh.close()
                                await fresh.wait_closed()
                                await replacement.close_observer()
                                isolated.port = old_port
                            self.assertFalse(isolated.flag.is_set())
                            return
                        else:
                            outcome = await asyncio.to_thread(isolated.fixture.read, isolated.job)
                            self.assertEqual(outcome['status'], 'completed')
                            # Replay after a terminal publication, even if a guard tuple is supplied.
                            from aee.mcp_runtime.cancel_intent import ProcessIdentity
                            isolated.guard = ProcessIdentity('old-boot', 1, 1, 1000)
                        self.assertFalse((await isolated.event(reader, writer))['ok'])
                        self.assertFalse(isolated.flag.is_set())
                        writer.close()
                        await writer.wait_closed()
                    asyncio.run(isolated.exercise(scenario))
                finally:
                    isolated.doCleanups()
