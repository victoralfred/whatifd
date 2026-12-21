"""Fix suggestion registry — Phase 2.4, cardinal rule #8.

Cardinal rule #8: Inconclusive must be actionable. Every blocking
finding code (`blocks_ship` or `blocks_all`) in `FINDING_CODE_REGISTRY`
MUST have a corresponding entry in `FIX_SUGGESTION_REGISTRY` so the
renderer can produce concrete next steps the user can take.

Coverage is enforced by two test invariants:
- Positive: every blocking finding code is a key in this registry.
- Negative: no `info`-severity finding code is a key (info codes
  describe observations; they need no fix).

The negative invariant follows PR #17's review feedback: the absence of
an info code in this registry is not just convention — it's structural.
A test that asserts "info codes never appear here" catches drift if a
future contributor mistakenly adds one.

Adding new fix suggestions: when a new blocking code lands in
`FINDING_CODE_REGISTRY`, the coverage test fails until a matching entry
appears here. The test is the gate; the registry is the surface.

Phase 7 (render) reads `FixSuggestion.steps` to produce the "Suggested
next steps" section seen in the walkthroughs (e.g., scenario 5 cache-
lock-unavailable). v0.1 keeps `steps` as Markdown-formatted strings; a
structured `FixStep` type with explicit command/title/body fields is a
deferred refinement.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType


@dataclass(frozen=True, slots=True)
class FixSuggestion:
    """One row in `FIX_SUGGESTION_REGISTRY`.

    `finding_code` is the canonical key — duplicates the dict key for
    structural redundancy (a misnamed key would be caught by the
    `finding_code == key` test invariant).

    `summary` is a one-line headline used by the renderer for the section
    title (e.g., "Could not acquire scorer cache lock"). Caller-facing,
    keep it imperative and concrete.

    `steps` are Markdown-formatted strings, ordered. Phase 7 renders them
    as a numbered list. Inline `code` fences and `whatifd <subcommand>`
    references are encouraged; the renderer treats them as Markdown.

    `description` is internal-only.
    """

    finding_code: str
    summary: str
    steps: tuple[str, ...]
    description: str


_REGISTRY_BUILDER: dict[str, FixSuggestion] = {
    "execution_resource_limit": FixSuggestion(
        finding_code="execution_resource_limit",
        summary="The run stopped at a data or diagnostic budget.",
        steps=("Narrow the export or cohort and check the reported limit before retrying.",),
        description="An incomplete evaluation cannot support a completed decision.",
    ),
    "source_snapshot_unavailable": FixSuggestion(
        finding_code="source_snapshot_unavailable",
        summary="The trace source did not return a usable snapshot.",
        steps=(
            "Follow the provider diagnostic in the blocking finding before retrying.",
            "Verify the next export is complete and fits the provider's window and export limits.",
        ),
        description="A partial provider export cannot support replay or cohort selection.",
    ),
    "execution_deadline_exceeded": FixSuggestion(
        finding_code="execution_deadline_exceeded",
        summary="The run stopped at a configured deadline.",
        steps=(
            "Check the reported stage for slow or blocked I/O.",
            "Narrow the snapshot or adjust the matching `timeouts` setting and rerun.",
        ),
        description="Timeouts and incomplete evidence require a fresh run.",
    ),
    "runner_cleanup_failed": FixSuggestion(
        finding_code="runner_cleanup_failed",
        summary="The supervisor could not confirm that the runner stopped.",
        steps=("Check the local runner process or container runtime before retrying.",),
        description="A later replay should never reuse a session with unconfirmed cleanup.",
    ),
    "trace_identity_invalid": FixSuggestion(
        finding_code="trace_identity_invalid",
        summary="A source record lacks a usable identity.",
        steps=("Check the provider export for stable trace IDs and valid replay payloads.",),
        description="Replay requires comparable source trace records.",
    ),
    "trace_identity_conflict": FixSuggestion(
        finding_code="trace_identity_conflict",
        summary="Duplicate trace records disagree.",
        steps=("Fix the source snapshot so each trace ID has exactly one canonical payload.",),
        description="Conflicting source records invalidate trace selection.",
    ),
    "cluster_identity_missing": FixSuggestion(
        finding_code="cluster_identity_missing",
        summary="Required cluster identities are missing.",
        steps=("Populate cluster IDs for every eligible trace in the source snapshot.",),
        description="Unknown group membership could inflate the evidence floor.",
    ),
    "endpoint_bound_not_met": FixSuggestion(
        finding_code="endpoint_bound_not_met",
        summary="The endpoint bound did not clear the release threshold.",
        steps=("Review missing outcomes and collect more representative paired traces.",),
        description="Point estimates alone do not establish that the release meets policy.",
    ),
    "endpoint_evidence_unavailable": FixSuggestion(
        finding_code="endpoint_evidence_unavailable",
        summary="A declared endpoint has no cohort evidence.",
        steps=("Check the affected cohort's selection and endpoint configuration.",),
        description="Release evidence is required for every declared endpoint.",
    ),
    "endpoint_missingness_above_limit": FixSuggestion(
        finding_code="endpoint_missingness_above_limit",
        summary="Too many selected traces lack score outcomes.",
        steps=(
            "Inspect the cohort's linked trace failures and correct ingestion, replay, or scoring.",
        ),
        description="Missing outcomes may be systematically related to the size or direction of the effect.",
    ),
    "median_ci_too_wide": FixSuggestion(
        finding_code="median_ci_too_wide",
        summary="The median delta interval is wider than configured.",
        steps=(
            "Collect more representative pairs or review the predeclared median precision target.",
        ),
        description="The computed descriptive median interval failed the configured width policy.",
    ),
    "severe_regression_above_limit": FixSuggestion(
        finding_code="severe_regression_above_limit",
        summary="Too many baseline traces had severe score losses.",
        steps=("Inspect the severe baseline losses and address their cause before rerunning.",),
        description="Severe baseline losses exceeded the release limit.",
    ),
    "selection_scan_limit_exceeded": FixSuggestion(
        finding_code="selection_scan_limit_exceeded",
        summary="The source snapshot exceeded its scan budget.",
        steps=(
            "Narrow the time window or query at the trace source so the full snapshot fits.",
            "If the broader snapshot is necessary, review the data and cost bounds before "
            "raising `selection.max_source_traces` and rerunning.",
        ),
        description="A partial snapshot must not be used to select experiment cohorts.",
    ),
    # ----- blocks_ship (DontShip) ----------------------------------------
    "baseline_regression_above_threshold": FixSuggestion(
        finding_code="baseline_regression_above_threshold",
        summary="Baseline cohort regressed beyond the policy threshold.",
        steps=(
            "Identify which baseline traces regressed and look for a common pattern (prompt change, "
            "tool behavior change, model output drift).",
            "Run `whatifd diff <previous-report.json> <this-report.json>` to compare against a known-good run.",
            "If the failure cohort improvement is large enough to justify the baseline regression, consider "
            "adjusting `DecisionPolicy.max_baseline_regression_ratio` — but only with a documented rationale.",
            "Otherwise, do not ship. Iterate on the proposed change to reduce baseline impact.",
        ),
        description=(
            "Aggregate baseline regression — no underlying operational failure. Iteration target."
        ),
    ),
    "failure_improvement_below_threshold": FixSuggestion(
        finding_code="failure_improvement_below_threshold",
        summary="Failure cohort did not improve enough to justify shipping.",
        steps=(
            "Examine the failure-cohort traces individually. Are the failures the proposed change targets "
            "actually represented in the cohort?",
            "Check the cohort selection: a poorly-targeted failure cohort dilutes the apparent improvement.",
            "If the change is correct but partial, document the partial-rescue intent and either lower "
            "`DecisionPolicy.min_failure_improvement_ratio` (with rationale) or iterate.",
        ),
        description="Insufficient rescue rate. Either selection or change scope is the issue.",
    ),
    "practical_delta_below_threshold": FixSuggestion(
        finding_code="practical_delta_below_threshold",
        summary="Observed effect is within the practical-delta noise floor.",
        steps=(
            "The change shows a statistically observable but practically negligible improvement. "
            "Cardinal #10: small wins inside the noise floor are not shippable.",
            "Iterate on the change to produce a larger effect, OR",
            "Lower `DecisionPolicy.practical_delta_epsilon` ONLY with a calibration set documenting why "
            "the smaller threshold is meaningful for this judge/metric pair.",
        ),
        description=(
            "Effect smaller than the practical-delta epsilon. Cardinal #10 enforcement point."
        ),
    ),
    # ----- blocks_all (Inconclusive) -------------------------------------
    "cache_corruption_detected": FixSuggestion(
        finding_code="cache_corruption_detected",
        summary="Scorer cache contains entries that fail checksum validation.",
        steps=(
            "Run `whatifd cache verify` to enumerate corrupt entries.",
            "Run `whatifd cache rebuild --force` to rebuild from scratch (slower but safe).",
            "Investigate the root cause — concurrent writes from multiple whatifd processes against the "
            "same cache, partial writes from a killed process, or storage-layer corruption — before "
            "shipping a verdict from this cache again.",
        ),
        description=(
            "Cache integrity broken. Verdict cannot be trusted until cache is rebuilt and root cause "
            "addressed."
        ),
    ),
    "cache_lock_unavailable": FixSuggestion(
        finding_code="cache_lock_unavailable",
        summary="Could not acquire the scorer cache lock.",
        steps=(
            "If you know the previous run is no longer running: `whatifd cache rebuild --force` rebuilds "
            "from scratch (slower next run, but safe).",
            "If you want to clear just the lock without rebuilding: `whatifd cache unlock`. Use only if "
            "you are certain no other whatifd process is using this cache.",
            "If you suspect file corruption: `whatifd cache verify` reports any entries with checksum "
            "mismatches and optionally repairs.",
        ),
        description=(
            "Lock contention or orphaned lock. The CLI subcommands let the user pick the recovery "
            "appropriate to their situation."
        ),
    ),
    "ci_unavailable_for_required_cohort": FixSuggestion(
        finding_code="ci_unavailable_for_required_cohort",
        summary="Confidence interval could not be computed for a required cohort.",
        steps=(
            "Check the linked failure record (see `derived_from_failures` in the finding) for the "
            "specific reason: `sample_too_small` means fewer scored traces than the bootstrap requires; "
            "`zero_variance` means every paired delta was identical; `computation_failed` means the "
            "bootstrap raised an unexpected error.",
            "If the reason is sample size: increase the cohort selection limit in `whatifd.config.yaml` "
            "so more traces are evaluated, or relax the `selection.<cohort>.filter` if it's too narrow.",
            "Per V0_1_DECISION_RECORD §6 there is no escape-hatch flag for accepting verdict-without-CI "
            "in v0.1 — the run will produce Inconclusive. Persistent acceptance mechanisms are deferred "
            "to v1.0 as a coherent unit. To accept WIDER (but computable) CIs, raise `policy.max_ci_width` "
            "or set it to None — that lever operates on the policy side via the deferred `ci_meaningful` "
            "guard (cascade-tracked) and does not bypass structural CI-uncomputable cases.",
            "If the reason is `zero_variance` or `computation_failed`: investigate the scored traces "
            "directly. Identical deltas on every trace suggest a scoring bug; computation failures point "
            "at the bootstrap implementation.",
        ),
        description=(
            "CI unavailable on a required cohort. Cardinal #10 stance: verdicts that depend on cohort-"
            "level uncertainty cannot ship without it. Per V0_1_DECISION_RECORD §6 there is no v0.1 "
            "escape hatch — `policy.max_ci_width` is the lever for accepting wider but computable CIs."
        ),
    ),
    "cohort_systemic_failure": FixSuggestion(
        finding_code="cohort_systemic_failure",
        summary="A single failure mode dominates the cohort — the run is not measuring the change.",
        steps=(
            "Inspect the linked failures (see `derived_from_failures` in the finding) to identify the "
            "common code and shared `details`.",
            "Address the underlying issue — common causes: tool-cache misses (tracer not capturing "
            "tool outputs), schema mismatches (trace schema drift), runner timeouts (timeout too low or "
            "trace genuinely needs more time).",
            "Either fix the root cause and re-record traces, OR expand cohort selection so the systemic "
            "failures are a smaller fraction.",
            "Rerun whatifd. Cardinal #2: the floor is about evidence existence, not evidence quality. "
            "A cohort dominated by one failure mode does not provide the evidence needed for a verdict.",
        ),
        description=(
            "Phase 2.7 aggregation emit. The fix is operational (fix the failure mode) before "
            "policy (rerun whatifd)."
        ),
    ),
    "required_cohort_absent": FixSuggestion(
        finding_code="required_cohort_absent",
        summary="A required cohort matched zero traces — check your cohort classifier / selection.",
        steps=(
            "Identify the empty cohort from the finding's `details.cohort` (e.g., `failure`). "
            "`failure_rescue` requires BOTH `failure` and `baseline`; `regression_check` requires "
            "`baseline`. An absent required cohort always yields Inconclusive.",
            "The usual cause is upstream, not whatifd: the cohort classifier put every trace in the "
            "other cohort. With the Langfuse adapter this happens when the classifier keys off a signal "
            "the traces don't carry (e.g., a `failed` tag none of them have) — switch it to a signal "
            "they do (an attached evaluator score thresholded into failure/baseline).",
            "If the classifier is correct but the cohort is genuinely empty, your data has no traces of "
            "that kind (e.g., zero failures to rescue). Either collect failing traces, or switch "
            "`experiment_shape` to `regression_check` (baseline-only) if you only mean to guard against "
            "regressions.",
            "Confirm the selection filter in `whatifd.config.yaml` (`selection.<cohort>.filter`) is not "
            "so narrow it matches nothing, then rerun `whatifd fork`.",
        ),
        description=(
            "Cardinal #8 actionability for the missing-cohort case (cascade 'Run-level FloorFailure "
            "projection', resolved via decision_findings). The floor's run-level "
            "`required_cohort_present: absent` failure has no per-cohort home on the wire; this finding "
            "carries the operator-facing remedy. Fix is upstream (classifier / data / shape) before "
            "policy (rerun)."
        ),
    ),
}

FIX_SUGGESTION_REGISTRY: Mapping[str, FixSuggestion] = MappingProxyType(_REGISTRY_BUILDER)
"""Frozen registry. Coverage is gated by `tests/unit/whatifd/decision/
test_fix_suggestions.py::TestCrossRegistryCoverage` — adding a new
blocking finding code without a matching entry here fails CI."""
