"""Ship requires rate bounds that pass with every missing outcome adverse."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from whatifd.decision.finding_codes import make_decision_finding
from whatifd.statistical.binomial import binomial_upper_bound
from whatifd.types.cohort import CohortResult
from whatifd.types.finding import DecisionFinding
from whatifd.types.manifest import ExperimentShape
from whatifd.types.policy import DecisionPolicy, PrimaryEndpoint
from whatifd.types.primitives import JsonPrimitive

ENDPOINT_ALPHA = 0.05
MAX_MISSING_RATIO = 0.10
SEVERE_DELTA = -0.50
MAX_SEVERE_REGRESSION_RATIO = 0.05


def active_endpoints(policy: DecisionPolicy, shape: ExperimentShape) -> tuple[PrimaryEndpoint, ...]:
    if shape == "regression_check":
        return tuple(
            endpoint for endpoint in policy.primary_endpoints if endpoint.cohort == "baseline"
        )
    return policy.primary_endpoints


def endpoint_labels(endpoints: Sequence[PrimaryEndpoint]) -> tuple[str, ...]:
    """Name the active endpoints and the severe-loss check on the baseline metric."""
    names = [f"{item.cohort}.{item.metric}.{item.direction}" for item in endpoints]
    baseline = next((item for item in endpoints if item.cohort == "baseline"), None)
    if baseline is not None:
        names.append(f"baseline.{baseline.metric}.severe_regression")
    return tuple(names)


def endpoint_count(endpoints: Sequence[PrimaryEndpoint]) -> int:
    return len(endpoints) + int(any(endpoint.cohort == "baseline" for endpoint in endpoints))


@dataclass(frozen=True, slots=True)
class _Rate:
    name: str
    events: int
    tolerance: float
    higher_is_better: bool = False


def endpoint_evidence_findings(
    cohorts: Sequence[CohortResult],
    endpoints: Sequence[PrimaryEndpoint],
    policy: DecisionPolicy,
    required_cohorts: Sequence[str],
    severe_counts: Mapping[str, int],
) -> list[DecisionFinding]:
    findings: list[DecisionFinding] = []
    by_name = {
        cohort.name: cohort
        for cohort in cohorts
        if 0 <= _classified(cohort) <= cohort.scored <= cohort.replayed <= cohort.selected
        and cohort.selected > 0
    }
    endpoint_cohorts = {endpoint.cohort for endpoint in endpoints}
    for name in dict.fromkeys((*required_cohorts, *(e.cohort for e in endpoints))):
        cohort = by_name.get(name)
        if name not in endpoint_cohorts or cohort is None:
            findings.append(
                make_decision_finding(
                    "endpoint_evidence_unavailable",
                    message=f"{name} has no usable selected counts for a declared release endpoint.",
                    details={"cohort": name},
                )
            )
        else:
            missing = cohort.selected - _classified(cohort)
            if missing / cohort.selected > MAX_MISSING_RATIO:
                findings.append(
                    make_decision_finding(
                        "endpoint_missingness_above_limit",
                        message=(
                            f"{name} has {missing}/{cohort.selected} missing or unclassified outcomes "
                            f"(limit {MAX_MISSING_RATIO:.0%})."
                        ),
                        details={
                            "cohort": name,
                            "missing": missing,
                            "selected": cohort.selected,
                            "max_missing_ratio": f"{MAX_MISSING_RATIO:.6f}",
                        },
                    )
                )

    count = endpoint_count(endpoints)
    if count == 0:
        return findings
    alpha = ENDPOINT_ALPHA / count
    for endpoint in endpoints:
        cohort = by_name.get(endpoint.cohort)
        if cohort is None:
            continue
        if endpoint.direction == "improvement_above_threshold":
            rate = _Rate(
                "improvement",
                cohort.improved_count,
                policy.min_failure_improvement_ratio,
                higher_is_better=True,
            )
        else:
            rate = _Rate("regression", cohort.regressed_count, policy.max_baseline_regression_ratio)
        findings.extend(_rate_findings(cohort, rate, alpha, metric=endpoint.metric))

    baseline = by_name.get("baseline")
    baseline_endpoint = next((item for item in endpoints if item.cohort == "baseline"), None)
    if baseline_endpoint is not None and baseline is not None:
        known = severe_counts.get("baseline")
        # Older aggregate callers may not have severe counts. Use an upper
        # estimate from classified outcomes so absent evidence cannot clear
        # the safety endpoint. At large epsilons a severe loss can be a tie.
        upper_estimate = (
            baseline.regressed_count
            if policy.practical_delta_epsilon < -SEVERE_DELTA
            else _classified(baseline)
        )
        events = upper_estimate if known is None else known
        findings.extend(
            _rate_findings(
                baseline,
                _Rate("severe regression", events, MAX_SEVERE_REGRESSION_RATIO),
                alpha,
                metric=baseline_endpoint.metric,
                conservative_count=known is None,
            )
        )
        if known is not None and known > MAX_SEVERE_REGRESSION_RATIO * baseline.selected:
            findings.append(
                make_decision_finding(
                    "severe_regression_above_limit",
                    message=(
                        f"{known}/{baseline.selected} selected baseline traces had a delta "
                        f"at or below {SEVERE_DELTA:.2f} (limit {MAX_SEVERE_REGRESSION_RATIO:.0%})."
                    ),
                    details={
                        "cohort": "baseline",
                        "events": known,
                        "selected": baseline.selected,
                        "severe_delta": f"{SEVERE_DELTA:.6f}",
                        "threshold": f"{MAX_SEVERE_REGRESSION_RATIO:.6f}",
                    },
                )
            )
    return findings


def _classified(cohort: CohortResult) -> int:
    return cohort.improved_count + cohort.unchanged_count + cohort.regressed_count


def _rate_findings(
    cohort: CohortResult,
    rate: _Rate,
    alpha: float,
    *,
    metric: str,
    conservative_count: bool = False,
) -> list[DecisionFinding]:
    selected = cohort.selected
    missing = selected - _classified(cohort)
    if rate.higher_is_better:
        adverse_events = selected - rate.events
        bound = 1 - binomial_upper_bound(adverse_events, selected, alpha)
        worst_point = rate.events / selected
        meets = bound >= rate.tolerance
        side = "lower"
    else:
        adverse_events = rate.events + missing
        bound = binomial_upper_bound(adverse_events, selected, alpha)
        worst_point = adverse_events / selected
        meets = bound <= rate.tolerance
        side = "upper"
    details: dict[str, JsonPrimitive] = {
        "cohort": cohort.name,
        "endpoint": rate.name,
        "metric": metric,
        "method": "clopper_pearson",
        "correction": "bonferroni",
        "assumptions": "Representative, independent paired traces",
        "side": side,
        "confidence_level": f"{1 - alpha:.6f}",
        "bound": f"{bound:.6f}",
        "threshold": f"{rate.tolerance:.6f}",
        "worst_case_rate": f"{worst_point:.6f}",
        "events": rate.events,
        "selected": selected,
        "missing": missing,
        "missing_outcome": "no improvement" if rate.higher_is_better else "regression",
        "max_missing_ratio": f"{MAX_MISSING_RATIO:.6f}",
        "meets_threshold": meets,
    }
    if rate.name == "severe regression":
        details["severe_delta"] = f"{SEVERE_DELTA:.6f}"
        details["conservative_event_count"] = conservative_count
    message = (
        f"{cohort.name} {rate.name} has a one-sided {1 - alpha:.2%} {side} bound "
        f"of {bound:.6f} against policy {rate.tolerance:.6f} "
        f"({missing}/{selected} outcomes missing, worst-case rate {worst_point:.6f})."
    )
    findings = [make_decision_finding("endpoint_rate_bound", message=message, details=details)]
    if not meets:
        findings.append(
            make_decision_finding(
                "endpoint_bound_not_met",
                message=message,
                details=details,
            )
        )
    return findings
