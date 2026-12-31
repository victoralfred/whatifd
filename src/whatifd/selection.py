"""Select traces from a bounded source snapshot before any replay or scoring."""

from __future__ import annotations

import hashlib
import random
from collections.abc import Callable, Generator, Iterator

from whatifd.adapters.protocols import RawTrace, TraceSkipReason
from whatifd.config import SelectionConfig
from whatifd.deadlines import remaining_seconds
from whatifd.decision.finding_codes import make_decision_finding
from whatifd.execution import active_metrics
from whatifd.resources import (
    DEFAULT_MAX_SOURCE_BYTES,
    DEFAULT_MAX_SOURCE_TRACES,
    DEFAULT_MAX_TRACE_BYTES,
    ResourceLimitError,
    payload_cost,
)
from whatifd.serialization.canonical import canonical_json_bytes
from whatifd.types.finding import DecisionFinding
from whatifd.types.primitives import JsonPrimitive


class SelectionError(Exception):
    def __init__(self, code: str, message: str, details: dict[str, JsonPrimitive]) -> None:
        super().__init__(message)
        self.code = code
        self.details = details


class SelectionScanLimitError(SelectionError):
    def __init__(self, limit: int) -> None:
        super().__init__(
            "selection_scan_limit_exceeded",
            f"Source emitted more than selection.max_source_traces ({limit}).",
            {"limit": limit},
        )
        self.limit = limit


def _matches_filter(trace: RawTrace, tag_filter: str | None) -> bool:
    if tag_filter is None:
        return True
    tags = trace.metadata.get("tags")
    label = tag_filter.removeprefix("tag:")
    return isinstance(tags, (list, tuple)) and any(
        isinstance(tag, str) and tag == label for tag in tags
    )


def _trace_signature(trace: RawTrace) -> bytes:
    reason = "selection: compare duplicate trace payloads within this snapshot"
    tags = trace.metadata.get("tags")
    return hashlib.sha256(
        canonical_json_bytes(
            [
                trace.cohort,
                trace.cluster_key,
                trace.skip_reason,
                trace.tool_recording_error.reason
                if trace.tool_recording_error is not None
                else None,
                trace.replay_context.unwrap(reason=reason)
                if trace.replay_context is not None
                else None,
                sorted({tag for tag in tags if isinstance(tag, str)})
                if isinstance(tags, (tuple, list))
                else [],
                trace.user_message.unwrap(reason=reason),
                trace.original_response.unwrap(reason=reason),
                [
                    [
                        span.name,
                        span.kind,
                        span.tool_call_id,
                        span.args,
                        span.recording_error,
                        span.output_format,
                        span.input.unwrap(reason=reason) if span.input is not None else None,
                        span.output.unwrap(reason=reason) if span.output is not None else None,
                    ]
                    for span in trace.tool_spans
                ],
            ]
        )
    ).digest()


def _turn_rank(seed: int, trace: RawTrace) -> tuple[bytes, str]:
    """Rank by identity alone, independently of source order and reservoir draws."""
    digest = hashlib.sha256(canonical_json_bytes([seed, trace.trace_id])).digest()
    return digest, trace.trace_id


def select_traces(
    traces: Iterator[RawTrace],
    config: SelectionConfig | None,
    *,
    default_seed: int = 42,
    observe_source: Callable[[RawTrace, bytes], None] | None = None,
) -> tuple[list[RawTrace], list[DecisionFinding]]:
    """Keep the first eligible failure units and a seeded reservoir of baseline units.

    The baseline reservoir is sampled over the complete ordered source snapshot.
    One extra read distinguishes a snapshot at the scan limit from an incomplete
    one. Within a retained cluster the lowest seeded rank wins. Both cohorts
    replay in source order. Only selected payloads are retained by this stage.
    """
    configs = {"baseline": config.baseline_cohort} if config is not None else {}
    if config is not None and config.failure_cohort is not None:
        configs["failure"] = config.failure_cohort
    samples: dict[str, list[tuple[int, RawTrace]]] = {name: [] for name in configs}
    filtered_out = dict.fromkeys(configs, 0)
    matches = dict.fromkeys(configs, 0)
    units = dict.fromkeys(configs, 0)
    seed = config.seed if config is not None else default_seed
    rng = random.Random(seed)
    scanned = 0
    scanned_bytes = 0
    max_traces = config.max_source_traces if config is not None else DEFAULT_MAX_SOURCE_TRACES
    max_bytes = config.max_source_bytes if config is not None else DEFAULT_MAX_SOURCE_BYTES
    max_trace_bytes = config.max_trace_bytes if config is not None else DEFAULT_MAX_TRACE_BYTES
    duplicate_rows = 0
    clustered_rows = 0
    unclustered_rows = 0
    seen: dict[str, bytes] = {}
    conflicts: set[str] = set()
    # None records units already counted but outside the sample. Their
    # later turns must neither re-enter nor overwrite a recycled slot.
    slots: dict[tuple[str, str], int | None] = {}
    metrics = active_metrics.get()

    try:
        for index, trace in enumerate(traces):
            remaining_seconds()
            if index >= max_traces:
                raise SelectionScanLimitError(max_traces)
            available = max_bytes - scanned_bytes
            try:
                size = payload_cost(trace, min(available, max_trace_bytes))
            except ResourceLimitError:
                if available < max_trace_bytes:
                    raise ResourceLimitError("source_bytes", max_bytes) from None
                raise ResourceLimitError("trace_bytes", max_trace_bytes) from None
            scanned_bytes += size
            if metrics is not None:
                metrics.add("source_traces")
                metrics.add("trace_payload_bytes", size)
            scanned += 1
            try:
                signature = _trace_signature(trace)
            except (TypeError, ValueError, RecursionError):
                raise SelectionError(
                    "trace_identity_invalid",
                    "A trace has replay input that cannot be compared safely for deduplication.",
                    {"row": scanned},
                ) from None
            if not trace.trace_id.strip():
                raise SelectionError(
                    "trace_identity_invalid",
                    "A source row has no stable trace ID.",
                    {"row": scanned},
                )
            if observe_source is not None:
                observe_source(trace, signature)
            previous = seen.get(trace.trace_id)
            if previous is not None:
                duplicate_rows += 1
                if previous != signature:
                    conflicts.add(trace.trace_id)
                continue
            seen[trace.trace_id] = signature
            cohort = trace.cohort
            spec = configs.get(cohort)
            # A missing root makes tag membership unknown for root-based
            # adapters. Unfiltered runs still account for the unusable trace.
            if (
                spec is not None
                and spec.filter is not None
                and trace.skip_reason
                in (TraceSkipReason.ROOT_MISSING, TraceSkipReason.ROOT_AMBIGUOUS)
                and "tags" not in trace.metadata
            ):
                raise SelectionError(
                    "trace_identity_invalid",
                    "Cannot determine tag membership. Supply a unique root span for each trace.",
                    {"row": scanned, "reason": "root_tags_unavailable"},
                )
            if config is not None:
                if spec is None:
                    continue
                if not _matches_filter(trace, spec.filter):
                    filtered_out[cohort] += 1
                    continue
            matches[cohort] = matches.get(cohort, 0) + 1
            sample = samples.setdefault(cohort, [])
            group = (trace.cluster_key or "").strip()
            key = (cohort, group)
            if group:
                clustered_rows += 1
                if key in slots:
                    current = slots[key]
                    if current is not None and _turn_rank(seed, trace) < _turn_rank(
                        seed, sample[current][1]
                    ):
                        sample[current] = (index, trace)
                    continue
                slots[key] = None
            else:
                unclustered_rows += 1
            units[cohort] = units.get(cohort, 0) + 1
            if spec is None or len(sample) < spec.limit:
                slot = len(sample)
                sample.append((index, trace))
            elif cohort == "baseline":
                slot = rng.randrange(units[cohort])
                if slot >= spec.limit:
                    continue
                evicted = (sample[slot][1].cluster_key or "").strip()
                if evicted:
                    slots[cohort, evicted] = None
                sample[slot] = (index, trace)
            else:
                continue
            if group:
                slots[key] = slot
    finally:
        if isinstance(traces, Generator):
            traces.close()

    if conflicts:
        raise SelectionError(
            "trace_identity_conflict",
            f"{len(conflicts)} source trace IDs carry conflicting replay payloads.",
            {"conflicting_ids": len(conflicts), "duplicate_rows": duplicate_rows},
        )
    if unclustered_rows and (clustered_rows or (config is not None and config.require_cluster_key)):
        raise SelectionError(
            "cluster_identity_missing",
            f"{unclustered_rows} eligible traces have no cluster identity.",
            {"missing": unclustered_rows, "with_cluster": clustered_rows},
        )
    scope = (
        " One seeded representative per cohort and cluster. Rates describe sampled turns only."
        if clustered_rows
        else ""
    )
    findings = [
        make_decision_finding(
            "source_identity_accounting",
            message=(
                f"Scanned {scanned} rows, dropped {duplicate_rows} duplicate rows, and retained "
                f"{sum(units.values())} eligible evidence units before cohort limits.{scope}"
            ),
            details={
                "scanned": scanned,
                "duplicates": duplicate_rows,
                "conflicting_ids": 0,
                "eligible_units": sum(units.values()),
                "clustered": bool(clustered_rows),
            },
        )
    ]
    for cohort, sample in samples.items():
        if config is None:
            findings.append(
                make_decision_finding(
                    "cohort_identity_accounting",
                    message=f"{cohort} retained {len(sample)} evidence units from {matches[cohort]} eligible traces.",
                    details={
                        "cohort": cohort,
                        "eligible_traces": matches[cohort],
                        "effective_units": len(sample),
                    },
                )
            )
            continue
        sample.sort(key=lambda item: item[0])
        method = "seeded unit reservoir" if cohort == "baseline" else "source order"
        limit = configs[cohort].limit
        has_filter = configs[cohort].filter is not None
        excluded = filtered_out[cohort]
        matched = matches[cohort]
        eligible = units[cohort]
        distinct = matched + excluded
        filter_scope = (
            f"tag filter excluded {excluded} of {distinct} distinct trace{'s' if distinct != 1 else ''}"
            if has_filter
            else "no tag filter"
        )
        selected_ids = [trace.trace_id for _, trace in sample]
        findings.append(
            make_decision_finding(
                "cohort_selection_applied",
                message=(
                    f"{cohort}: {filter_scope}. "
                    f"{matched} matching trace{'s' if matched != 1 else ''}. "
                    f"Selected {len(sample)} of {eligible} eligible unit{'s' if eligible != 1 else ''} "
                    f"by {method} (limit {limit}, source traces scanned {scanned})."
                ),
                details={
                    "cohort": cohort,
                    "selected": len(sample),
                    "tag_filter_applied": has_filter,
                    "distinct_traces": distinct,
                    "filtered_out": excluded,
                    "matched": matched,
                    "eligible_units": eligible,
                    "effective_units": len(sample),
                    "limit": limit,
                    "method": method,
                    "source_traces_scanned": scanned,
                    "selected_ids_sha256": hashlib.sha256(
                        canonical_json_bytes(selected_ids)
                    ).hexdigest(),
                },
            )
        )

    ordered = sorted((item for sample in samples.values() for item in sample), key=lambda x: x[0])
    return [trace for _, trace in ordered], findings
