"""Regression tests for bounded replay and score admission."""

from threading import Barrier, Event

import pytest

from whatifd import execution
from whatifd.deadlines import Deadline
from whatifd.resources import ResourceLimitError


def test_parallel_window_stops_at_terminal_failure() -> None:
    control = execution.ExecutionControl(workers=2)
    barrier = Barrier(2, timeout=5)
    finished = Event()
    pulled = []
    calls = []

    def values():
        for number in range(100):
            pulled.append(number)
            yield number

    def replay(number: int) -> int:
        calls.append(number)
        barrier.wait()
        if number == 1:
            raise ResourceLimitError("fixture", 1)
        try:
            assert control._stop.wait(5)
            control.check()
        finally:
            finished.set()
        return number

    with pytest.raises(ResourceLimitError, match="fixture"):
        list(control.ordered_map(replay, values()))
    assert finished.wait(5)
    assert sorted(calls) == pulled == [0, 1]


def test_replay_and_score_have_independent_admission_rates(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 0.0

    def advance(delay: float) -> None:
        nonlocal now
        now += delay

    control = execution.ExecutionControl(replays_per_second=2, scores_per_second=4)
    monkeypatch.setattr(execution, "monotonic", lambda: now)
    monkeypatch.setattr(control._stop, "wait", advance)
    deadline = Deadline.after("run", 30)

    control.admit("replay", deadline)
    control.admit("score", deadline)
    assert now == 0
    control.admit("score", deadline)
    assert now == 0.25
    control.admit("replay", deadline)
    assert now == 0.5
