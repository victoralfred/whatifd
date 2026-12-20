"""Verify that fork artifacts keep diagnostics and access provenance separate."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest
from whatifd_inspect_ai import InspectAIScorer
from whatifd_phoenix import PhoenixTraceSource

from whatifd.adapters.protocols import TraceSkipReason, TraceSourceError
from whatifd.adapters.stub import StubTraceSource, StubTraceSpec
from whatifd.contract import (
    ReplayConfig,
    ReplayOutput,
    ScoreCase,
    ToolCache,
    TraceInput,
    TraceOutput,
)
from whatifd.pipeline import run_pipeline
from whatifd.render.markdown import render_full_report
from whatifd.replay.kernel import replay_one_trace
from whatifd.replay.result import ReplaySuccess
from whatifd.serialization import encode_report_v01
from whatifd.types.policy import DecisionPolicy, TrustFloor
from whatifd.types.sensitive import Sensitive, _audit_log

from ._fixtures import _default_cache_summary, _default_methodology, _default_runtime


def _run(spec: StubTraceSpec, delta_fn):
    floor = TrustFloor()
    policy = DecisionPolicy()
    return run_pipeline(
        StubTraceSource([spec]),
        delta_fn=delta_fn,
        floor=floor,
        policy=policy,
        runtime=_default_runtime(floor=floor, policy=policy),
        methodology=_default_methodology(),
        cache_summary=_default_cache_summary(),
    )


def test_fork_report_does_not_expose_exception_messages_or_source_ids() -> None:
    secret = "PRIVATE_PAYLOAD_FIXTURE"

    def failed(trace):
        raise RuntimeError(secret + trace.trace_id)

    report = _run(StubTraceSpec(secret + "_ID", secret, secret, cohort="baseline"), failed)
    encoded = encode_report_v01(report).decode()
    assert secret not in encoded
    assert secret not in render_full_report(report)
    (failure,) = report.failures
    assert failure.trace_id == "trace-1"
    assert failure.details["exc_type"] == "RuntimeError"
    assert failure.details["reason"] == "evaluation_failed"
    assert report.runtime.sensitive_unwraps


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("root_content_missing", "root_content_missing"),
        (TraceSkipReason.ROOT_CONTENT_MISSING, "root_content_missing"),
        ("PRIVATE_CUSTOM_ADAPTER_REASON", "source_marked_unusable"),
    ],
)
def test_source_skip_reason_keeps_registered_strings_and_redacts_extensions(
    reason: str, expected: str
) -> None:
    def replay(_trace):
        pytest.fail("a structurally unusable trace reached replay")

    report = _run(
        StubTraceSpec("sample", "fixture", "original", cohort="baseline", skip_reason=reason),
        replay,
    )
    [failure] = report.failures
    assert failure.details["reason"] == expected
    assert "PRIVATE_CUSTOM_ADAPTER_REASON" not in encode_report_v01(report).decode()


def test_missing_phoenix_output_is_reported_without_replaying() -> None:
    source = PhoenixTraceSource(
        spans_provider=lambda: [
            {
                "context.trace_id": "PRIVATE_PHOENIX_ID",
                "context.span_id": "root",
                "span_kind": "AGENT",
                "attributes.input.value": "PRIVATE_PHOENIX_INPUT",
            }
        ],
        cohort_classifier=lambda _: "baseline",
    )
    floor = TrustFloor()
    policy = DecisionPolicy()

    def replay(_trace):
        pytest.fail("replay started despite missing export content")

    report = run_pipeline(
        source,
        delta_fn=replay,
        floor=floor,
        policy=policy,
        runtime=_default_runtime(floor=floor, policy=policy),
        methodology=_default_methodology(),
        cache_summary=_default_cache_summary(),
    )
    [failure] = report.failures
    assert failure.code == "trace_invalid"
    assert failure.details["reason"] == "root_content_missing"
    assert "PRIVATE_PHOENIX" not in encode_report_v01(report).decode()


def test_provider_snapshot_error_has_a_blocking_finding_and_fix_suggestion() -> None:
    def traces():
        yield StubTraceSpec("sample", "fixture", "original", cohort="baseline").to_raw_trace()
        try:
            raise RuntimeError("PRIVATE_PROVIDER_BODY")
        except RuntimeError as err:
            raise TraceSourceError(TraceSourceError.Reason.RATE_LIMITED, http_status=429) from err

    def replay(_trace):
        pytest.fail("replay started from a partial snapshot")

    floor = TrustFloor()
    policy = DecisionPolicy()
    report = run_pipeline(
        SimpleNamespace(iter_traces=traces),
        delta_fn=replay,
        floor=floor,
        policy=policy,
        runtime=_default_runtime(floor=floor, policy=policy),
        methodology=_default_methodology(),
        cache_summary=_default_cache_summary(),
    )
    [failure] = report.failures
    assert report.verdict_state == "inconclusive"
    assert failure.code == "source_snapshot_unavailable"
    assert failure.details == {"reason": "rate_limited", "http_status": 429}
    markdown = render_full_report(report)
    assert "Retry after the provider's rate-limit window" in markdown
    assert "Verify the next export is complete" in markdown
    assert "PRIVATE_PROVIDER_BODY" not in markdown
    assert "PRIVATE_PROVIDER_BODY" not in encode_report_v01(report).decode()


def test_overlapping_runs_keep_separate_access_records() -> None:
    barrier = Barrier(2)
    before = len(_audit_log)

    def run(classification):
        def replay_worker(trace_input, config, tool_cache):
            barrier.wait(timeout=5)
            Sensitive("value", classification).unwrap(
                reason="PRIVATE_ACCESS_REASON",
                location="PRIVATE_ACCESS_LOCATION",
            )
            return ReplayOutput(text="synthetic result")

        def score(trace):
            result = replay_one_trace(
                trace_id=trace.trace_id,
                cohort=trace.cohort,
                trace_input=TraceInput(user_message="fixture"),
                config=ReplayConfig(),
                tool_cache=ToolCache(),
                runner=replay_worker,
                timeout_seconds=6,
            )
            assert isinstance(result, ReplaySuccess)
            return 0.0

        return _run(StubTraceSpec("id", "prompt", "output", cohort="baseline"), score)

    with ThreadPoolExecutor(2) as executor:
        left, right = executor.map(run, ["user_input", "judge_rationale"])
    for report, expected in [(left, "user_input"), (right, "judge_rationale")]:
        (custom,) = [
            x for x in report.runtime.sensitive_unwraps if x.reason == "custom_sensitive_access"
        ]
        assert custom.classification == expected
        assert b"PRIVATE_ACCESS" not in encode_report_v01(report)
    assert len(_audit_log) == before


def test_adapter_debug_logs_emit_labels_instead_of_payloads(caplog) -> None:
    caplog.set_level("DEBUG")
    secret = "PRIVATE_LOG_FIXTURE"
    source = PhoenixTraceSource(
        spans_provider=lambda: [
            {"input.value": secret, "output.value": secret, "metadata": secret}
        ],
        cohort_classifier=lambda _: "baseline",
    )
    with pytest.raises(TraceSourceError) as caught:
        list(source.iter_traces())
    assert secret not in str(caught.value)

    def failed(case):
        raise RuntimeError(secret)

    case = ScoreCase(
        trace_id=secret,
        cohort="baseline",
        input=TraceInput(user_message=secret),
        original_output=TraceOutput(text=secret),
        replayed_output=ReplayOutput(text=secret),
    )
    for callback in (failed, lambda _: SimpleNamespace(value=secret, explanation=None)):
        scorer = InspectAIScorer(
            score_fn=callback,
            judge_provider="fixture",
            judge_model_id="fixture",
            rubric_id="fixture",
            rubric_text="fixture",
        )
        assert scorer.score(case).score is None
    assert "score callback failed" in caplog.text
    assert "did not contain a numeric result" in caplog.text
    assert secret not in caplog.text
