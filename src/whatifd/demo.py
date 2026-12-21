"""Offline fixtures illustrating the three evaluation outcomes."""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING

from whatifd.contract import ReplayConfig, ReplayOutput, ScoreCase, ToolCache, TraceInput

if TYPE_CHECKING:
    from whatifd.adapters.stub import StubScorer, StubTraceSource


class DemoScenario(StrEnum):
    SHIP = "ship"
    DONT_SHIP = "dont-ship"
    INCONCLUSIVE = "inconclusive"


def demo_source(scenario: DemoScenario) -> StubTraceSource:
    from whatifd.adapters.stub import StubTraceSource, StubTraceSpec

    count = 3 if scenario == DemoScenario.INCONCLUSIVE else 80
    return StubTraceSource(
        [
            StubTraceSpec(f"demo-{index}", f"What is {index} + 1?", str(index + 1), "baseline")
            for index in range(count)
        ]
    )


def replay(trace_input: TraceInput, config: ReplayConfig, tool_cache: ToolCache) -> ReplayOutput:
    number = int(trace_input.user_message.split()[2])
    answer = number if config.system_prompt == DemoScenario.DONT_SHIP else number + 1
    return ReplayOutput(text=str(answer), tool_spans=[], metadata={})


def demo_scorer() -> StubScorer:
    from whatifd.adapters.stub import StubScorer

    def score(case: ScoreCase) -> float:
        return 0.0 if case.replayed_output.text == case.original_output.text else -1.0

    return StubScorer(score_fn=score, judge_model_id="offline-demo-exact-match")
