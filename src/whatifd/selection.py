"""Select traces from a bounded source snapshot before any replay or scoring."""

from __future__ import annotations

import hashlib
import random
from collections.abc import Generator, Iterator

from whatifd.adapters.protocols import RawTrace
from whatifd.config import SelectionConfig
from whatifd.decision.finding_codes import make_decision_finding
from whatifd.serialization.canonical import canonical_json_bytes
from whatifd.types.finding import DecisionFinding


class SelectionScanLimitError(Exception):
    def __init__(self, limit: int) -> None:
        super().__init__(f"Source emitted more than selection.max_source_traces ({limit}).")
        self.limit = limit


def _matches_filter(trace: RawTrace, tag_filter: str | None) -> bool:
    if tag_filter is None:
        return True
    tags = trace.metadata.get("tags")
    label = tag_filter.removeprefix("tag:")
    return isinstance(tags, (list, tuple)) and any(
        isinstance(tag, str) and tag == label for tag in tags
    )


def select_traces(
    traces: Iterator[RawTrace], config: SelectionConfig
) -> tuple[list[RawTrace], list[DecisionFinding]]:
    """Keep the first matching failures and a seeded sample of matching baselines.

    The baseline reservoir is sampled over the complete ordered source snapshot.
    One extra read distinguishes a snapshot at the scan limit from an incomplete
    one. Both cohorts retain source order for replay, and only selected payloads
    are retained by this stage.
    """
    configs = {"baseline": config.baseline_cohort}
    if config.failure_cohort is not None:
        configs["failure"] = config.failure_cohort
    samples: dict[str, list[tuple[int, RawTrace]]] = {name: [] for name in configs}
    matches = dict.fromkeys(configs, 0)
    rng = random.Random(config.seed)
    scanned = 0

    try:
        for index, trace in enumerate(traces):
            if index == config.max_source_traces:
                raise SelectionScanLimitError(config.max_source_traces)
            scanned += 1
            cohort = trace.cohort
            spec = configs.get(cohort)
            if spec is None or not _matches_filter(trace, spec.filter):
                continue
            matches[cohort] += 1
            sample = samples[cohort]
            if len(sample) < spec.limit:
                sample.append((index, trace))
            elif cohort == "baseline":
                slot = rng.randrange(matches[cohort])
                if slot < spec.limit:
                    sample[slot] = (index, trace)
    finally:
        if isinstance(traces, Generator):
            traces.close()

    findings: list[DecisionFinding] = []
    for cohort, sample in samples.items():
        sample.sort(key=lambda item: item[0])
        method = "seeded reservoir" if cohort == "baseline" else "source order"
        limit = configs[cohort].limit
        selected_ids = [trace.trace_id for _, trace in sample]
        findings.append(
            make_decision_finding(
                "cohort_selection_applied",
                message=(
                    f"{cohort}: selected {len(sample)} of {matches[cohort]} matching traces "
                    f"by {method} (limit {limit}, source traces scanned {scanned})."
                ),
                details={
                    "cohort": cohort,
                    "selected": len(sample),
                    "matched": matches[cohort],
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
