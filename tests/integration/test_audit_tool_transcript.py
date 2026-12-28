"""Parameterized tool replay through the shipped provider projections."""

from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from langfuse.api.core.api_error import ApiError
from whatifd_datadog import DatadogTraceSource
from whatifd_langfuse import LangfuseTraceSource
from whatifd_phoenix import PhoenixTraceSource

from whatifd.adapters.protocols import TraceSource
from whatifd.adapters.stub import StubScorer
from whatifd.cli_pipeline import build_delta_fn
from whatifd.config import ChangeConfig
from whatifd.contract import ReplayConfig, ReplayOutput, ToolCache, TraceInput
from whatifd.pipeline import run_pipeline
from whatifd.replay.tool_cache import CacheMissError
from whatifd.runner_loader import LoadedRunner
from whatifd.types.policy import DecisionPolicy, TrustFloor

from ._fixtures import _default_cache_summary, _default_methodology, _default_runtime

_ARGS = {"location": "London", "options": {"units": "metric"}}


def _phoenix(missing_args: bool) -> TraceSource:
    root = {
        "context.trace_id": "provider-trace",
        "context.span_id": "root",
        "openinference.span.kind": "CHAIN",
        "input.value": {"messages": ["prior turn", "next turn"]},
        "output.value": "original",
        "session.id": "fixture-session",
    }
    spans = [root]
    for i in (2, 1):
        span = {
            "context.trace_id": "provider-trace",
            "context.span_id": f"tool-{i}",
            "parent_id": "root",
            "openinference.span.kind": "TOOL",
            "tool.name": "weather",
            "start_time": f"2026-01-01T00:00:0{i}Z",
            "output.value": {"reading": [i]},
        }
        if not missing_args:
            span["input.value"] = '{"location":"London","options":{"units":"metric"}}'
        spans.append(span)
    spans.insert(
        2,
        {
            "context.trace_id": "provider-trace",
            "context.span_id": "untimed-generation",
            "parent_id": "root",
            "openinference.span.kind": "LLM",
        },
    )
    return PhoenixTraceSource(spans_provider=lambda: spans, cohort_classifier=lambda _: "baseline")


def _datadog(missing_args: bool) -> TraceSource:
    root = {
        "trace_id": "provider-trace",
        "span_id": "root",
        "span_kind": "agent",
        "input": {"messages": [{"role": "user", "content": "next turn"}]},
        "output": {"value": "original"},
        "session_id": "fixture-session",
    }
    spans = [root]
    for i in (2, 1):
        span = {
            "trace_id": "provider-trace",
            "span_id": f"tool-{i}",
            "parent_id": "root",
            "span_kind": "tool",
            "name": "weather",
            "start_ns": 10 + i,
            "output": {"value": f"reading {i}"},
        }
        if not missing_args:
            span["input"] = {"value": '{"location":"London","options":{"units":"metric"}}'}
        spans.append(span)
    spans.insert(
        2,
        {
            "trace_id": "provider-trace",
            "span_id": "untimed-generation",
            "parent_id": "root",
            "span_kind": "llm",
        },
    )
    return DatadogTraceSource(spans_provider=lambda: spans, cohort_classifier=lambda _: "baseline")


def _langfuse(missing_args: bool, *, fetch_error: Exception | None = None) -> TraceSource:
    observations = []
    for i in (2, 1):
        item = SimpleNamespace(
            id=f"tool-{i}",
            type="TOOL",
            name="weather",
            start_time=f"2026-01-01T00:00:0{i}Z",
            output={"reading": [i]},
        )
        if not missing_args:
            item.input = _ARGS
        observations.append(item)
    trace = SimpleNamespace(
        id="provider-trace",
        input={"messages": ["prior turn", "next turn"]},
        output="original",
        metadata={},
        tags=[],
        session_id="fixture-session",
        user_id=None,
        observations=["tool-2", "tool-1"],
    )

    def get(trace_id: str):
        assert trace_id == trace.id
        if fetch_error is not None:
            raise fetch_error
        return SimpleNamespace(observations=observations)

    api = SimpleNamespace(
        trace=SimpleNamespace(
            list=lambda **_: SimpleNamespace(data=[trace]),
            get=get,
        )
    )
    return LangfuseTraceSource(api=api, cohort_classifier=lambda _: "baseline")


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (ApiError(status_code=503, body="PRIVATE_FIXTURE_RESPONSE"), 503),
        (httpx.ReadTimeout("PRIVATE_FIXTURE_RESPONSE"), None),
    ],
)
def test_langfuse_detail_failure_retains_safe_diagnostics(
    error: Exception, status: int | None
) -> None:
    source = _langfuse(False, fetch_error=error)

    def run(trace_input: TraceInput, config: ReplayConfig, tool_cache: ToolCache) -> ReplayOutput:
        pytest.fail("Replay started without the required Langfuse tool transcript.")

    report = _run_tool_fixture(source, run)
    assert report.verdict_state == "inconclusive"
    (failure,) = report.failures
    assert (failure.stage, failure.code) == ("replay", "tool_recording_incomplete")
    assert failure.details["reason"] == "observation_fetch_failed"
    assert failure.details["exception_type"] == type(error).__name__
    assert failure.details.get("http_status") == status
    assert "PRIVATE_FIXTURE_RESPONSE" not in repr(failure)


def test_langfuse_does_not_convert_programming_errors_to_fetch_failures() -> None:
    source = _langfuse(False, fetch_error=RuntimeError("fixture programming error"))
    with pytest.raises(RuntimeError, match="fixture programming error"):
        list(source.iter_traces())


@pytest.mark.parametrize("provider", [_phoenix, _datadog, _langfuse])
@pytest.mark.parametrize("scenario", ["complete", "missing_args", "unconsumed", "caught_mismatch"])
def test_provider_tool_transcript_through_replay(provider, scenario: str) -> None:
    source = provider(scenario == "missing_args")
    (trace,) = list(source.iter_traces())
    assert trace.cluster_key == "fixture-session"
    assert [span.tool_call_id for span in trace.tool_spans if span.kind.lower() == "tool"] == [
        "tool-1",
        "tool-2",
    ]
    calls = []

    def run(trace_input: TraceInput, config: ReplayConfig, tool_cache: ToolCache) -> ReplayOutput:
        assert trace_input.trace_id == "provider-trace"
        assert trace_input.context is not None
        assert "messages" in trace_input.context["recorded_input"]
        if scenario == "caught_mismatch":
            # The cache latches a rejected lookup even when the runner catches it.
            with pytest.raises(CacheMissError):
                tool_cache.lookup("weather", {"location": "elsewhere"})
            return ReplayOutput(text="candidate")
        calls.append(tool_cache.lookup("weather", _ARGS))
        if scenario != "unconsumed":
            calls.append(tool_cache.lookup("weather", _ARGS))
        return ReplayOutput(text="candidate")

    report = _run_tool_fixture(source, run)
    (cohort,) = report.cohort_results
    if scenario == "complete":
        assert not report.failures
        assert cohort.scored == 1
        assert calls == (
            ["reading 1", "reading 2"]
            if provider is _datadog
            else [
                {"reading": [1]},
                {"reading": [2]},
            ]
        )
    else:
        (failure,) = report.failures
        assert cohort.replayed == cohort.scored == 0
        assert failure.stage == "replay"
        assert (
            failure.code
            == {
                "missing_args": "tool_recording_incomplete",
                "unconsumed": "tool_calls_unconsumed",
                "caught_mismatch": "tool_cache_miss",
            }[scenario]
        )


def _run_tool_fixture(source: TraceSource, run):
    delta = build_delta_fn(
        loaded_runner=LoadedRunner(callable_=run, kind="sync", reference="fixture"),
        scorer=StubScorer(score_fn=lambda _: 0.5),
        change=ChangeConfig(system_prompt="x"),
        replay_timeout_seconds=10.0,
    )
    floor = TrustFloor()
    policy = DecisionPolicy()
    return run_pipeline(
        source,
        delta_fn=delta,
        floor=floor,
        policy=policy,
        runtime=replace(
            _default_runtime(floor=floor, policy=policy), experiment_shape="regression_check"
        ),
        methodology=_default_methodology(),
        cache_summary=_default_cache_summary(),
    )
