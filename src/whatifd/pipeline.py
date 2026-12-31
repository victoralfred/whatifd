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

from collections import Counter
from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import closing, nullcontext
from dataclasses import dataclass, replace
from decimal import Decimal

from whatifd.adapters.protocols import RawTrace, TraceSkipReason, TraceSource, TraceSourceError
from whatifd.cache.summary import CacheSummary
from whatifd.config import SelectionConfig
from whatifd.deadlines import Deadline, DeadlineExceededError, bind_deadline, call_with_deadline
from whatifd.decision.failure_codes import make_failure_record
from whatifd.decision.finding_codes import make_decision_finding
from whatifd.decision.floor import compute_cohort_floor_failures
from whatifd.decision.guards.endpoint_evidence import (
    SEVERE_DELTA,
    active_endpoints,
    endpoint_count,
    endpoint_labels,
)
from whatifd.decision.verdict import compute_verdict
from whatifd.exec_runner import RunnerCleanupError
from whatifd.execution import ExecutionControl, ExecutionStoppedError, collect_metrics
from whatifd.replay.closure_errors import (
    _ReplayStageError,
    _ScorerStructuralError,
    _ScorerUnavailableError,
    is_paired_delta,
)
from whatifd.report.evidence import EvidenceCapture, Observation, ObservationState
from whatifd.report.models_v01 import ReportV01
from whatifd.report.projection import project_to_report_v01
from whatifd.resources import DEFAULT_MAX_FAILURE_RECORDS, ResourceLimitError
from whatifd.selection import SelectionError, select_traces
from whatifd.statistical import (
    BOOTSTRAP_CI_LEVEL,
    BOOTSTRAP_RESAMPLES,
    BOOTSTRAP_SEED,
    decision_decimal,
    paired_percentile_bootstrap,
)
from whatifd.types.cohort import CIUnavailableReason, CohortResult
from whatifd.types.failure import FailureRecord
from whatifd.types.finding import DecisionFinding
from whatifd.types.manifest import ExperimentShape, RunManifest
from whatifd.types.policy import DecisionPolicy, TrustFloor
from whatifd.types.primitives import DecimalString, JsonPrimitive
from whatifd.types.sensitive import sensitive_unwrap_scope
from whatifd.types.statistical import MethodologyDisclosure, MultiplicityDisclosure
from whatifd.types.verdict import Inconclusive, Verdict

_SAFE_TRACE_SKIP_REASONS = frozenset(reason.value for reason in TraceSkipReason)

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
    replayed: int
    deltas: tuple[float, ...]


@dataclass(frozen=True, slots=True)
class _TraceOutcome:
    state: ObservationState
    delta: float | None = None
    failure: FailureRecord | None = None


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
    ingest_timeout_seconds: float | None = None,
    run_deadline: Deadline | None = None,
    evidence: EvidenceCapture | None = None,
    execution: ExecutionControl | None = None,
    max_failure_records: int = DEFAULT_MAX_FAILURE_RECORDS,
) -> ReportV01:
    """Drive the pipeline end-to-end and return a `ReportV01`.

    `delta_fn` returns candidate minus original on a shared [0, 1]
    score scale. `selection=None` accepts an already selected source;
    the CLI always passes the configured selection.
    """
    runtime = replace(runtime, trust_floor=floor, decision_policy=policy)
    if selection is not None:
        runtime = replace(runtime, selection_seed=selection.seed)
    methodology = _decision_methodology(runtime, methodology)
    ingest_deadline = run_deadline
    if ingest_timeout_seconds is not None:
        ingest_deadline = (
            run_deadline.limit("ingest", ingest_timeout_seconds)
            if run_deadline is not None
            else Deadline.after("ingest", ingest_timeout_seconds)
        )
    metrics = execution.metrics if execution is not None else None
    with sensitive_unwrap_scope(max_records=10_000) as audit, collect_metrics(metrics):
        try:
            report = _run_pipeline(
                trace_source,
                delta_fn=delta_fn,
                runtime=runtime,
                methodology=methodology,
                cache_summary=cache_summary,
                selection=selection,
                ingest_deadline=ingest_deadline,
                run_deadline=run_deadline,
                evidence=evidence,
                execution=execution,
                max_failure_records=max_failure_records,
            )
            if run_deadline is not None:
                run_deadline.remaining()
            if evidence is not None:
                evidence.evaluation_complete = not any(
                    failure.scope == "run" for failure in report.failures
                )
        except DeadlineExceededError as exc:
            report = _blocked_run_report(
                make_failure_record(
                    "execution_deadline_exceeded",
                    id="execution_deadline_exceeded",
                    message=f"The run stopped at the {exc.stage} deadline.",
                    details={"timeout_stage": exc.stage, "timeout_seconds": exc.seconds},
                ),
                runtime=runtime,
                methodology=methodology,
                cache_summary=cache_summary,
            )
        except RunnerCleanupError:
            report = runner_cleanup_failure_report(
                runtime=runtime, methodology=methodology, cache_summary=cache_summary
            )
        except ResourceLimitError as exc:
            report = _blocked_run_report(
                make_failure_record(
                    "execution_resource_limit",
                    id="execution_resource_limit",
                    message=str(exc),
                    details={"resource": exc.resource, "limit": exc.limit},
                ),
                runtime=runtime,
                methodology=methodology,
                cache_summary=cache_summary,
            )
    redaction = report.runtime.redaction
    if audit.dropped:
        redaction = {**redaction, "sensitive_unwrap_log_truncated": True}
        if metrics is not None:
            metrics.add("sensitive_unwraps_dropped", audit.dropped)
    return replace(
        report,
        runtime=replace(report.runtime, sensitive_unwraps=audit.drain(), redaction=redaction),
    )


def runner_cleanup_failure_report(
    *, runtime: RunManifest, methodology: MethodologyDisclosure, cache_summary: CacheSummary
) -> ReportV01:
    return _blocked_run_report(
        make_failure_record(
            "runner_cleanup_failed",
            id="runner_cleanup_failed",
            message="The supervisor could not confirm replay runner teardown.",
        ),
        runtime=runtime,
        methodology=_decision_methodology(runtime, methodology),
        cache_summary=cache_summary,
    )


def _decision_methodology(
    runtime: RunManifest, methodology: MethodologyDisclosure
) -> MethodologyDisclosure:
    endpoints = active_endpoints(runtime.decision_policy, runtime.experiment_shape)
    metrics = {item.metric for item in endpoints}
    epsilon = Decimal(str(runtime.decision_policy.practical_delta_epsilon))
    return replace(
        methodology,
        primary_metric=next(iter(metrics)) if len(metrics) == 1 else methodology.primary_metric,
        primary_endpoints=endpoint_labels(endpoints),
        cohorts=tuple(dict.fromkeys(item.cohort for item in endpoints)),
        multiplicity=MultiplicityDisclosure(
            primary_endpoint_count=endpoint_count(endpoints),
            correction="bonferroni",
            reason="Exact one-sided rate bounds share a 5% error budget across declared endpoints.",
        ),
        effect_size=replace(
            methodology.effect_size,
            practical_delta=DecimalString(format(epsilon, "f")),
            practical_delta_source="policy",
        ),
    )


def _decide(
    buckets: tuple[_CohortBuckets, ...],
    floor: TrustFloor,
    policy: DecisionPolicy,
    shape: ExperimentShape,
) -> Verdict:
    return compute_verdict(
        tuple(_cohort_result_from_bucket(bucket, policy=policy, floor=floor) for bucket in buckets),
        floor,
        policy,
        experiment_shape=shape,
        severe_counts={
            bucket.name: sum(delta <= SEVERE_DELTA for delta in bucket.deltas)
            for bucket in buckets
            if bucket.name == "baseline"
        },
    )


def decide_from_observations(
    observations: tuple[Observation, ...],
    floor: TrustFloor,
    policy: DecisionPolicy,
    shape: ExperimentShape,
) -> Verdict:
    """Reconstruct a verdict from the retained decision inputs without rerunning providers."""
    counts: dict[str, Counter[ObservationState]] = {}
    deltas: dict[str, list[float]] = {}
    for row in observations:
        counts.setdefault(row.cohort, Counter())[row.state] += 1
        if row.delta is not None:
            deltas.setdefault(row.cohort, []).append(row.delta)
    buckets = tuple(
        _CohortBuckets(
            name,
            sum(states.values()),
            states["scored"] + states["score_failed"],
            tuple(deltas.get(name, ())),
        )
        for name, states in sorted(counts.items())
    )
    return _decide(buckets, floor, policy, shape)


def _blocked_run_report(
    failure: FailureRecord,
    *,
    runtime: RunManifest,
    methodology: MethodologyDisclosure,
    cache_summary: CacheSummary,
    finding_message: str | None = None,
) -> ReportV01:
    finding = make_decision_finding(
        failure.code,
        message=finding_message or failure.message,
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


def _run_pipeline(
    trace_source: TraceSource,
    *,
    delta_fn: Callable[[RawTrace], float],
    runtime: RunManifest,
    methodology: MethodologyDisclosure,
    cache_summary: CacheSummary,
    selection: SelectionConfig | None,
    ingest_deadline: Deadline | None,
    run_deadline: Deadline | None,
    evidence: EvidenceCapture | None,
    execution: ExecutionControl | None,
    max_failure_records: int,
) -> ReportV01:
    def select_snapshot() -> tuple[list[RawTrace], list[DecisionFinding]]:
        return select_traces(
            trace_source.iter_traces(),
            selection,
            default_seed=runtime.selection_seed,
            observe_source=evidence.observe_source if evidence is not None else None,
        )

    try:
        with execution.metrics.stage("ingest") if execution is not None else nullcontext():
            if ingest_deadline is None:
                raw_traces, selection_findings = select_snapshot()
            else:
                raw_traces, selection_findings = call_with_deadline(
                    select_snapshot, ingest_deadline
                )
    except (SelectionError, TraceSourceError) as exc:
        details: dict[str, JsonPrimitive]
        if isinstance(exc, TraceSourceError):
            code = "source_snapshot_unavailable"
            message = f"Trace source {exc.reason.value}"
            details = {"reason": exc.reason.name.lower()}
            if type(exc.http_status) is int and 100 <= exc.http_status <= 599:
                details["http_status"] = exc.http_status
            if exc.exception_type is not None:
                details["exception_type"] = _safe_exception_type(exc.exception_type)
        else:
            code, message, details = exc.code, str(exc), exc.details
        failure = make_failure_record(code, id=code, message=message, details=details)
        return _blocked_run_report(
            failure,
            cache_summary=cache_summary,
            methodology=methodology,
            runtime=runtime,
            finding_message=f"{message} Selection stopped before replay.",
        )

    if evidence is not None:
        evidence.finish_selection()
    buckets, delta_failures, accounting = _bucket_by_cohort(
        raw_traces,
        delta_fn=delta_fn,
        scorer_id=methodology.judge.scorer,
        run_deadline=run_deadline,
        observations=evidence.observations if evidence is not None else None,
        execution=execution,
        max_failure_records=max_failure_records,
    )
    with (
        execution.metrics.stage("decision") if execution is not None else nullcontext(),
        bind_deadline(run_deadline) if run_deadline is not None else nullcontext(),
    ):
        verdict = _decide(
            buckets, runtime.trust_floor, runtime.decision_policy, runtime.experiment_shape
        )
    recorded_tools = sum(
        any(span.kind.lower() == "tool" for span in trace.tool_spans) for trace in raw_traces
    )
    recorded_context = sum(trace.replay_context is not None for trace in raw_traces)
    fidelity = make_decision_finding(
        "replay_recording_coverage",
        message=(
            f"{recorded_tools}/{len(raw_traces)} selected traces include recorded tool calls. "
            f"{recorded_context}/{len(raw_traces)} include structured input."
        ),
        details={
            "selected": len(raw_traces),
            "recorded_tool_traces": recorded_tools,
            "structured_input_traces": recorded_context,
        },
    )
    verdict = replace(
        verdict, findings=[*verdict.findings, *selection_findings, *accounting, fidelity]
    )
    clustered = any((trace.cluster_key or "").strip() for trace in raw_traces)
    bootstrap = replace(
        methodology.bootstrap,
        cluster_key="source_cluster_key" if clustered else None,
        assumptions=(
            (
                "One seeded representative per cohort and cluster. Inference assumes independent clusters.",
            )
            if clustered
            else ("No cluster keys supplied. Inference assumes independent trace IDs.",)
        ),
    )
    return project_to_report_v01(
        verdict,
        failures=delta_failures,
        cache_summary=cache_summary,
        methodology=replace(methodology, bootstrap=bootstrap),
        runtime=runtime,
    )


def _bucket_by_cohort(
    traces: Iterable[RawTrace],
    *,
    delta_fn: Callable[[RawTrace], float],
    scorer_id: str,
    run_deadline: Deadline | None = None,
    observations: list[Observation] | None = None,
    execution: ExecutionControl | None = None,
    max_failure_records: int = DEFAULT_MAX_FAILURE_RECORDS,
) -> tuple[tuple[_CohortBuckets, ...], list[FailureRecord], list[DecisionFinding]]:
    """Partition selected traces by outcome before computing counts and deltas."""
    counts_by_cohort: dict[str, Counter[ObservationState]] = {}
    deltas_by_cohort: dict[str, list[float]] = {}
    failure_ids_by_cohort: dict[str, list[str]] = {}
    failures: list[FailureRecord] = []

    def evaluate(item: tuple[int, RawTrace]) -> tuple[int, RawTrace, _TraceOutcome]:
        index, trace = item
        if run_deadline is not None:
            run_deadline.remaining()
        return index, trace, _evaluate_trace(trace, delta_fn, scorer_id, f"trace-{index}")

    def outcomes() -> Generator[tuple[int, RawTrace, _TraceOutcome], None, None]:
        items = enumerate(traces, start=1)
        if execution is None:
            yield from map(evaluate, items)
        else:
            yield from execution.ordered_map(evaluate, items)

    with closing(outcomes()) as evaluated:
        for index, rt, outcome in evaluated:
            if outcome.failure is not None:
                if len(failures) >= max_failure_records:
                    raise ResourceLimitError("failure_records", max_failure_records)
                failures.append(outcome.failure)
                failure_ids_by_cohort.setdefault(rt.cohort, []).append(outcome.failure.id)
            counts_by_cohort.setdefault(rt.cohort, Counter())[outcome.state] += 1
            if outcome.delta is not None:
                deltas_by_cohort.setdefault(rt.cohort, []).append(outcome.delta)
            if observations is not None:
                observations.append(
                    Observation(
                        sequence=index,
                        cohort=rt.cohort,
                        state=outcome.state,
                        delta=outcome.delta,
                        failure_code=outcome.failure.code if outcome.failure is not None else None,
                        recorded_tools=any(span.kind.lower() == "tool" for span in rt.tool_spans),
                        recorded_context=rt.replay_context is not None,
                    )
                )

    buckets = []
    accounting = []
    for name in sorted(counts_by_cohort):
        counts = counts_by_cohort[name]
        selected = sum(counts.values())
        scored = counts["scored"]
        replayed = scored + counts["score_failed"]
        buckets.append(
            _CohortBuckets(
                name,
                selected,
                replayed,
                tuple(deltas_by_cohort.get(name, ())),
            )
        )
        missing = selected - scored
        accounting.append(
            make_decision_finding(
                "cohort_observation_accounting",
                message=(
                    f"{name} scored {scored}/{selected} selected traces. {replayed} replayed, "
                    f"{missing} missing score outcomes."
                ),
                details={
                    "cohort": name,
                    "selected": selected,
                    "replayed": replayed,
                    "scored": scored,
                    "missing": missing,
                    "unusable": counts["unusable"],
                    "replay_failed": counts["replay_failed"],
                    "score_failed": counts["score_failed"],
                    "stage_unknown": counts["stage_unknown"],
                },
                derived_from_failures=failure_ids_by_cohort.get(name, ()),
            )
        )
    return tuple(buckets), failures, accounting


def _evaluate_trace(
    trace: RawTrace,
    delta_fn: Callable[[RawTrace], float],
    scorer_id: str,
    report_trace_id: str,
) -> _TraceOutcome:
    failure_id = f"delta-fn-{report_trace_id}"
    if trace.skip_reason is not None:
        reason = (
            trace.skip_reason
            if trace.skip_reason in _SAFE_TRACE_SKIP_REASONS
            else "source_marked_unusable"
        )
        return _TraceOutcome(
            "unusable",
            failure=make_failure_record(
                "trace_invalid",
                id=failure_id,
                trace_id=report_trace_id,
                message=(
                    "Trace extends beyond the source window. Widen it to include complete spans."
                    if reason == TraceSkipReason.WINDOW_INCOMPLETE
                    else "Trace source marked the selected trace unusable."
                ),
                details={"cohort": trace.cohort, "reason": reason},
            ),
        )
    try:
        delta = delta_fn(trace)
        if not is_paired_delta(delta):
            raise _ScorerStructuralError(message="Expected a finite paired score delta in [-1, 1].")
        return _TraceOutcome("scored", delta=delta)
    except (DeadlineExceededError, ExecutionStoppedError, ResourceLimitError, RunnerCleanupError):
        raise
    except Exception as exc:
        details: dict[str, JsonPrimitive] = {
            "cohort": trace.cohort,
            "exc_type": _safe_exception_type(type(exc).__name__),
        }
        state: ObservationState = "stage_unknown"
        code = "scorer_unavailable"
        message = "Trace evaluation raised an error before a valid score was available."
        if isinstance(exc, _ReplayStageError):
            state = "replay_failed"
            code = exc.replay_code
            message, safe_details = _replay_diagnostic(code, exc.details)
            details.update(safe_details)
            details["replay_code"] = code
        else:
            provider = {"stub": "stub", "stub-scorer": "stub", "inspect_ai": "inspect_ai"}.get(
                scorer_id, "custom"
            )
            details.update(provider=provider, reason="evaluation_failed")
            if isinstance(exc, _ScorerUnavailableError):
                state = "score_failed"
                details["exc_type"] = _safe_exception_type(exc.exc_type)
            elif isinstance(exc, _ScorerStructuralError):
                state = "score_failed"
                code = "scorer_invalid_output"
                if exc.reason == "score_trace_mismatch":
                    message = "The scorer returned a result for a different trace."
                elif exc.reason == "identical_output_delta":
                    message = (
                        "The scorer returned a nonzero delta for identical text-only outputs. "
                        "Compare both outputs on the same scale and return zero for ties."
                    )
                elif provider == "stub":
                    message = (
                        "The stub scorer supplied no valid score. Configure "
                        "scorer.adapter=inspect_ai with a paired score function."
                    )
                else:
                    message = "The scorer returned a missing or invalid paired score."
                details["reason"] = exc.reason
                if exc.rationale_classification == "judge_rationale":
                    details["rationale_classification"] = "judge_rationale"
        return _TraceOutcome(
            state,
            failure=make_failure_record(
                code,
                id=failure_id,
                message=message,
                trace_id=report_trace_id,
                details=details,
            ),
        )


def _safe_exception_type(name: str) -> str:
    known = {
        "_ReplayStageError",
        "_ScorerStructuralError",
        "RuntimeError",
        "ValueError",
        "TypeError",
        "TimeoutError",
        "ReadTimeout",
        "ConnectTimeout",
        "ConnectError",
        "ApiError",
        "HTTPStatusError",
        "JSONDecodeError",
        "ValidationError",
        "ExecRunnerError",
    }
    return name if name in known else "other_error"


def _replay_diagnostic(
    code: str,
    original: Mapping[str, JsonPrimitive],
) -> tuple[str, dict[str, JsonPrimitive]]:
    if code == "runner_exception":
        message = "The runner failed during replay."
        return message, {
            "exception_type": _safe_exception_type(str(original.get("exception_type"))),
            "message": message,
        }
    if code == "runner_timeout":
        timeout = original.get("timeout_seconds")
        return "Replay exceeded the configured timeout.", {
            "timeout_seconds": timeout if isinstance(timeout, (int, float)) else 0.0,
        }
    if code == "tool_cache_miss":
        details: dict[str, JsonPrimitive] = {"tool_name": "withheld"}
        if isinstance(position := original.get("position"), int):
            details["position"] = position
        return "A tool lookup did not match the recorded invocation.", details
    if code == "tool_calls_unconsumed":
        consumed = original.get("consumed")
        recorded = original.get("recorded")
        return "Replay left required tool calls unconsumed.", {
            "consumed": consumed if isinstance(consumed, int) else 0,
            "recorded": recorded if isinstance(recorded, int) else 0,
        }
    reasons = {
        "invalid_result_json",
        "invalid_result",
        "invalid_replay_context",
        "arguments_missing",
        "invalid_arguments",
        "output_missing",
        "duplicate_invocation_id",
        "tool_name_missing",
        "invalid_observation_list",
        "observation_detail_unavailable",
        "observation_fetch_failed",
        "observations_incomplete",
        "observation_order_unavailable",
    }
    reason = str(original.get("reason"))
    details = {"reason": reason if reason in reasons else "recording_unavailable"}
    if isinstance(position := original.get("position"), int):
        details["position"] = position
    if isinstance(status := original.get("http_status"), int) and 100 <= status <= 599:
        details["http_status"] = status
    if isinstance(exception_type := original.get("exception_type"), str):
        details["exception_type"] = _safe_exception_type(exception_type)
    return "A required replay recording is incomplete.", details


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
        median = decision_decimal(bootstrap_result.median)
        ci_lower = decision_decimal(bootstrap_result.ci_lower)
        ci_upper = decision_decimal(bootstrap_result.ci_upper)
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
        replayed=bucket.replayed,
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
    return replace(probe, floor_passed=False, floor_failures=floor_failures)


__all__ = ["run_pipeline"]
