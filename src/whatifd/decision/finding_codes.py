"""Finding code registry — Phase 2.3.

The policy-conclusion half of the two-type rule (the operational half is
`failure_codes.py`):

- `FailureRecord` is what happened — emitted by adapters and stored in
  the report's `failures` list. Stage-bound, scope-bound, raw.
- `DecisionFinding` is what it means — emitted by guards (Phase 2.5) and
  aggregation (Phase 2.7), stored in the report's `findings` list.
  Severity-bound; the verdict layer reads severities to decide
  Ship / Don't Ship / Inconclusive.

`FINDING_CODE_REGISTRY` pairs each finding code with its `severity`, a
`message_template` (Phase 7 renderer reads this to format the user-
facing string), the required `details` keys, and a
`derived_from_failures_expectation` that the factory enforces:

- `"never"` — the finding stands alone (e.g.,
  `baseline_regression_above_threshold` is computed from cohort stats,
  no underlying operational failure).
- `"sometimes"` — either is valid (no constraint).
- `"always"` — the finding wraps one or more `FailureRecord` ids
  (e.g., `cohort_systemic_failure` rolls up trace-scope failures).

Severity intentionally cannot be overridden by the factory — it defines
verdict impact and changing it per-call would break the trust-floor
discipline. New severities (or remappings) require editing the registry
itself.

Phase 2.4 (fix-suggestion registry) keys off finding codes for
`blocks_ship` and `blocks_all` severities so every blocking finding
yields actionable next steps (cardinal #8). The cross-registry coverage
test lands with Phase 2.4 — Phase 2.3 only ensures shape and validation.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

from whatifd.types.finding import DecisionFinding, Severity
from whatifd.types.primitives import JsonPrimitive

DerivedFromFailuresExpectation = Literal["never", "sometimes", "always"]


@dataclass(frozen=True, slots=True)
class FindingCodeSpec:
    """One row in `FINDING_CODE_REGISTRY`.

    `message_template` is a Python format string with named fields that
    correspond 1:1 with `required_details`. The factory does NOT auto-
    render the message — Phase 7 (render) reads the template; the
    factory takes the caller-composed `message` so callers retain
    control of phrasing for stack traces and logs. The template's role
    here is documentation + eventual renderer source.

    `derived_from_failures_expectation` is enforced by the factory:
    `"never"` requires `derived_from_failures` to be empty; `"always"`
    requires it non-empty; `"sometimes"` is unconstrained.

    `description` is internal-only — adopters read this when adding a
    new code. User-facing text comes from Phase 2.4's fix-suggestion
    registry, not here.
    """

    severity: Severity
    message_template: str
    required_details: tuple[str, ...]
    derived_from_failures_expectation: DerivedFromFailuresExpectation
    description: str


_REGISTRY_BUILDER: dict[str, FindingCodeSpec] = {
    "execution_resource_limit": FindingCodeSpec(
        severity="blocks_all",
        message_template="run reached its {resource} limit ({limit})",
        required_details=("resource", "limit"),
        derived_from_failures_expectation="always",
        description="A bounded evaluation stopped before it could produce complete evidence.",
    ),
    "replay_recording_coverage": FindingCodeSpec(
        severity="info",
        message_template="{recorded_tool_traces} traces have recorded tool calls",
        required_details=("recorded_tool_traces",),
        derived_from_failures_expectation="never",
        description="Presence of recorded tool calls and input context on selected traces.",
    ),
    "source_identity_accounting": FindingCodeSpec(
        severity="info",
        message_template="Retained {eligible_units} eligible units",
        required_details=("eligible_units",),
        derived_from_failures_expectation="never",
        description="Snapshot duplicate and effective unit counts.",
    ),
    "cohort_identity_accounting": FindingCodeSpec(
        severity="info",
        message_template="{cohort} retained {effective_units} units",
        required_details=("cohort", "effective_units"),
        derived_from_failures_expectation="never",
        description="Effective observations in a programmatic cohort.",
    ),
    # ----- info severity (no verdict impact) ------------------------------
    "endpoint_rate_bound": FindingCodeSpec(
        severity="info",
        message_template="{cohort} {endpoint} rate bound is {bound}",
        required_details=("cohort", "endpoint", "bound"),
        derived_from_failures_expectation="never",
        description="One-sided exact binomial evidence with adverse missing outcomes.",
    ),
    "cohort_observation_accounting": FindingCodeSpec(
        severity="info",
        message_template="{cohort} scored {scored} of {selected} selected traces",
        required_details=("cohort", "scored", "selected"),
        derived_from_failures_expectation="sometimes",
        description="Selected outcomes partitioned by completed stage, linked to trace failures.",
    ),
    "cohort_selection_applied": FindingCodeSpec(
        severity="info",
        message_template="{cohort}: selected {selected} of {matched} matching traces by {method}",
        required_details=("cohort", "selected", "matched", "method"),
        derived_from_failures_expectation="never",
        description="Reports the effective cohort selection over the completed source snapshot.",
    ),
    "improvement_observed": FindingCodeSpec(
        severity="info",
        message_template=(
            "failure cohort median delta {median_delta} above practical-delta "
            "threshold {threshold} (improvement observed)"
        ),
        required_details=("median_delta", "threshold"),
        derived_from_failures_expectation="never",
        description=(
            "Failure cohort showed improvement above the practical-delta "
            "threshold. Information for the report; does not by itself "
            "drive the verdict. Carries the threshold so the finding is "
            "self-describing for the renderer."
        ),
    ),
    "cache_mode_inferred": FindingCodeSpec(
        severity="info",
        message_template=(
            "scorer cache mode resolved to {resolved_mode} from input {input_mode} "
            "based on environment signal {env_signal}"
        ),
        required_details=("input_mode", "resolved_mode", "env_signal"),
        derived_from_failures_expectation="never",
        description=(
            "User config left the cache mode at `auto` and the resolution "
            "logic inferred a concrete mode from the environment (e.g., "
            "CI=true → on). Emitted so CI runs disclose the mode they "
            "actually used; cardinal #1 (failures-as-data) extends to "
            "config-resolution decisions — the manifest should never "
            "imply the user picked a mode they didn't pick."
        ),
    ),
    # ----- blocks_ship severity (DontShip) --------------------------------
    "median_ci_too_wide": FindingCodeSpec(
        severity="blocks_ship",
        message_template="{cohort} median delta interval width {width} exceeds {threshold}",
        required_details=("cohort", "width", "threshold"),
        derived_from_failures_expectation="never",
        description="The descriptive median interval did not meet the configured precision target.",
    ),
    "severe_regression_above_limit": FindingCodeSpec(
        severity="blocks_ship",
        message_template=(
            "{events} of {selected} selected {cohort} traces had severe regressions "
            "against a threshold of {threshold}"
        ),
        required_details=("cohort", "events", "selected", "threshold"),
        derived_from_failures_expectation="never",
        description="Known severe losses exceed policy even if every missing outcome is benign.",
    ),
    "baseline_regression_above_threshold": FindingCodeSpec(
        severity="blocks_ship",
        message_template=("baseline regression rate {observed} exceeds threshold {threshold}"),
        required_details=("observed", "threshold"),
        derived_from_failures_expectation="never",
        description=(
            "Baseline cohort regressed beyond "
            "DecisionPolicy.max_baseline_regression_ratio. Computed from "
            "cohort stats; not derived from individual failures."
        ),
    ),
    "failure_improvement_below_threshold": FindingCodeSpec(
        severity="blocks_ship",
        message_template=("failure-cohort improvement rate {observed} below threshold {threshold}"),
        required_details=("observed", "threshold"),
        derived_from_failures_expectation="never",
        description=(
            "Failure cohort improvement is below "
            "DecisionPolicy.min_failure_improvement_ratio. The change "
            "does not credibly rescue failures."
        ),
    ),
    "practical_delta_below_threshold": FindingCodeSpec(
        severity="blocks_ship",
        message_template=(
            "median delta {median_delta} below practical-delta threshold {threshold}"
        ),
        required_details=("median_delta", "threshold"),
        derived_from_failures_expectation="never",
        description=(
            "Observed effect is within the practical-delta epsilon "
            "(likely noise). Cardinal rule #10 stance: small statistical "
            "wins inside the noise floor are not shippable."
        ),
    ),
    # ----- blocks_all severity (Inconclusive) -----------------------------
    "trace_identity_invalid": FindingCodeSpec(
        severity="blocks_all",
        message_template="Invalid identity for source row {row}",
        required_details=("row",),
        derived_from_failures_expectation="always",
        description="Selection stopped at an invalid trace identity.",
    ),
    "trace_identity_conflict": FindingCodeSpec(
        severity="blocks_all",
        message_template="{conflicting_ids} conflicting source IDs",
        required_details=("conflicting_ids",),
        derived_from_failures_expectation="always",
        description="Selection stopped because duplicate identity is ambiguous.",
    ),
    "cluster_identity_missing": FindingCodeSpec(
        severity="blocks_all",
        message_template="Cluster identity missing on {missing} eligible traces",
        required_details=("missing",),
        derived_from_failures_expectation="always",
        description="The cohort cannot be analyzed under the declared grouping.",
    ),
    "endpoint_bound_not_met": FindingCodeSpec(
        severity="blocks_all",
        message_template="{cohort} {endpoint} bound {bound} did not meet {threshold}",
        required_details=("cohort", "endpoint", "bound", "threshold"),
        derived_from_failures_expectation="never",
        description="An otherwise eligible run lacks sufficient evidence to clear an endpoint.",
    ),
    "endpoint_evidence_unavailable": FindingCodeSpec(
        severity="blocks_all",
        message_template="{cohort} has no selected evidence for a declared release endpoint",
        required_details=("cohort",),
        derived_from_failures_expectation="never",
        description="A required or explicitly declared endpoint cannot be evaluated.",
    ),
    "endpoint_missingness_above_limit": FindingCodeSpec(
        severity="blocks_all",
        message_template=(
            "{cohort} has {missing}/{selected} missing or unclassified outcomes "
            "against a limit of {max_missing_ratio}"
        ),
        required_details=("cohort", "missing", "selected", "max_missing_ratio"),
        derived_from_failures_expectation="never",
        description="The fraction of missing observations exceeds the declared ceiling.",
    ),
    "selection_scan_limit_exceeded": FindingCodeSpec(
        severity="blocks_all",
        message_template="source snapshot exceeded selection.max_source_traces ({limit})",
        required_details=("limit",),
        derived_from_failures_expectation="always",
        description="The run stopped before replay because sampling a partial snapshot is unsafe.",
    ),
    "source_snapshot_unavailable": FindingCodeSpec(
        severity="blocks_all",
        message_template="source snapshot unavailable ({reason})",
        required_details=("reason",),
        derived_from_failures_expectation="always",
        description="Replay requires a complete and valid provider snapshot.",
    ),
    "execution_deadline_exceeded": FindingCodeSpec(
        severity="blocks_all",
        message_template="evaluation exceeded the {timeout_stage} deadline ({timeout_seconds}s)",
        required_details=("timeout_stage", "timeout_seconds"),
        derived_from_failures_expectation="always",
        description="A run stopped at its deadline cannot support a completed verdict.",
    ),
    "runner_cleanup_failed": FindingCodeSpec(
        severity="blocks_all",
        message_template="could not confirm replay runner teardown",
        required_details=(),
        derived_from_failures_expectation="always",
        description="Stop the run when the supervisor cannot confirm teardown.",
    ),
    "cache_corruption_detected": FindingCodeSpec(
        severity="blocks_all",
        message_template="cache corruption detected at {cache_path}; verdict cannot be trusted",
        required_details=("cache_path",),
        derived_from_failures_expectation="always",
        description=(
            "Run-scope failure forces Inconclusive. Pairs with "
            "FAILURE_CODE_REGISTRY['cache_corruption_detected']."
        ),
    ),
    "cache_lock_unavailable": FindingCodeSpec(
        severity="blocks_all",
        message_template="could not acquire scorer cache lock at {lock_path}",
        required_details=("lock_path",),
        derived_from_failures_expectation="always",
        description=(
            "Run-scope failure prevents scoring. Pairs with "
            "FAILURE_CODE_REGISTRY['cache_lock_unavailable']."
        ),
    ),
    "ci_unavailable_for_required_cohort": FindingCodeSpec(
        severity="blocks_all",
        message_template=("CI unavailable for required cohort {cohort}: {reason}"),
        required_details=("cohort", "reason"),
        derived_from_failures_expectation="sometimes",
        description=(
            "Confidence interval could not be computed for a required "
            "cohort (sample too small, zero variance, computation failed). "
            "Pairs with FAILURE_CODE_REGISTRY['ci_uncomputable_for_required_cohort']. "
            "Forces Inconclusive — verdicts that depend on cohort-level "
            "uncertainty cannot be rendered without it. Per "
            "V0_1_DECISION_RECORD §6, v0.1 has no escape hatch; "
            "policy.max_ci_width is the lever for accepting wider CIs."
        ),
    ),
    "cohort_systemic_failure": FindingCodeSpec(
        severity="blocks_all",
        message_template=("{percent} of {cohort} cohort traces shared failure code {code}"),
        required_details=("cohort", "percent", "code"),
        derived_from_failures_expectation="always",
        description=(
            "Phase 2.7 aggregation emit: when ≥50% of a cohort's traces "
            "fail with the same code. Forces Inconclusive — the run is "
            "dominated by a systemic issue rather than measuring the "
            "change. "
            "Field contract: `percent` is a DecimalString ratio "
            "(e.g., '0.730' for 73%) per cardinal rule #4 — the renderer "
            "formats it as a percent string at display time. Callers pass "
            "the ratio in `details`; Phase 2.7 composes a human-readable "
            "`message` separately (the caller-composed `message` is "
            "authoritative; the template here is renderer documentation)."
        ),
    ),
    "required_cohort_absent": FindingCodeSpec(
        severity="blocks_all",
        message_template=(
            "required cohort {cohort} matched zero traces (absent); "
            "verdict cannot be computed for this experiment shape"
        ),
        required_details=("cohort",),
        derived_from_failures_expectation="never",
        description=(
            "A cohort required by the experiment shape (failure_rescue "
            "requires both 'failure' and 'baseline'; regression_check "
            "requires 'baseline') matched zero traces at selection time, so "
            "it never appears in `cohort_results`. The trust floor emits a "
            "run-level `required_cohort_present: absent` FloorFailure "
            "(cardinal #2), but that failure has no per-cohort home and was "
            "historically dropped from the wire (cascade 'Run-level "
            "FloorFailure projection'). This finding surfaces it through the "
            "`decision_findings` channel so the Inconclusive is actionable "
            "(cardinal #8): the operator learns WHICH cohort was empty and "
            "that the cause is upstream — a cohort classifier or selection "
            "filter that matched nothing. `derived_from_failures` is empty "
            "because the source is a floor rule, not a FailureRecord."
        ),
    ),
}

FINDING_CODE_REGISTRY: Mapping[str, FindingCodeSpec] = MappingProxyType(_REGISTRY_BUILDER)
"""Frozen registry. Adding a code: append to `_REGISTRY_BUILDER` above. If
the new code's severity is `blocks_ship` or `blocks_all`, ensure Phase
2.4's `FIX_SUGGESTION_REGISTRY` covers it (the Phase 2.4 gate test
enforces coverage)."""


def make_decision_finding(
    code: str,
    *,
    message: str,
    derived_from_failures: Sequence[str] | None = None,
    details: Mapping[str, JsonPrimitive] | None = None,
) -> DecisionFinding:
    """Construct a `DecisionFinding`, pulling severity from the registry.

    Resolution rules (in order):
    1. `code` must be a key in `FINDING_CODE_REGISTRY` — else `ValueError`.
    2. `details` must include every key in `spec.required_details` — else
       `ValueError`. Extra keys allowed (extension-point per cardinal #6).
    3. `derived_from_failures_expectation` is enforced:
       - `"never"`: `derived_from_failures` must be empty (or None) — else `ValueError`.
       - `"always"`: `derived_from_failures` must be non-empty — else `ValueError`.
       - `"sometimes"`: no constraint.

    Severity is taken from the spec; not overrideable by callers. Changing
    severity per-call would break trust-floor discipline (cardinal #2:
    severity drives verdict). New severities require editing the registry.
    """
    spec = FINDING_CODE_REGISTRY.get(code)
    if spec is None:
        known = ", ".join(sorted(FINDING_CODE_REGISTRY))
        raise ValueError(
            f"unknown finding code {code!r}. Known codes: {known}. "
            "Add new codes to FINDING_CODE_REGISTRY in finding_codes.py."
        )

    resolved_details = dict(details) if details is not None else {}
    missing = [k for k in spec.required_details if k not in resolved_details]
    if missing:
        raise ValueError(
            f"finding code {code!r} requires details keys {list(spec.required_details)}; "
            f"missing: {missing}. See FINDING_CODE_REGISTRY[{code!r}].description."
        )

    resolved_failures = list(derived_from_failures) if derived_from_failures else []
    if spec.derived_from_failures_expectation == "never" and resolved_failures:
        raise ValueError(
            f"finding code {code!r} expects no derived_from_failures "
            f"(stands alone); got {resolved_failures}."
        )
    if spec.derived_from_failures_expectation == "always" and not resolved_failures:
        raise ValueError(
            f"finding code {code!r} expects derived_from_failures to be non-empty "
            "(it wraps one or more FailureRecords); got empty list."
        )

    return DecisionFinding(
        code=code,
        severity=spec.severity,
        message=message,
        derived_from_failures=resolved_failures,
        details=resolved_details,
    )
