"""Regression controls for the two synthetic verdict reversals (W21, W22)."""

import sys
from dataclasses import replace

import pytest
from whatifd_datadog import DatadogTraceSource
from whatifd_phoenix import PhoenixTraceSource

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


def _tagged_phoenix(monkeypatch, *, first_tags=None, missing=0):
    def spans():
        for i in range(101):
            attributes = {"input.value": "question", "tags": ["retail" if i < 100 else "Retail"]}
            if i >= missing:
                attributes["output.value"] = "correct"
            yield {
                "context": {"trace_id": str(i), "span_id": "root"},
                "attributes": attributes,
                **(first_tags if i == 0 and first_tags else {}),
            }

    monkeypatch.setattr(sys.modules[__name__], "fixture_spans", spans, raising=False)
    return build_trace_source(
        SourceConfig(adapter="phoenix", spans_provider=f"python:{__name__}:fixture_spans")
    )


def test_phoenix_exact_root_tag_selects_losses_and_keeps_unusable_rows(monkeypatch):
    report, scored = _evaluate(_tagged_phoenix(monkeypatch), tag="tag:retail")
    assert set(scored) == {str(i) for i in range(100)}
    assert report.verdict_state == "dont_ship"
    assert report.cohort_results[0].regressed_count == 20
    report, scored = _evaluate(_tagged_phoenix(monkeypatch, missing=20), tag="tag:retail")
    assert report.verdict_state == "inconclusive"
    assert report.cohort_results[0].selected == 100
    assert len(scored) == 80
    assert len(report.failures) == 20
    report, scored = _evaluate(_tagged_phoenix(monkeypatch), tag="tag:ret")
    assert not scored and not report.cohort_results
    assert report.verdict_state == "inconclusive"


@pytest.mark.parametrize(
    "invalid",
    ["private-tag", ["private-tag", 1], [" retail"], [""], {"private-tag": True}, ["conflict"]],
)
def test_phoenix_invalid_or_conflicting_tag_alias_stops_selection(monkeypatch, invalid):
    report, scored = _evaluate(
        _tagged_phoenix(monkeypatch, first_tags={"tags": invalid}), tag="tag:retail"
    )
    assert not scored
    assert report.verdict_state == "inconclusive"
    (failure,) = report.failures
    assert failure.code == "source_snapshot_unavailable"
    assert failure.details["reason"] == "phoenix_tags"
    assert "private-tag" not in repr(failure)


@pytest.mark.parametrize("ambiguous", [False, True])
def test_unresolved_root_blocks_only_tagged_selection(ambiguous):
    def spans():
        for i in range(100):
            row = {
                "context.trace_id": str(i),
                "context.span_id": "root",
                "attributes.tags": ["retail"],
                "input.value": "question",
                "output.value": "correct",
            }
            if i >= 20:
                yield row
            elif ambiguous:
                yield row
                yield {**row, "context.span_id": "another"}
            else:
                yield {**row, "parent_id": "missing"}

    source = PhoenixTraceSource(spans, lambda _: "baseline")
    filtered, scored = _evaluate(source, tag="tag:retail")
    assert filtered.verdict_state == "inconclusive"
    assert not scored
    (failure,) = filtered.failures
    assert failure.details["reason"] == "root_tags_unavailable"
    unfiltered, scored = _evaluate(source)
    assert unfiltered.verdict_state == "inconclusive"
    assert unfiltered.cohort_results[0].selected == 100
    assert len(scored) == 80
    assert len(unfiltered.failures) == 20
