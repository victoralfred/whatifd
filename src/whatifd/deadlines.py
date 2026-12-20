"""Monotonic stage deadlines and cooperative cancellation for trusted callbacks."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from concurrent.futures import Future, wait
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass
from threading import Thread
from time import monotonic
from typing import Literal, TypeVar

DeadlineStage = Literal["ingest", "replay", "score", "run"]
T = TypeVar("T")


class DeadlineExceededError(TimeoutError):
    """A whatifd deadline expired, independent of provider I/O timeouts."""

    def __init__(self, stage: DeadlineStage, seconds: float) -> None:
        self.stage = stage
        self.seconds = seconds
        super().__init__(f"The {stage} deadline expired.")


@dataclass(frozen=True, slots=True)
class Deadline:
    stage: DeadlineStage
    seconds: float
    expires_at: float

    @classmethod
    def after(cls, stage: DeadlineStage, seconds: float) -> Deadline:
        return cls(stage, seconds, monotonic() + seconds)

    def limit(self, stage: DeadlineStage, seconds: float) -> Deadline:
        stage_deadline = self.after(stage, seconds)
        return min(self, stage_deadline, key=lambda deadline: deadline.expires_at)

    def remaining(self) -> float:
        remaining = self.expires_at - monotonic()
        if remaining <= 0:
            raise DeadlineExceededError(self.stage, self.seconds)
        return remaining


_active: ContextVar[Deadline | None] = ContextVar("whatifd_deadline", default=None)


def remaining_seconds() -> float | None:
    """Return the callback's remaining budget, or raise when cancellation is due."""
    deadline = _active.get()
    return deadline.remaining() if deadline is not None else None


@contextmanager
def bind_deadline(deadline: Deadline) -> Iterator[None]:
    token = _active.set(deadline)
    try:
        yield
    finally:
        _active.reset(token)


def call_with_deadline(function: Callable[[], T], deadline: Deadline) -> T:
    """Bound the caller's wait and expose the deadline to cooperative callbacks.

    An arbitrary synchronous callback can outlive the wait. The CLI stops
    scheduling work for that run after this deadline expires.
    """
    deadline.remaining()
    result: Future[T] = Future()

    def invoke() -> None:
        try:
            with bind_deadline(deadline):
                deadline.remaining()
                value = function()
        except BaseException as exc:
            result.set_exception(exc)
        else:
            result.set_result(value)

    worker = Thread(
        target=copy_context().run,
        args=(invoke,),
        name=f"whatifd-{deadline.stage}",
        daemon=True,
    )
    worker.start()
    completed, _ = wait((result,), timeout=deadline.remaining())
    if not completed:
        raise DeadlineExceededError(deadline.stage, deadline.seconds)
    deadline.remaining()
    worker.join()
    return result.result()


async def await_with_deadline(awaitable: Awaitable[T]) -> T:
    """Cancel cooperative async work at the active deadline."""
    deadline = _active.get()
    if deadline is None:
        return await awaitable
    timer = asyncio.timeout(max(0.0, deadline.expires_at - monotonic()))
    try:
        async with timer:
            result = await awaitable
    except TimeoutError:
        if timer.expired():
            raise DeadlineExceededError(deadline.stage, deadline.seconds) from None
        raise
    deadline.remaining()
    return result
