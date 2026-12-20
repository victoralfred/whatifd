from dataclasses import replace

import pytest

from whatifd.adapters.stub import StubTraceSource, StubTraceSpec
from whatifd.config import CohortSelectionConfig, SelectionConfig
from whatifd.pipeline import run_pipeline
from whatifd.types.policy import DecisionPolicy, TrustFloor

from ._fixtures import _default_cache_summary, _default_methodology, _default_runtime


@pytest.mark.parametrize("duplicate_id", [True, False])
def test_one_source_unit_cannot_fill_the_floor(duplicate_id: bool) -> None:
    specs = [
        StubTraceSpec(
            "same" if duplicate_id else f"turn-{i}",
            "prompt",
            "original",
            cohort="baseline",
            cluster_key=None if duplicate_id else "one-session",
        )
        for i in range(80)
    ]
    report, calls = _run_baseline(specs)
    assert report.verdict_state == "inconclusive"
    assert report.cohort_results[0].selected == len(calls) == 1


def _run_baseline(specs: list[StubTraceSpec], selection: SelectionConfig | None = None):
    floor = TrustFloor()
    policy = DecisionPolicy()
    calls = []

    def delta(trace):
        calls.append(trace.trace_id)
        return 0.0

    report = run_pipeline(
        StubTraceSource(specs=specs),
        delta_fn=delta,
        floor=floor,
        policy=policy,
        runtime=replace(
            _default_runtime(floor=floor, policy=policy), experiment_shape="regression_check"
        ),
        methodology=_default_methodology(),
        cache_summary=_default_cache_summary(),
        selection=selection,
    )
    return report, calls


def test_deduplicates_before_cohort_limits() -> None:
    repeated = StubTraceSpec("first", "prompt", "original", cohort="baseline")
    second = StubTraceSpec("second", "prompt", "original", cohort="baseline")
    selection = SelectionConfig(baseline_cohort=CohortSelectionConfig(limit=2))
    report, calls = _run_baseline([repeated] * 40 + [second], selection)
    assert calls == ["first", "second"]
    (finding,) = [f for f in report.decision_findings if f.code == "source_identity_accounting"]
    assert finding.details["duplicates"] == 39
    assert finding.details["eligible_units"] == 2


def test_conflicting_payloads_for_one_id_stop_replay() -> None:
    specs = [
        StubTraceSpec("same", "prompt", "first", cohort="baseline"),
        StubTraceSpec("same", "prompt", "different", cohort="baseline"),
    ]
    report, calls = _run_baseline(specs)
    assert not calls
    assert report.verdict_state == "inconclusive"
    (failure,) = report.failures
    assert failure.code == "trace_identity_conflict"
    assert failure.details["conflicting_ids"] == 1


@pytest.mark.parametrize("mixed", [False, True])
def test_unidentified_clusters_fail_closed(mixed: bool) -> None:
    selection = SelectionConfig(
        baseline_cohort=CohortSelectionConfig(limit=10),
        require_cluster_key=not mixed,
    )
    specs = [
        StubTraceSpec(
            "known",
            "prompt",
            "original",
            cohort="baseline",
            cluster_key="session" if mixed else None,
        ),
        StubTraceSpec("unknown", "prompt", "original", cohort="baseline"),
    ]
    report, calls = _run_baseline(specs, selection)
    assert not calls
    assert report.verdict_state == "inconclusive"
    assert {failure.code for failure in report.failures} == {"cluster_identity_missing"}
