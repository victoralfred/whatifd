"""Phase 10.3 — `build_delta_fn` closure tests."""

from __future__ import annotations

import sys
from typing import Any, Literal

import pytest

from whatifd.adapters.protocols import AdapterMetadata, JudgeResult, RawTrace, Scorer
from whatifd.adapters.stub import StubScorer
from whatifd.cache.keying import CacheKeyComponents
from whatifd.cli_pipeline import build_delta_fn
from whatifd.config import ChangeConfig
from whatifd.contract import ReplayConfig, ReplayOutput, ScoreCase, ToolCache, TraceInput
from whatifd.runner_loader import LoadedRunner
from whatifd.types.sensitive import Sensitive


def _raw(trace_id: str = "t-1", cohort: str = "failure") -> RawTrace:
    return RawTrace(
        trace_id=trace_id,
        cohort=cohort,
        user_message=Sensitive("hello", classification="user_message"),
        original_response=Sensitive("orig response", classification="original_response"),
    )


def _sync_runner(
    trace_input: TraceInput,
    config: ReplayConfig,
    tool_cache: ToolCache,
) -> ReplayOutput:
    _ = (config, tool_cache)
    return ReplayOutput(text=f"replayed:{trace_input.user_message}")


async def _async_runner(
    trace_input: TraceInput,
    config: ReplayConfig,
    tool_cache: ToolCache,
) -> ReplayOutput:
    _ = (config, tool_cache)
    return ReplayOutput(text=f"async-replayed:{trace_input.user_message}")


def _raising_runner(
    _trace_input: TraceInput,
    _config: ReplayConfig,
    _tool_cache: ToolCache,
) -> ReplayOutput:
    raise RuntimeError("simulated runner failure")


class _ScoringScorer:
    """Scorer that returns a fixed score, recording the ScoreCase
    it received so tests can assert the closure projected the
    runner output correctly."""

    def __init__(self, score: float | None = 0.42) -> None:
        self._score = score
        self.last_case: ScoreCase | None = None

    def score(self, case: ScoreCase) -> JudgeResult:
        self.last_case = case
        return JudgeResult(
            trace_id=case.trace_id,
            score=self._score,
            rationale=Sensitive("ok", classification="judge_rationale"),
            judge_model_id="test",
        )

    def cache_key_components(self, case: ScoreCase) -> CacheKeyComponents:
        _ = case
        return CacheKeyComponents(
            whatif_schema_version="v0.1",
            whatif_scorer_adapter_version="0.0.0",
            scorer_type="test",
            scorer_package_version="0.0.0",
            judge_provider="test",
            judge_model_id="test",
            judge_model_snapshot=None,
            rendered_prompt_hash="0" * 16,
            rubric_hash="0" * 16,
            scoring_parameters_hash="0" * 16,
            score_case_serialization_version="v1",
            score_case_hash="0" * 16,
            original_output_hash="0" * 16,
            replayed_output_hash="0" * 16,
        )

    def adapter_metadata(self) -> AdapterMetadata:
        return AdapterMetadata(adapter_id="test", package_version="0.0.0", sdk_version=None)


def _change() -> ChangeConfig:
    return ChangeConfig(system_prompt="new prompt", model=None)


def _loaded(callable_: Any, kind: Literal["sync", "async"]) -> LoadedRunner:
    return LoadedRunner(callable_=callable_, kind=kind, reference="python:test:fixture")


def test_sync_runner_runs_through_kernel_and_produces_score() -> None:
    scorer = _ScoringScorer(score=0.7)
    delta_fn = build_delta_fn(
        loaded_runner=_loaded(_sync_runner, "sync"),
        scorer=scorer,
        change=_change(),
        replay_timeout_seconds=10.0,
    )
    delta = delta_fn(_raw())
    assert delta == 0.7
    # The closure built the ScoreCase with the runner's output.
    assert scorer.last_case is not None
    assert scorer.last_case.replayed_output.text == "replayed:hello"
    # And projected original/input from the RawTrace's Sensitive
    # fields via .unwrap.
    assert scorer.last_case.input.user_message == "hello"
    assert scorer.last_case.original_output.text == "orig response"


_EXEC_E2E_CHILD = """\
import sys, json

def send(o):
    sys.stdout.write(json.dumps(o) + "\\n"); sys.stdout.flush()

def recv():
    line = sys.stdin.readline()
    return json.loads(line) if line else None

send({"v":1,"type":"hello","protocol":"whatifd-exec/1",
      "runner_name":"e2e","runner_version":"1.0"})
recv()  # hello_ack
while True:
    f = recv()
    if f is None or f.get("type") == "shutdown":
        break
    msg = f.get("trace_input", {}).get("user_message", "")
    send({"v":1,"type":"replay_response","request_id":f.get("request_id"),
          "output":{"text":"replayed:" + msg,"tool_spans":[],"metadata":{}}})
"""


@pytest.mark.skipif(sys.platform == "win32", reason="exec: lane is POSIX-only in v1")
def test_exec_runner_runs_through_kernel_and_produces_score(tmp_path) -> None:
    # End-to-end (§15): an exec: runner flows through the real
    # build_delta_fn → replay kernel → scorer path, exactly like the
    # python: lane. The child's ReplayOutput must reach the ScoreCase.
    from whatifd.exec_runner import ExecRunner

    child = tmp_path / "agent.py"
    child.write_text(_EXEC_E2E_CHILD, encoding="utf-8")
    runner = ExecRunner([sys.executable, str(child)])
    scorer = _ScoringScorer(score=0.7)
    delta_fn = build_delta_fn(
        loaded_runner=LoadedRunner(callable_=runner, kind="sync", reference="exec:python agent.py"),
        scorer=scorer,
        change=_change(),
        replay_timeout_seconds=10.0,
    )
    try:
        delta = delta_fn(_raw())
    finally:
        runner.close()

    assert delta == 0.7
    assert scorer.last_case is not None
    # The exec child's output reached the ScoreCase through the kernel.
    assert scorer.last_case.replayed_output.text == "replayed:hello"
    assert scorer.last_case.input.user_message == "hello"


def test_original_tool_spans_threaded_into_score_case() -> None:
    # 108b: build_delta_fn must carry the original trace's tool_spans into
    # ScoreCase.original_output so the scorer can read the reference (the
    # tool results the agent observed) via case.original_output.tool_spans.
    # Previously dropped — which forced faithfulness-style scorers to
    # re-fetch the reference out of band (the live-Langfuse session).
    from whatifd.contract import ToolSpan

    rt = RawTrace(
        trace_id="t-spans",
        cohort="failure",
        user_message=Sensitive("hello", classification="user_message"),
        original_response=Sensitive("orig", classification="original_response"),
        tool_spans=[
            ToolSpan(
                name="search",
                output=Sensitive("the tool result", classification="user_content"),
            )
        ],
    )
    scorer = _ScoringScorer(score=0.5)

    def consume_search(
        trace_input: TraceInput, config: ReplayConfig, tool_cache: ToolCache
    ) -> ReplayOutput:
        assert tool_cache.lookup("search", {}) == "the tool result"
        # Equal response text alone must not erase a tool-aware score.
        return ReplayOutput(text="orig")

    delta_fn = build_delta_fn(
        loaded_runner=_loaded(consume_search, "sync"),
        scorer=scorer,
        change=_change(),
        replay_timeout_seconds=10.0,
    )
    assert delta_fn(rt) == 0.5

    assert scorer.last_case is not None
    original_spans = scorer.last_case.original_output.tool_spans
    assert len(original_spans) == 1
    assert original_spans[0].name == "search"
    assert original_spans[0].output is not None
    assert original_spans[0].output.unwrap(reason="test") == "the tool result"


def test_runner_replays_against_cached_tool_output() -> None:
    # 108b-2: build_delta_fn populates the ToolCache from rt.tool_spans, so a
    # runner calling tool_cache.lookup(name, args) gets the ORIGINAL output
    # (use-original — side effects don't re-fire) instead of a cache miss.
    from whatifd.contract import ToolSpan

    seen: dict[str, Any] = {}

    def _tool_using_runner(
        trace_input: TraceInput,
        config: ReplayConfig,
        tool_cache: ToolCache,
    ) -> ReplayOutput:
        _ = (trace_input, config)
        seen["cached"] = tool_cache.lookup("search", {"q": "weather"})
        return ReplayOutput(text="ok")

    rt = RawTrace(
        trace_id="t-cache",
        cohort="failure",
        user_message=Sensitive("hi", classification="user_message"),
        original_response=Sensitive("orig", classification="original_response"),
        tool_spans=[
            ToolSpan(
                name="search",
                args={"q": "weather"},
                output=Sensitive("sunny", classification="user_content"),
            )
        ],
    )
    delta_fn = build_delta_fn(
        loaded_runner=_loaded(_tool_using_runner, "sync"),
        scorer=_ScoringScorer(score=0.0),
        change=_change(),
        replay_timeout_seconds=10.0,
    )
    delta_fn(rt)
    assert seen["cached"] == "sunny"


def test_async_runner_via_asyncio_run() -> None:
    scorer = _ScoringScorer(score=0.3)
    delta_fn = build_delta_fn(
        loaded_runner=_loaded(_async_runner, "async"),
        scorer=scorer,
        change=_change(),
        replay_timeout_seconds=10.0,
    )
    delta = delta_fn(_raw())
    assert delta == 0.3
    assert scorer.last_case is not None
    assert scorer.last_case.replayed_output.text == "async-replayed:hello"


def test_runner_exception_surfaces_through_replay_failure_to_pipeline() -> None:
    """A runner that raises produces a `ReplayFailure(runner_exception)`
    from the kernel, which the closure raises as `_ReplayStageError`.
    The pipeline's exception path catches it as `scorer_unavailable`
    (cardinal #1: every expected failure is structured data; v0.1
    shape collapses replay+score into one closure surface)."""
    scorer = _ScoringScorer()
    delta_fn = build_delta_fn(
        loaded_runner=_loaded(_raising_runner, "sync"),
        scorer=scorer,
        change=_change(),
        replay_timeout_seconds=10.0,
    )
    with pytest.raises(Exception, match="replay failed"):
        delta_fn(_raw())
    # Scorer never invoked because replay failed first.
    assert scorer.last_case is None


def test_scorer_returning_none_raises_scorer_structural_error() -> None:
    """Cardinal #1: `JudgeResult.score == None` raises into the
    pipeline's exception path. Pin the message so a refactor that
    drops the `score is None` check fails first."""
    scorer = _ScoringScorer(score=None)
    delta_fn = build_delta_fn(
        loaded_runner=_loaded(_sync_runner, "sync"),
        scorer=scorer,
        change=_change(),
        replay_timeout_seconds=10.0,
    )
    with pytest.raises(Exception, match=r"JudgeResult\(score=None\)"):
        delta_fn(_raw())


def test_change_config_system_prompt_threads_through_replay_config() -> None:
    """The runner receives a `ReplayConfig` constructed from
    `cfg.change`. Pin that the system_prompt makes it through —
    a regression that drops the field would silently run the
    runner against the original prompt, which would Ship-misclassify
    every change."""

    received: list[ReplayConfig] = []

    def _capturing_runner(
        trace_input: TraceInput,
        config: ReplayConfig,
        tool_cache: ToolCache,
    ) -> ReplayOutput:
        _ = (trace_input, tool_cache)
        received.append(config)
        return ReplayOutput(text="ok")

    delta_fn = build_delta_fn(
        loaded_runner=_loaded(_capturing_runner, "sync"),
        scorer=_ScoringScorer(),
        change=ChangeConfig(system_prompt="THE NEW PROMPT", model=None),
        replay_timeout_seconds=10.0,
    )
    delta_fn(_raw())
    assert len(received) == 1
    assert received[0].system_prompt == "THE NEW PROMPT"


def test_explicit_stub_fixture_still_supplies_demo_deltas() -> None:
    scorer: Scorer = StubScorer(score_fn=lambda _: 0.5)
    delta_fn = build_delta_fn(
        loaded_runner=_loaded(_sync_runner, "sync"),
        scorer=scorer,
        change=_change(),
        replay_timeout_seconds=10.0,
    )
    assert delta_fn(_raw("t-1")) == 0.5
    assert delta_fn(_raw("t-2", cohort="baseline")) == 0.5


def test_replay_stage_error_carries_structured_replay_code() -> None:
    """The `_ReplayStageError.replay_code` attribute carries the
    kernel's ReplayFailure.code as a typed field — not only baked
    into the message. Cardinal #1: structured data over string-
    parsed messages.

    Pin this so a future refactor that drops the attribute (e.g.,
    collapses back to single-arg Exception) fails first."""
    from whatifd.cli_pipeline import _ReplayStageError

    err = _ReplayStageError(replay_code="runner_timeout", message="msg")
    assert err.replay_code == "runner_timeout"
    assert "msg" in str(err)


def test_scorer_structural_error_carries_rationale_classification() -> None:
    """`_ScorerStructuralError.rationale_classification` carries
    the Sensitive classification as a typed attribute."""
    from whatifd.cli_pipeline import _ScorerStructuralError

    err = _ScorerStructuralError(rationale_classification="judge_rationale", message="msg")
    assert err.rationale_classification == "judge_rationale"


def test_closure_docstring_carries_runner_reference() -> None:
    """The closure's __doc__ records the LoadedRunner reference for
    debugger / tracer visibility — useful when run_pipeline's
    delta_fn shows up in a stack trace."""
    delta_fn = build_delta_fn(
        loaded_runner=LoadedRunner(
            callable_=_sync_runner, kind="sync", reference="python:my.module:run"
        ),
        scorer=_ScoringScorer(),
        change=_change(),
        replay_timeout_seconds=10.0,
    )
    assert "python:my.module:run" in (delta_fn.__doc__ or "")
    assert "kind=sync" in (delta_fn.__doc__ or "")


@pytest.mark.parametrize("delta", [1.0, -1.0, 0.0001, -0.0001])
def test_identical_text_only_rejects_nonzero_delta(delta):
    from whatifd.replay.closure_errors import _ScorerStructuralError

    fn = build_delta_fn(
        loaded_runner=_loaded(lambda *_: ReplayOutput(text="orig response"), "sync"),
        scorer=_ScoringScorer(score=delta),
        change=_change(),
        replay_timeout_seconds=10.0,
    )
    with pytest.raises(_ScorerStructuralError) as error:
        fn(_raw())
    assert error.value.reason == "identical_output_delta"


@pytest.mark.parametrize(
    ("response", "delta"),
    [
        (ReplayOutput(text="orig response"), 0.0),
        (ReplayOutput(text="orig response", metadata={"latency_ms": 150}), 0.6),
        (ReplayOutput(text="orig response", cost=3), -0.2),
        (ReplayOutput(text="orig response "), 0.25),
    ],
)
def test_equal_text_can_tie_or_carry_other_scorable_evidence(response, delta):
    fn = build_delta_fn(
        loaded_runner=_loaded(lambda *_: response, "sync"),
        scorer=_ScoringScorer(score=delta),
        change=_change(),
        replay_timeout_seconds=10.0,
    )
    assert fn(_raw()) == delta
