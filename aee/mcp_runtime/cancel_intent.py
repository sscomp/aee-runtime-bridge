"""Default-off L06 cancellation decision core, with no transport or gateway wiring."""

from dataclasses import dataclass
from threading import Event
from time import monotonic
from typing import Callable


@dataclass(frozen=True)
class Scope:
    principal: str
    nonce: str
    task_sha256: str
    cwd: str
    directory_identity: tuple[int, int]
    agent: str = "hermes"
    mode: str = "autonomous"


@dataclass(frozen=True)
class ProcessIdentity:
    boot_id: str
    pid: int
    start_ticks: int
    uid: int


@dataclass(frozen=True)
class WorkerSnapshot:
    job_id: str
    generation: object
    status: str
    guard: ProcessIdentity | None
    cancel_event: Event


@dataclass
class _Intent:
    handle: object
    scope: Scope
    observer_session: object
    deadline: float
    job_id: str | None = None
    generation: object | None = None


class CancelIntentGate:
    """Own one volatile L06 cancellation per gate instance.

    The worker lifecycle must use the same lock.

    Callers supply authenticated principal and observer identities. A worker
    snapshot must report an independently revalidated live guard or no guard.
    On detected disconnect, invalidate that observer session under this lock.
    """

    def __init__(
        self,
        lock,
        worker_snapshot: Callable[[str], WorkerSnapshot | None],
        *,
        enabled: bool = False,
        clock: Callable[[], float] = monotonic,
    ):
        self._lock = lock
        self._worker_snapshot = worker_snapshot
        self._enabled = enabled
        self._clock = clock
        self._intent: _Intent | None = None
        self._consumed = False

    def register(self, scope: Scope, observer_session: object, ttl_seconds: float) -> object | None:
        with self._lock:
            if (not self._enabled or self._consumed or observer_session is None
                    or (scope.agent, scope.mode) != ("hermes", "autonomous")
                    or not 0 < ttl_seconds <= 180):
                return None
            if self._current() is not None:
                return None
            handle = object()
            self._intent = _Intent(handle, scope, observer_session, self._clock() + ttl_seconds)
            return handle

    def _current(self) -> _Intent | None:
        intent = self._intent
        if intent is not None and self._clock() >= intent.deadline:
            self._intent = None
        return self._intent

    def bind(self, handle: object, scope: Scope, job_id: str, generation: object) -> bool:
        """Bind the single worker at admission using its authenticated scope."""
        with self._lock:
            intent = self._current()
            if (intent is None or intent.handle is not handle or intent.scope != scope
                    or intent.job_id is not None or not job_id or generation is None):
                return False
            intent.job_id = job_id
            intent.generation = generation
            return True

    def revoke(self, handle: object, principal: str) -> bool:
        with self._lock:
            intent = self._current()
            if intent is None or intent.handle is not handle or intent.scope.principal != principal:
                return False
            self._intent = None
            return True

    def disconnect(self, observer_session: object) -> None:
        with self._lock:
            intent = self._current()
            if intent is not None and intent.observer_session is observer_session:
                self._intent = None

    def decide(
        self,
        handle: object,
        observer_session: object,
        job_id: str,
        nonce: str,
        guard: ProcessIdentity,
    ) -> bool:
        """Consume the intent and set the existing cooperative cancel flag."""
        with self._lock:
            intent = self._current()
            if (intent is None or intent.handle is not handle
                    or intent.observer_session is not observer_session
                    or intent.job_id != job_id or intent.scope.nonce != nonce):
                return False
            worker = self._worker_snapshot(job_id)
            if (worker is None or worker.job_id != job_id
                    or worker.generation is not intent.generation or worker.status != "running"
                    or guard is None or worker.guard != guard or worker.cancel_event.is_set()):
                return False
            if self._current() is not intent:
                return False
            self._intent = None
            self._consumed = True
            worker.cancel_event.set()
            return True
