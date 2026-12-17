import asyncio
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

from aee.mcp_runtime.process import Limits, run_bounded
from aee.mcp_runtime.registry import RegistryRequestError, bounded_registry, registry_checkpoint


class RegistryDeadline(unittest.IsolatedAsyncioTestCase):
    async def healthy(self):
        for _ in range(200):
            try:
                return await bounded_registry(lambda: 'complete')
            except RegistryRequestError as error:
                if error.code != 'REGISTRY_BUSY':
                    raise
                await asyncio.sleep(.01)
        self.fail('Registry worker did not return its slot')

    async def test_noninterruptible_inventory_abandons_response_and_bounds_contention(self):
        gate = threading.Event()
        entered = threading.Event()

        def inventory():
            entered.set()
            gate.wait(timeout=3)
            registry_checkpoint()
            return 'partially verified package'

        start = time.monotonic()
        try:
            with self.assertRaisesRegex(RegistryRequestError, 'REGISTRY_DEADLINE_EXCEEDED'):
                await bounded_registry(inventory, timeout=.1)
            self.assertTrue(entered.is_set())
            self.assertLess(time.monotonic() - start, .8)
            for _ in range(8):
                with self.assertRaisesRegex(RegistryRequestError, 'REGISTRY_BUSY'):
                    await bounded_registry(lambda: self.fail('extra worker was started'))
        finally:
            gate.set()
        self.assertEqual(await self.healthy(), 'complete')

    async def exercise_probe(self, *, cancel):
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / 'pid'
            script = ("import os, pathlib, time;"
                      f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid())); time.sleep(30)")
            task = asyncio.create_task(bounded_registry(
                lambda: run_bounded([sys.executable, '-B', '-c', script], env={},
                                    limits=Limits(timeout=20)), timeout=5 if cancel else .8))
            try:
                for _ in range(60):
                    if pid_file.is_file() and pid_file.stat().st_size:
                        break
                    await asyncio.sleep(.01)
                pid = int(pid_file.read_text())
                if cancel:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                else:
                    with self.assertRaisesRegex(RegistryRequestError, 'REGISTRY_DEADLINE_EXCEEDED'):
                        await task
                self.assertEqual(await self.healthy(), 'complete')
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    async def test_hung_probe_obeys_shared_deadline_and_is_reaped(self):
        await self.exercise_probe(cancel=False)

    async def test_async_cancellation_reaches_probe_and_reaps_it(self):
        await self.exercise_probe(cancel=True)

    async def test_budget_applies_to_total_work(self):
        def scan():
            time.sleep(.06)
            registry_checkpoint()
            time.sleep(.06)
            return 'late'

        with self.assertRaisesRegex(RegistryRequestError, 'REGISTRY_DEADLINE_EXCEEDED'):
            await bounded_registry(scan, timeout=.10)
        self.assertEqual(await self.healthy(), 'complete')
