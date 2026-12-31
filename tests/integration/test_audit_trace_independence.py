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


def _turns(sessions: int, cohort: str = "baseline") -> list[StubTraceSpec]:
    return [
        StubTraceSpec(
            f"{cohort}-{session}-{turn}",
            "prompt",
            "original",
            cohort=cohort,
            cluster_key=f"session-{session}",
        )
        for session in range(sessions)
        for turn in ("easy", "hard")
    ]


def test_reversing_session_turns_cannot_hide_regressions() -> None:
    specs = _turns(100)
    floor = TrustFloor()
    policy = DecisionPolicy()
    runtime = replace(
        _default_runtime(floor=floor, policy=policy), experiment_shape="regression_check"
    )

    def evaluate(rows, seed):
        selected = []

        def delta(trace):
            selected.append(trace.trace_id)
            return -1.0 if trace.trace_id.endswith("hard") else 0.0

        report = run_pipeline(
            StubTraceSource(specs=rows),
            delta_fn=delta,
            floor=floor,
            policy=policy,
            runtime=replace(runtime, selection_seed=seed),
            methodology=_default_methodology(),
            cache_summary=_default_cache_summary(),
        )
        return selected, report

    forward, report = evaluate(specs, 42)
    backward, reverse_report = evaluate(specs[::-1], 42)
    assert report.verdict_state == reverse_report.verdict_state == "dont_ship"
    assert forward == backward[::-1]
    assert len(forward) == len({tid.rsplit("-", 1)[0] for tid in forward}) == 100
    assert 0 < report.cohort_results[0].regressed_count < 100
    assert evaluate(specs, 77)[0] != forward
    assert "seeded" in report.methodology.bootstrap.assumptions[0].lower()


def test_cluster_limits_count_sessions_and_ignore_later_evicted_turns() -> None:
    from whatifd.selection import select_traces

    specs = _turns(40) + _turns(40, "failure")
    config = SelectionConfig(
        seed=17,
        baseline_cohort=CohortSelectionConfig(limit=7),
        failure_cohort=CohortSelectionConfig(limit=4),
    )

    def select(rows):
        result, findings = select_traces((x.to_raw_trace() for x in rows), config)
        assert all(
            f.details["eligible_units"] == 40
            for f in findings
            if f.code == "cohort_selection_applied"
        )
        return [r.trace_id for r in result]

    # All second turns arrive after the baseline reservoir is full.
    interleaved = specs[::2] + specs[1::2]
    selected = select(interleaved)
    assert set(selected) == set(select(specs[1::2] + specs[::2]))
    assert set(selected) == set(select(specs + specs))
    assert selected == [s.trace_id for s in interleaved if s.trace_id in selected]
    units = {tid.rsplit("-", 1)[0] for tid in selected}
    assert len(units) == len(selected) == 11
    assert {u for u in units if u.startswith("failure-")} == {f"failure-{i}" for i in range(4)}
    assert units == {tid.rsplit("-", 1)[0] for tid in select(specs[::2])}


def test_seeded_representative_uses_only_eligible_turns() -> None:
    import hashlib
    import json

    from whatifd.selection import select_traces

    specs = _turns(20)
    rows = [s.to_raw_trace() for s in specs]
    for i, trace in enumerate(rows):
        if i > 0:
            rows[i] = trace.model_copy(update={"metadata": {"tags": ["eligible"]}})
    for seed in (0, 7, 1234):
        config = SelectionConfig(
            seed=seed, baseline_cohort=CohortSelectionConfig(limit=20, filter="tag:eligible")
        )
        result, _ = select_traces(iter(rows), config)
        expected = [rows[1].trace_id]
        for i in range(2, len(rows), 2):
            pair = [r.trace_id for r in rows[i : i + 2]]
            ranks = {
                tid: hashlib.sha256(
                    json.dumps([seed, tid], separators=(",", ":")).encode()
                ).digest()
                for tid in pair
            }
            expected.append(min(pair, key=ranks.__getitem__))
        assert [r.trace_id for r in result] == expected


def test_tag_filter_scope_is_per_cohort_before_session_sampling() -> None:
    from whatifd.selection import select_traces

    rows = [s.to_raw_trace() for s in _turns(4) + _turns(3, "failure")]
    for trace in rows[:6]:
        trace.metadata["tags"] = ["private-segment"]
    config = SelectionConfig(
        baseline_cohort=CohortSelectionConfig(limit=2, filter="tag:private-segment"),
        failure_cohort=CohortSelectionConfig(limit=2),
    )
    _, findings = select_traces(iter(rows + rows), config)
    baseline, failure = [f for f in findings if f.code == "cohort_selection_applied"]
    assert "private-segment" not in repr(findings)
    assert "tag filter excluded 2 of 8 distinct traces" in baseline.message
    assert "no tag filter" in failure.message
    assert baseline.details["tag_filter_applied"] is True
    assert failure.details["tag_filter_applied"] is False
    keys = ("distinct_traces", "filtered_out", "matched", "eligible_units", "selected")
    assert [baseline.details[k] for k in keys] == [8, 2, 6, 3, 2]
    assert [failure.details[k] for k in keys] == [6, 0, 6, 3, 2]
    assert "6 matching traces" in baseline.message
    assert "2 of 3 eligible units" in baseline.message

    # A configured filter still scopes the claim when every observed trace matches.
    _, matching = select_traces(iter(rows[:6]), config)
    scoped = next(f for f in matching if f.code == "cohort_selection_applied")
    assert scoped.details["tag_filter_applied"] is True
    assert "tag filter excluded 0 of 6 distinct traces" in scoped.message
