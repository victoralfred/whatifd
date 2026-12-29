"""Regression cases for audit findings W03 and W04."""

from dataclasses import replace

import pytest

from whatifd.adapters.protocols import RawTrace
from whatifd.adapters.stub import StubTraceSource, StubTraceSpec
from whatifd.pipeline import run_pipeline
from whatifd.report.models_v01 import ReportV01
from whatifd.types.policy import DecisionPolicy, TrustFloor

from ._fixtures import _default_cache_summary, _default_methodology, _default_runtime


def _run_baseline(
    deltas: list[float], *, missing: int = 0, policy: DecisionPolicy | None = None
) -> ReportV01:
    policy = policy or DecisionPolicy()
    specs = [
        StubTraceSpec(str(i), "fixture", "original", cohort="baseline") for i in range(len(deltas))
    ]
    specs.extend(
        StubTraceSpec(f"missing-{i}", "", "", cohort="baseline", skip_reason="unusable")
        for i in range(missing)
    )
    floor = TrustFloor()
    runtime = replace(
        _default_runtime(floor=floor, policy=policy), experiment_shape="regression_check"
    )
    return run_pipeline(
        StubTraceSource(specs=specs),
        delta_fn=lambda trace: deltas[int(trace.trace_id)],
        floor=floor,
        policy=policy,
        runtime=runtime,
        methodology=_default_methodology(),
        cache_summary=_default_cache_summary(),
    )


@pytest.mark.parametrize("deltas", [[0.0] * 5, [-1.0] + [0.0] * 9])
def test_point_estimates_and_degenerate_median_ci_cannot_ship(deltas: list[float]) -> None:
    report = _run_baseline(deltas)
    assert report.verdict_state != "ship"


def test_max_ci_width_applies_to_the_reported_median_interval() -> None:
    report = _run_baseline([0.0, 0.3] * 50, policy=DecisionPolicy(max_ci_width=0.01))
    assert report.verdict_state == "dont_ship"
    assert not report.cohort_results[0].ci_meaningful
    assert any(f.code == "median_ci_too_wide" for f in report.decision_findings)


def test_width_includes_a_small_negative_lower_bound() -> None:
    report = _run_baseline([-1e-40, 0.01] * 50, policy=DecisionPolicy(max_ci_width=0.01))
    assert report.verdict_state == "dont_ship"
    assert not report.cohort_results[0].ci_meaningful


def test_skipped_rows_cannot_make_a_biased_complete_case_sample_ship() -> None:
    report = _run_baseline([0.0] * 10, missing=10)
    assert report.verdict_state == "inconclusive"
    cohort = report.cohort_results[0]
    assert (cohort.selected, cohort.replayed, cohort.scored) == (20, 10, 10)
    assert len(report.failures) == 10
    assert {failure.code for failure in report.failures} == {"trace_invalid"}
    regression = next(
        finding
        for finding in report.decision_findings
        if finding.code == "endpoint_rate_bound" and finding.details["endpoint"] == "regression"
    )
    assert regression.details["worst_case_rate"] == "0.500000"
    assert regression.details["meets_threshold"] is False


def test_default_baseline_needs_72_clean_pairs_to_clear_both_bounds() -> None:
    # Bonferroni alpha is .025 per endpoint. For zero events the upper
    # limit is 1 - alpha ** (1 / n), which first clears .05 at n=72.
    underpowered = _run_baseline([0.0] * 71)
    clean = _run_baseline([-0.05, 0.05] * 36)
    assert underpowered.verdict_state == "inconclusive"
    assert clean.verdict_state == "ship"
    assert clean.cohort_results[0].unchanged_count == 72


def test_a_severe_loss_can_block_when_the_regular_regression_bound_passes() -> None:
    report = _run_baseline([-0.5] + [0.0] * 71)
    bounds = {
        f.details["endpoint"]: f
        for f in report.decision_findings
        if f.code == "endpoint_rate_bound"
    }
    assert bounds["regression"].details["meets_threshold"] is True
    assert bounds["severe regression"].details["events"] == 1
    assert bounds["severe regression"].details["meets_threshold"] is False
    assert report.verdict_state == "inconclusive"


def test_adverse_missingness_matters_even_below_the_missingness_ceiling() -> None:
    report = _run_baseline([0.0] * 71, missing=1)
    codes = {f.code for f in report.decision_findings}
    assert "endpoint_missingness_above_limit" not in codes
    assert "endpoint_bound_not_met" in codes
    assert report.verdict_state == "inconclusive"


def test_failure_rescue_at_the_observed_threshold_needs_more_evidence() -> None:
    specs = [
        StubTraceSpec(f"{cohort}-{i}", "fixture", "original", cohort=cohort)
        for cohort, size in (("failure", 10), ("baseline", 80))
        for i in range(size)
    ]
    floor = TrustFloor()
    policy = DecisionPolicy()

    def delta(trace: RawTrace) -> float:
        index = int(trace.trace_id.rsplit("-", 1)[1])
        return 0.30 if trace.cohort == "failure" and index < 5 else 0.0

    report = run_pipeline(
        StubTraceSource(specs=specs),
        delta_fn=delta,
        floor=floor,
        policy=policy,
        runtime=_default_runtime(floor=floor, policy=policy),
        methodology=_default_methodology(),
        cache_summary=_default_cache_summary(),
    )
    improvement = next(
        f
        for f in report.decision_findings
        if f.code == "endpoint_rate_bound" and f.details["endpoint"] == "improvement"
    )
    assert improvement.details["side"] == "lower"
    assert improvement.details["worst_case_rate"] == "0.500000"
    assert improvement.details["meets_threshold"] is False
    assert report.verdict_state == "inconclusive"
