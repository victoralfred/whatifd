"""Regression controls for the two synthetic verdict reversals (W21, W22)."""

import sys
from dataclasses import replace

import pytest
from whatifd_datadog import DatadogTraceSource

from whatifd.adapters.factory import build_trace_source
from whatifd.config import CohortSelectionConfig, SelectionConfig, SourceConfig
from whatifd.pipeline import run_pipeline
from whatifd.types.policy import DecisionPolicy, TrustFloor

from ._fixtures import _default_cache_summary, _default_methodology, _default_runtime


def _evaluate(source, *, tag=None):
    floor, policy = TrustFloor(), DecisionPolicy()
    scored = {}

    def delta(trace):
        original = trace.original_response.unwrap(reason="check paired baseline")
        scored[trace.trace_id] = original
        candidate = "wrong" if int(trace.trace_id) < 20 else "correct"
        return float(candidate == "correct") - float(original == "correct")

    report = run_pipeline(
        source,
        delta_fn=delta,
        floor=floor,
        policy=policy,
        runtime=replace(
            _default_runtime(floor=floor, policy=policy), experiment_shape="regression_check"
        ),
        methodology=_default_methodology(),
        cache_summary=_default_cache_summary(),
        selection=SelectionConfig(baseline_cohort=CohortSelectionConfig(limit=100, filter=tag)),
    )
    return report, scored


def _assert_regressions(source):
    report, scored = _evaluate(source)
    assert report.verdict_state == "dont_ship"
    assert scored == {str(i): "correct" for i in range(100)}
    (baseline,) = report.cohort_results
    assert (baseline.selected, baseline.scored, baseline.regressed_count) == (100, 100, 20)


@pytest.mark.parametrize("child_first", [False, True])
def test_datadog_nested_workflow_does_not_replace_original(child_first):
    def spans():
        for i in range(100):
            root = dict(
                trace_id=str(i),
                span_id="root",
                span_kind="agent",
                input={"value": "question"},
                output={"value": "correct"},
            )
            if i < 20:
                child = dict(
                    root,
                    span_id="child",
                    parent_id="root",
                    span_kind="workflow",
                    output={"value": "wrong"},
                )
                yield from ([child, root] if child_first else [root, child])
            else:
                yield root

    _assert_regressions(DatadogTraceSource(spans, lambda _: "baseline"))


def test_datadog_missing_answers_stay_in_filtered_denominator():
    def spans():
        for i in range(100):
            row = dict(trace_id=str(i), span_id="root", tags=["retail"], input="question")
            if i >= 20:
                row["output"] = "correct"
            yield row

    source = DatadogTraceSource(spans, lambda _: "baseline")
    report, scored = _evaluate(source, tag="tag:retail")
    assert report.verdict_state == "inconclusive"
    (baseline,) = report.cohort_results
    assert (baseline.selected, baseline.replayed, baseline.scored) == (100, 80, 80)
    assert set(scored) == {str(i) for i in range(20, 100)}
    assert len(report.failures) == 20
    assert {failure.code for failure in report.failures} == {"trace_invalid"}
    assert {failure.details["reason"] for failure in report.failures} == {"root_content_missing"}


def test_datadog_ambiguous_last_trace_stops_replay_of_earlier_traces():
    def spans():
        for i in range(100):
            yield dict(trace_id=str(i), span_id="root", input="question", output="correct")
        yield dict(trace_id="99", span_id="second", input="question", output="private")

    report, scored = _evaluate(DatadogTraceSource(spans, lambda _: "baseline"))
    assert not scored
    assert report.verdict_state == "inconclusive"
    (failure,) = report.failures
    assert failure.code == "source_snapshot_unavailable"
    assert failure.details["reason"] == "datadog_span_tree"
    assert "private" not in repr(failure)


def _phoenix_source(monkeypatch, flag):
    def spans():
        for i in range(100):
            yield {
                "context": {"trace_id": str(i), "span_id": "root"},
                "attributes": {
                    "input.value": "question",
                    "output.value": "correct",
                    "tag.failed": flag if i < 20 else False,
                },
            }

    monkeypatch.setattr(sys.modules[__name__], "fixture_spans", spans, raising=False)
    return build_trace_source(
        SourceConfig(adapter="phoenix", spans_provider=f"python:{__name__}:fixture_spans")
    )


@pytest.mark.parametrize("flag", [False, "false", " FALSE "])
def test_phoenix_false_flag_keeps_losses_in_baseline(monkeypatch, flag):
    _assert_regressions(_phoenix_source(monkeypatch, flag))


@pytest.mark.parametrize("flag", [0, 1, "private-invalid-flag"])
def test_phoenix_ambiguous_flag_stops_selection_before_replay(monkeypatch, flag):
    report, scored = _evaluate(_phoenix_source(monkeypatch, flag))
    assert report.verdict_state == "inconclusive"
    assert not scored
    (failure,) = report.failures
    assert failure.code == "source_snapshot_unavailable"
    assert failure.details["reason"] == "phoenix_failure_flag"
    assert "private-invalid-flag" not in repr(failure)
