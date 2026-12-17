"""One deadline and one in-flight discovery worker per gateway process."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
import threading
import time


REGISTRY_TIMEOUT = 10.0
_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="aee-registry")
_slot = threading.Lock()
_request = ContextVar("registry_request", default=None)


class RegistryRequestError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def registry_checkpoint(deadline=None):
    """Return the effective subprocess deadline, or stop incomplete discovery."""
    request = _request.get()
    if request is None:
        return deadline
    expiry, cancelled = request
    if time.monotonic() >= expiry:
        raise RegistryRequestError("REGISTRY_DEADLINE_EXCEEDED")
    if cancelled.is_set():
        raise RegistryRequestError("REGISTRY_CANCELLED")
    return expiry if deadline is None else min(deadline, expiry)


async def bounded_registry(collect, timeout=REGISTRY_TIMEOUT):
    expiry = time.monotonic() + timeout
    if not _slot.acquire(blocking=False):
        raise RegistryRequestError("REGISTRY_BUSY")
    cancelled = threading.Event()

    def run():
        token = _request.set((expiry, cancelled))
        try:
            registry_checkpoint()
            response = collect()
            registry_checkpoint()
            return response
        finally:
            _request.reset(token)
            _slot.release()

    try:
        future = asyncio.get_running_loop().run_in_executor(_worker, run)
    except BaseException:
        _slot.release()
        raise
    # The worker owns its slot until it exits, even after its caller leaves.
    # Retrieve detached exceptions after timeout or task cancellation.
    future.add_done_callback(lambda result: None if result.cancelled() else result.exception())
    try:
        response = await asyncio.wait_for(asyncio.shield(future), max(0, expiry - time.monotonic()))
        if time.monotonic() >= expiry:
            raise RegistryRequestError("REGISTRY_DEADLINE_EXCEEDED")
        return response
    except TimeoutError:
        raise RegistryRequestError("REGISTRY_DEADLINE_EXCEEDED") from None
    finally:
        cancelled.set()
