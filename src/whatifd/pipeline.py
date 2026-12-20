"""Programmatic integration entry point — Phase 9A.1.

`run_pipeline(trace_source, *, delta_fn, floor, policy, runtime,
methodology, cache_summary) -> ReportV01` stitches the adapter →
cohort aggregation → verdict → projection path end-to-end.

## Phase 9A.1 scope and shortcuts

This sub-phase establishes the architectural plumbing. Two
deliberate shortcuts that follow-up sub-phases close:

- **Per-trace deltas come from a caller-supplied `delta_fn`**, not
  from running a real `Scorer` over (original, replayed) pairs.
  The stub's faithfulness is fixture-driven and the integration
  test controls the delta function. Phase 9A.2+ wires real paired
  scoring through the stub's `Scorer` once a Runner is available
  in scope.
- **CI bounds use empirical 5th/95th percentiles of the deltas**,
  not stratified bootstrap. Adequate for cardinal-#2 floor-passing
  Ship/Don't-Ship verdicts in tests; Phase 9A.3 (determinism) +
  the broader stats layer replace this with proper bootstrap.

Both shortcuts are documented at the call sites; the function
signature is the stable contract.

## What this function does NOT do

- Read the cache. The cache subsystem is exercised by
  `whatifd.cache` unit tests; integration tests pass a pre-built
  `CacheSummary`.
- Build the manifest. Manifest construction (timestamps, env
  fingerprint, sensitive-unwrap drain) is the CLI's responsibility;
  integration tests pass a pre-built `RunManifest`.
- Run a real two-affirmation. Tests construct fixtures directly;
  the CLI surface enforces cardinal #7.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace

from whatifd.adapters.protocols import RawTrace, TraceSource
from whatifd.cache.summary import CacheSummary
from whatifd.config import SelectionConfig
from whatifd.decision.failure_codes import make_failure_record
from whatifd.decision.finding_codes import make_decision_finding
from whatifd.decision.floor import compute_cohort_floor_failures
from whatifd.decision.verdict import compute_verdict
from whatifd.replay.closure_errors import _ReplayStageError, _ScorerStructuralError
from whatifd.report.models_v01 import ReportV01
from whatifd.report.projection import project_to_report_v01
from whatifd.selection import SelectionScanLimitError, select_traces
from whatifd.statistical import (
    BOOTSTRAP_CI_LEVEL,
    BOOTSTRAP_RESAMPLES,
    BOOTSTRAP_SEED,
    paired_percentile_bootstrap,
    to_decimal_string,
)
from whatifd.types.cohort import CIUnavailableReason, CohortResult
from whatifd.types.failure import FailureRecord
from whatifd.types.finding import DecisionFinding
from whatifd.types.manifest import RunManifest
from whatifd.types.policy import DecisionPolicy, TrustFloor
from whatifd.types.primitives import DecimalString
from whatifd.types.statistical import MethodologyDisclosure
from whatifd.types.verdict import Inconclusive

# Phase E.2 statistical-layer constants (BOOTSTRAP_SEED,
# BOOTSTRAP_RESAMPLES, BOOTSTRAP_CI_LEVEL) live in
# `whatifd.statistical` and are imported above. The canonical
# source of truth is that module — both `whatifd.pipeline` and
# `whatifd.cli` import directly from it. There are no aliases or
# re-exports here.


@dataclass(frozen=True, slots=True)
class _CohortBuckets:
    """Per-cohort accumulator. Internal."""

    name: str
    selected: int
    deltas: tuple[float, ...]


def run_pipeline(
    trace_source: TraceSource,
    *,
    delta_fn: Callable[[RawTrace], float],
    floor: TrustFloor,
    policy: DecisionPolicy,
    runtime: RunManifest,
    methodology: MethodologyDisclosure,
    cache_summary: CacheSummary,
    selection: SelectionConfig | None = None,
) -> ReportV01:
    """Drive the pipeline end-to-end and return a `ReportV01`.

    `delta_fn` returns candidate minus original on a shared [0, 1]
    score scale. `selection=None` accepts an already selected source;
    the CLI always passes the configured selection.
    """
    selection_findings: list[DecisionFinding] = []
    if selection is None:
        raw_traces = list(trace_source.iter_traces())
    else:
        runtime = replace(runtime, selection_seed=selection.seed)
        try:
            raw_traces, selection_findings = select_traces(trace_source.iter_traces(), selection)
        except SelectionScanLimitError as exc:
            failure = make_failure_record(
                "selection_scan_limit_exceeded",
                id="selection-scan-limit",
                message=str(exc),
                details={"limit": exc.limit},
            )
            finding = make_decision_finding(
                failure.code,
                message=f"{exc} Selection stopped before replay.",
                details=failure.details,
                derived_from_failures=[failure.id],
            )
            return project_to_report_v01(
                Inconclusive(cohort_results=[], findings=[finding], blocking_findings=[finding]),
                failures=[failure],
                cache_summary=cache_summary,
                methodology=methodology,
                runtime=runtime,
            )

    buckets, delta_failures = _bucket_by_cohort(
        raw_traces, delta_fn=delta_fn, scorer_id=methodology.judge.scorer
    )
    cohort_results = tuple(
        _cohort_result_from_bucket(b, policy=policy, floor=floor) for b in buckets
    )
    # Phase C: experiment_shape comes from the manifest (Phase A added
    # it to RunManifest). compute_verdict branches its guard sequence
    # and required-cohorts list on the shape — failure_rescue uses the
    # full v0.1 guard chain; regression_check skips the failure-cohort
    # guards and requires only the baseline cohort at the floor.
    verdict = compute_verdict(
        cohort_results,
        floor,
        policy,
        experiment_shape=runtime.experiment_shape,
    )
    if selection_findings:
        verdict = replace(verdict, findings=[*verdict.findings, *selection_findings])
    return project_to_report_v01(
        verdict,
        failures=delta_failures,
        cache_summary=cache_summary,
        methodology=methodology,
        runtime=runtime,
    )


def _bucket_by_cohort(
    traces: Iterable[RawTrace],
    *,
    delta_fn: Callable[[RawTrace], float],
    scorer_id: str,
) -> tuple[tuple[_CohortBuckets, ...], list[FailureRecord]]:
    """Group traces by `cohort` field and compute the per-trace
    delta for each. Skipped traces (`skip_reason is not None`) are
    counted toward `selected` but excluded from `deltas`.

    `delta_fn` exceptions are captured as `FailureRecord`s
    (cardinal #1 — failure-as-data, not pipeline crash). The
    affected trace contributes to `selected` but not to `deltas`,
    matching the skip-reason path. Phase 9A.4 extends this pattern
    to cover the full `FAILURE_CODE_REGISTRY`.
    """
    selected_counts: dict[str, int] = {}
    deltas_by_cohort: dict[str, list[float]] = {}
    failures: list[FailureRecord] = []
    for rt in traces:
        selected_counts[rt.cohort] = selected_counts.get(rt.cohort, 0) + 1
        bucket_deltas = deltas_by_cohort.setdefault(rt.cohort, [])
        if rt.skip_reason is not None:
            continue
        try:
            delta = delta_fn(rt)
            if (
                not isinstance(delta, (int, float))
                or isinstance(delta, bool)
                or not -1 <= delta <= 1
            ):
                raise _ScorerStructuralError(
                    message="Expected a finite paired score delta in [-1, 1]."
                )
            bucket_deltas.append(delta)
        except Exception as exc:  # boundary catch; structured into FailureRecord per cardinal #1
            code = "scorer_unavailable"
            details: dict[str, str] = {
                "provider": scorer_id,
                "reason": str(exc),
                "exc_type": type(exc).__name__,
            }
            if isinstance(exc, _ReplayStageError):
                details["replay_code"] = exc.replay_code
            elif isinstance(exc, _ScorerStructuralError):
                code = "scorer_invalid_output"
                if exc.rationale_classification is not None:
                    details["rationale_classification"] = exc.rationale_classification
            failures.append(
                make_failure_record(
                    code,
                    id=f"delta-fn-{rt.trace_id}",
                    message=f"delta_fn raised: {exc}",
                    trace_id=rt.trace_id,
                    details=details,
                )
            )
    buckets = tuple(
        _CohortBuckets(
            name=name,
            selected=selected_counts[name],
            deltas=tuple(deltas_by_cohort.get(name, [])),
        )
        for name in sorted(selected_counts)
    )
    return buckets, failures


def _cohort_result_from_bucket(
    bucket: _CohortBuckets,
    *,
    policy: DecisionPolicy,
    floor: TrustFloor,
) -> CohortResult:
    """Build a `CohortResult` from a per-cohort bucket. Counts
    improved / unchanged / regressed per `practical_delta_epsilon`;
    median + percentile CI from the deltas; floor failures from
    `compute_cohort_floor_failures`. Constructs the result exactly
    once — floor evaluation uses a lightweight `_FloorProbe`
    namespace so we don't materialize a discarded `CohortResult`
    just to compute the failure list."""
    eps = policy.practical_delta_epsilon
    improved = sum(1 for d in bucket.deltas if d > eps)
    regressed = sum(1 for d in bucket.deltas if d < -eps)
    unchanged = len(bucket.deltas) - improved - regressed
    scored = len(bucket.deltas)
    replayed = scored  # 9A.1 shortcut: stub treats every selected trace as replayed

    median: DecimalString | None = None
    ci_lower: DecimalString | None = None
    ci_upper: DecimalString | None = None
    ci_computable = False
    ci_unavailable_reason: CIUnavailableReason | None = "sample_too_small"
    if scored >= floor.min_scored_per_required_cohort:
        # Phase E.2: paired-percentile bootstrap (Phase E.1's algorithm
        # in `whatifd.statistical`) replaces the v0.1 empirical-quantile
        # shortcut. The bootstrap respects the per-trace delta as the
        # paired unit of analysis (cardinal #10) and produces a real
        # CI rather than a degenerate single-point empirical estimate.
        bootstrap_result = paired_percentile_bootstrap(
            bucket.deltas,
            resamples=BOOTSTRAP_RESAMPLES,
            ci_level=BOOTSTRAP_CI_LEVEL,
            seed=BOOTSTRAP_SEED,
        )
        median = to_decimal_string(bootstrap_result.median)
        ci_lower = to_decimal_string(bootstrap_result.ci_lower)
        ci_upper = to_decimal_string(bootstrap_result.ci_upper)
        ci_computable = True
        ci_unavailable_reason = None

    # Build a probe with just the fields `compute_cohort_floor_failures`
    # reads (selected, replayed, scored, replay-validity ratio is
    # derived from selected+replayed). A lightweight CohortResult is
    # the cleanest probe: typed, frozen, and the floor function's
    # signature already takes one. No discarded second instance —
    # this is the same object pattern used elsewhere in the codebase
    # for floor-then-finalize flows.
    probe = CohortResult(
        name=bucket.name,
        selected=bucket.selected,
        replayed=replayed,
        scored=scored,
        ci_computable=ci_computable,
        ci_unavailable_reason=ci_unavailable_reason,
        median_delta=median,
        ci_lower=ci_lower,
        ci_upper=ci_upper,
        floor_passed=True,  # provisional; corrected below
        floor_failures=[],
        improved_count=improved,
        unchanged_count=unchanged,
        regressed_count=regressed,
    )
    floor_failures = compute_cohort_floor_failures(probe, floor)
    if not floor_failures:
        # Probe already satisfies the floor; return as-is to avoid
        # an unnecessary copy.
        return probe
    # Floor failed — replace with the corrected `floor_passed` /
    # `floor_failures` state. Cardinal #2: this is the structural
    # signal compute_verdict consumes.
    return CohortResult(
        name=probe.name,
        selected=probe.selected,
        replayed=probe.replayed,
        scored=probe.scored,
        ci_computable=probe.ci_computable,
        ci_unavailable_reason=probe.ci_unavailable_reason,
        median_delta=probe.median_delta,
        ci_lower=probe.ci_lower,
        ci_upper=probe.ci_upper,
        floor_passed=False,
        floor_failures=floor_failures,
        improved_count=probe.improved_count,
        unchanged_count=probe.unchanged_count,
        regressed_count=probe.regressed_count,
        ci_meaningful=probe.ci_meaningful,
    )


__all__ = ["run_pipeline"]
