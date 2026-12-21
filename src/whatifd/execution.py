"""Bound concurrent I/O, pace stage starts, and measure completed work."""

from __future__ import annotations

from collections import Counter, deque
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from itertools import islice
from threading import Event, Lock
from time import monotonic
from typing import TypeVar

from whatifd.deadlines import Deadline

T = TypeVar("T")
U = TypeVar("U")


class ExecutionStoppedError(RuntimeError):
    """Another job ended the current evaluation."""


class RunMetrics:
    def __init__(self) -> None:
        self._lock = Lock()
        self._values: Counter[str] = Counter()
        self._active: Counter[str] = Counter()

    def add(self, name: str, amount: int = 1) -> None:
        with self._lock:
            self._values[name] += amount

    @contextmanager
    def stage(self, stage: str) -> Iterator[None]:
        started = monotonic()
        with self._lock:
            self._values[f"{stage}_started"] += 1
            self._active[stage] += 1
            peak = f"{stage}_peak"
            self._values[peak] = max(self._values[peak], self._active[stage])
        try:
            yield
        finally:
            with self._lock:
                self._active[stage] -= 1
                self._values[f"{stage}_finished"] += 1
                self._values[f"{stage}_us"] += int((monotonic() - started) * 1_000_000)

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return dict(self._values)


active_metrics: ContextVar[RunMetrics | None] = ContextVar("whatifd_metrics", default=None)


@contextmanager
def collect_metrics(metrics: RunMetrics | None) -> Iterator[None]:
    token = active_metrics.set(metrics)
    try:
        yield
    finally:
        active_metrics.reset(token)


class ExecutionControl:
    """Share admission and cancellation between the replay and score stages."""

    def __init__(
        self,
        *,
        workers: int = 1,
        replays_per_second: float | None = None,
        scores_per_second: float | None = None,
    ) -> None:
        self.workers = workers
        self.metrics = RunMetrics()
        self._rates = {"replay": replays_per_second, "score": scores_per_second}
        self._next: dict[str, float] = {}
        self._lock = Lock()
        self._stop = Event()
        self._failure: BaseException | None = None

    def check(self) -> None:
        if self._stop.is_set():
            raise ExecutionStoppedError("Evaluation stopped before starting more work.")

    def admit(self, stage: str, deadline: Deadline) -> None:
        self.check()
        deadline.remaining()
        rate = self._rates[stage]
        if rate is None:
            return
        while True:
            with self._lock:
                now = monotonic()
                delay = self._next.get(stage, now) - now
                if delay <= 0:
                    self.check()
                    self._next[stage] = now + 1 / rate
                    return
            self._stop.wait(min(delay, deadline.remaining()))
            self.check()
            deadline.remaining()

    def ordered_map(self, fn: Callable[[T], U], values: Iterable[T]) -> Iterator[U]:
        """Retain at most one submitted unit per worker and emit in source order."""
        if self.workers == 1:
            for value in values:
                yield fn(value)
            return

        def guarded(value: T) -> U:
            self.check()
            try:
                return fn(value)
            except BaseException as exc:
                with self._lock:
                    if self._failure is None:
                        self._failure = exc
                    self._stop.set()
                raise

        executor = ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix="whatifd-eval")
        items = iter(values)
        pending: deque[Future[U]] = deque()
        try:
            for item in islice(items, self.workers):
                pending.append(executor.submit(copy_context().run, guarded, item))
            while pending:
                yield pending.popleft().result()
                self.check()
                for item in islice(items, 1):
                    pending.append(executor.submit(copy_context().run, guarded, item))
        except ExecutionStoppedError:
            if self._failure is not None:
                raise self._failure from None
            raise
        finally:
            self._stop.set()
            executor.shutdown(wait=False, cancel_futures=True)
