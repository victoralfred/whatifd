"""Phase 10.4 end-to-end CLI smoke: `whatifd fork` runs through.

Constructs a minimal whatifd config (stub source + stub scorer +
test-fixture runner), invokes the typer CLI via `CliRunner`, and
asserts the exit code, stderr/stdout, and that the JSON+Markdown
artifacts were written. This is the proof that the CLI dispatcher
in `src/whatifd/cli.py::_run_fork_pipeline` actually wires the
factory + loader + delta_fn + run_pipeline + render path
end-to-end, not just compiles.
"""

from __future__ import annotations

import hashlib
import json
import math
import sys
import textwrap
import types
from pathlib import Path
from threading import Event
from time import sleep

import pytest
import yaml
from typer.testing import CliRunner

import whatifd.adapters
from whatifd.adapters.stub import StubScorer, StubTraceSource, StubTraceSpec
from whatifd.cli import EXIT_INCONCLUSIVE_OR_SETUP_FAILURE, app
from whatifd.contract import ReplayConfig, ReplayOutput, ToolCache, TraceInput
from whatifd.deadlines import remaining_seconds

_RUNNER_FIXTURE_MODULE = "_whatif_cli_fork_e2e_fixture"


@pytest.fixture(autouse=True)
def _register_runner_fixture() -> None:
    """Register an in-memory module the test config's
    `target.runner = python:<module>:run` resolves to."""
    module = types.ModuleType(_RUNNER_FIXTURE_MODULE)

    def run(
        trace_input: TraceInput,
        config: ReplayConfig,
        tool_cache: ToolCache,
    ) -> ReplayOutput:
        _ = (trace_input, config, tool_cache)
        return ReplayOutput(text="e2e-stub", tool_spans=[], metadata={})

    module.run = run  # type: ignore[attr-defined]
    sys.modules[_RUNNER_FIXTURE_MODULE] = module
    yield
    sys.modules.pop(_RUNNER_FIXTURE_MODULE, None)


def _write_config(tmp_path: Path) -> Path:
    cfg = textwrap.dedent(
        f"""\
        source:
          adapter: stub
        target:
          runner: python:{_RUNNER_FIXTURE_MODULE}:run
        selection:
          failure_cohort:
            limit: 5
          baseline_cohort:
            limit: 5
        change:
          system_prompt: e2e test prompt
        scorer:
          adapter: stub
        decision: {{}}
        reporting:
          profile: default
        timeouts:
          replay_seconds: 5.0
          score_seconds: 5.0
        """
    )
    path = tmp_path / "whatifd.config.yaml"
    path.write_text(cfg, encoding="utf-8")
    return path


def _patch_source(monkeypatch: pytest.MonkeyPatch, *, baseline: int, failure: int = 0) -> None:
    specs = [
        StubTraceSpec(f"{cohort}-{i}", f"fixture {cohort} {i}", "original", cohort=cohort)
        for cohort, size in (("baseline", baseline), ("failure", failure))
        for i in range(size)
    ]
    monkeypatch.setattr(whatifd.adapters, "build_trace_source", lambda _cfg: StubTraceSource(specs))


def _fork_json(tmp_path: Path, cfg_path: Path) -> tuple[int, dict]:
    report_path = tmp_path / "verdict.json"
    result = CliRunner().invoke(
        app,
        [
            "fork",
            "--config",
            str(cfg_path),
            "--output-json",
            str(report_path),
            "--output-md",
            str(tmp_path / "verdict.md"),
        ],
    )
    assert report_path.is_file(), (result.output, result.exception)
    return result.exit_code, json.loads(report_path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("stage", ["ingest", "replay", "score", "run"])
def test_fork_deadlines_reject_late_results_and_stop_starting_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    _patch_source(monkeypatch, baseline=5, failure=5)
    calls: list[str] = []
    release = Event()
    finished = Event()
    timeout = 0.6 if stage == "run" else 0.1
    configured_stage = "score" if stage == "run" else stage

    def finish_late(call_stage: str) -> None:
        calls.append(call_stage)
        if call_stage == configured_stage:
            budget = remaining_seconds()
            assert budget is not None and 0 < budget <= timeout
            try:
                release.wait(timeout=3)
            finally:
                finished.set()

    original_iter = StubTraceSource.iter_traces
    original_score = StubScorer.score

    def source_iter(self):
        finish_late("ingest")
        yield from original_iter(self)

    def replay(
        trace_input: TraceInput, config: ReplayConfig, tool_cache: ToolCache
    ) -> ReplayOutput:
        finish_late("replay")
        return ReplayOutput(text="late replay")

    def score(self, case):
        finish_late("score")
        return original_score(self, case)

    monkeypatch.setattr(StubTraceSource, "iter_traces", source_iter)
    monkeypatch.setattr(sys.modules[_RUNNER_FIXTURE_MODULE], "run", replay)
    monkeypatch.setattr(StubScorer, "score", score)
    cfg_path = _write_config(tmp_path)
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    cfg["timeouts"][f"{stage}_seconds"] = timeout
    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")

    try:
        code, report = _fork_json(tmp_path, cfg_path)
        assert not finished.is_set()
    finally:
        release.set()
        assert finished.wait(timeout=2)

    assert code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
    assert report["verdict_state"] == "inconclusive"
    [failure] = report["failures"]
    assert failure["code"] == "execution_deadline_exceeded"
    assert failure["details"] == {"timeout_stage": stage, "timeout_seconds": timeout}
    order = ["ingest", "replay", "score"]
    assert calls == order[: order.index(configured_stage) + 1]


def test_fork_applies_each_cohort_limit_before_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_source(monkeypatch, baseline=8, failure=9)
    replayed: list[str] = []

    def run(trace_input: TraceInput, config: ReplayConfig, tool_cache: ToolCache) -> ReplayOutput:
        replayed.append(trace_input.user_message)
        return ReplayOutput(text="candidate")

    monkeypatch.setattr(sys.modules[_RUNNER_FIXTURE_MODULE], "run", run)
    cfg_path = _write_config(tmp_path)
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    cfg["selection"]["failure_cohort"]["limit"] = 6
    cfg["selection"]["seed"] = 23
    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")

    _, report = _fork_json(tmp_path, cfg_path)
    counts = {cohort["name"]: cohort["selected"] for cohort in report["cohort_results"]}
    assert counts == {"baseline": 5, "failure": 6}
    assert sum("baseline" in message for message in replayed) == 5
    assert [message for message in replayed if "failure" in message] == [
        f"fixture failure {i}" for i in range(6)
    ]
    assert report["runtime"]["selection_seed"] == 23
    baseline, failure = [
        finding["details"]
        for finding in report["decision_findings"]
        if finding["code"] == "cohort_selection_applied"
    ]
    assert (baseline["matched"], failure["matched"]) == (8, 9)
    for details in (baseline, failure):
        assert details["tag_filter_applied"] is False
        assert details["filtered_out"] == 0
        assert details["distinct_traces"] == details["matched"]
    assert len(baseline["selected_ids_sha256"]) == 64

    first_replays = replayed[:]
    replayed.clear()
    _, same_report = _fork_json(tmp_path, cfg_path)
    assert replayed == first_replays
    assert same_report["decision_findings"] == report["decision_findings"]


def test_fork_applies_tag_filter_before_limit_and_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        whatifd.adapters, "build_scorer", lambda _cfg: StubScorer(score_fn=lambda _: 0.5)
    )
    traces = [
        StubTraceSpec(f"baseline-{i}", f"fixture {i}", "original", cohort="baseline").to_raw_trace()
        for i in range(8)
    ]
    for i, trace in enumerate(traces):
        trace.metadata["tags"] = ["fixture-match" if i >= 6 else "other"]
    source = types.SimpleNamespace(
        iter_traces=lambda: iter(traces),
        adapter_metadata=StubTraceSource([]).adapter_metadata,
    )
    monkeypatch.setattr(whatifd.adapters, "build_trace_source", lambda _cfg: source)

    cfg_path = _write_config(tmp_path)
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    cfg["experiment_shape"] = "regression_check"
    del cfg["selection"]["failure_cohort"]
    cfg["selection"]["baseline_cohort"] = {"limit": 5, "filter": "tag:fixture-match"}
    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")

    exit_code, report = _fork_json(tmp_path, cfg_path)
    assert exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
    (cohort,) = report["cohort_results"]
    assert cohort["selected"] == 2
    assert cohort["scored"] == 2

    def check_filter(report, excluded):
        (details,) = [
            f["details"]
            for f in report["decision_findings"]
            if f["code"] == "cohort_selection_applied"
        ]
        assert details["tag_filter_applied"] is True
        assert details["filtered_out"] == excluded
        assert details["distinct_traces"] == details["matched"] + excluded == 8
        markdown = (tmp_path / "verdict.md").read_text()
        assert f"tag filter excluded {excluded} of 8 distinct traces" in markdown
        for secret in ("fixture-match", "tag:absent"):
            assert secret not in markdown
            assert secret not in json.dumps(report)

    check_filter(report, 6)
    cfg["selection"]["baseline_cohort"]["filter"] = "tag:absent"
    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    exit_code, report = _fork_json(tmp_path, cfg_path)
    assert exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
    assert report["cohort_results"] == []
    check_filter(report, 8)
    assert any(
        finding["code"] == "required_cohort_absent" for finding in report["decision_findings"]
    )


def test_fork_aborts_over_budget_source_before_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observed: list[int] = []

    def traces():
        for i in range(10):
            observed.append(i)
            yield StubTraceSpec(f"b-{i}", "fixture", "original", cohort="baseline").to_raw_trace()

    def run(*_args):
        pytest.fail("replay started before selection completed")

    monkeypatch.setattr(
        whatifd.adapters,
        "build_trace_source",
        lambda _cfg: types.SimpleNamespace(
            iter_traces=traces,
            adapter_metadata=StubTraceSource([]).adapter_metadata,
        ),
    )
    monkeypatch.setattr(sys.modules[_RUNNER_FIXTURE_MODULE], "run", run)
    cfg_path = _write_config(tmp_path)
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    cfg["selection"]["max_source_traces"] = 5
    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")

    exit_code, report = _fork_json(tmp_path, cfg_path)
    assert exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
    assert observed == list(range(6))
    assert report["cohort_results"] == []
    (failure,) = report["failures"]
    assert failure["code"] == "selection_scan_limit_exceeded"
    assert failure["stage"] == "selection"
    assert failure["details"] == {"limit": 5}


def test_fork_reports_langfuse_sdk_setup_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider_detail = "PRIVATE_LANGFUSE_SDK_SETUP_FIXTURE"

    def fail_sdk_setup(**_kwargs: object) -> None:
        raise ValueError(provider_detail)

    def run(*_args):
        pytest.fail("replay started despite failed SDK initialization")

    monkeypatch.setattr("langfuse.Langfuse", fail_sdk_setup)
    monkeypatch.setattr(sys.modules[_RUNNER_FIXTURE_MODULE], "run", run)
    monkeypatch.setenv("LANGFUSE_HOST", "https://langfuse.invalid")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-fixture")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-fixture")
    cfg_path = _write_config(tmp_path)
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    cfg["source"]["adapter"] = "langfuse"
    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")

    exit_code, report = _fork_json(tmp_path, cfg_path)
    assert exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE == 2
    assert report["verdict_state"] == "inconclusive"
    assert not report["cohort_results"]
    (failure,) = report["failures"]
    assert failure["code"] == "source_snapshot_unavailable"
    assert failure["details"] == {"reason": "client_setup", "exception_type": "ValueError"}
    assert "Check LANGFUSE_HOST" in failure["message"]
    assert provider_detail not in (tmp_path / "verdict.json").read_text(encoding="utf-8")
    assert provider_detail not in (tmp_path / "verdict.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("invalid", [True, False, float("nan"), float("inf"), float("-inf"), 1.01])
def test_fork_rejects_invalid_paired_scores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid: float | bool
) -> None:
    _patch_source(monkeypatch, baseline=100)

    def score(_case):
        return types.SimpleNamespace(value=invalid, explanation="fixture")

    monkeypatch.setattr(sys.modules[_RUNNER_FIXTURE_MODULE], "score", score, raising=False)
    cfg_path = _write_config(tmp_path)
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    cfg["experiment_shape"] = "regression_check"
    cfg["selection"] = {"baseline_cohort": {"limit": 100}}
    cfg["scorer"] = {
        "adapter": "inspect_ai",
        "score_fn": f"python:{_RUNNER_FIXTURE_MODULE}:score",
        "judge_provider": "test-judge-provider",
        "judge_model_id": "test-judge",
        "rubric_id": "test-rubric",
        "rubric_text": "Return a normalized paired score delta.",
    }
    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")

    exit_code, report = _fork_json(tmp_path, cfg_path)
    assert exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
    assert report["verdict_state"] == "inconclusive"
    assert report["methodology"]["primary_metric"] == "paired_delta"
    assert report["methodology"]["judge"]["judge_model"] == "unavailable"
    (cohort,) = report["cohort_results"]
    assert cohort["selected"] == 100
    assert cohort["replayed"] == 100
    assert cohort["scored"] == 0
    assert cohort["unchanged_count"] == 0
    assert cohort["median_delta"] is None
    assert cohort["ci_computable"] is False
    assert len(report["failures"]) == 100
    assert {failure["code"] for failure in report["failures"]} == {"scorer_invalid_output"}
    assert {failure["details"]["provider"] for failure in report["failures"]} == {"inspect_ai"}
    markdown = (tmp_path / "verdict.md").read_text()
    assert "100 rejected scores" in markdown
    assert "finite paired delta" in markdown


def test_whatif_fork_e2e_setup_failure_no_traces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end: stub source + stub scorer + fixture runner,
    config validates, two-affirmation passes (default profile),
    pipeline runs, but the stub source yields zero traces (factory
    default per the documented behavior in PR #68's CHANGELOG).

    Floor failure on both required cohorts → Inconclusive (exit 2).
    Pin this so a future change to the stub-source default
    (e.g., adding fixtures) shifts the verdict and surfaces
    deliberately, not silently.
    """
    monkeypatch.chdir(tmp_path)
    cfg_path = _write_config(tmp_path)
    runner = CliRunner()
    result = runner.invoke(app, ["fork", "--config", str(cfg_path)])
    assert result.exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE, (
        result.exit_code,
        result.stdout,
        result.stderr if hasattr(result, "stderr") else "",
    )
    # Artifacts written to ./reports/.
    reports_dir = tmp_path / "reports"
    assert reports_dir.is_dir()
    (bundle,) = tuple(reports_dir.iterdir())
    assert {path.name for path in bundle.iterdir()} == {"report.json", "report.md", "manifest.json"}


def test_whatif_fork_e2e_filesystem_write_failure_no_stack_trace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-1.3: filesystem write failures (read-only dir, ENOSPC,
    PermissionError) must surface as a structured operator message +
    setup-failure exit code, never a raw Python stack trace.

    Pre-fix, `report_md_path.parent.mkdir` / `write_bytes` /
    `write_text` ran outside any try/except, so a `PermissionError`
    propagated past the dispatcher's cardinal-#1 boundary.

    Simulated by monkeypatching `Path.mkdir` to raise PermissionError.
    """
    monkeypatch.chdir(tmp_path)
    cfg_path = _write_config(tmp_path)

    real_mkdir = Path.mkdir

    def _raise_permission_error(self, *args: object, **kwargs: object) -> None:  # type: ignore[no-untyped-def]
        if self.name == "reports":
            raise PermissionError(13, "Permission denied", str(self))
        return real_mkdir(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "mkdir", _raise_permission_error)

    runner = CliRunner()
    result = runner.invoke(app, ["fork", "--config", str(cfg_path)])
    assert result.exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
    combined = (result.stdout or "") + (result.output or "")
    assert "Traceback" not in combined, combined
    assert "failed to write report artifacts" in combined
    assert "PermissionError" in combined


def test_whatif_fork_e2e_output_flags_write_exact_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#93: --output-json / --output-md write to the EXACT paths given
    (parents created), not the dated ./reports/ default — so CI never has
    to discover the path."""
    monkeypatch.chdir(tmp_path)
    cfg_path = _write_config(tmp_path)
    out_json = tmp_path / "ci" / "verdict.json"
    out_md = tmp_path / "ci" / "verdict.md"
    out_json.parent.mkdir()
    out_json.write_text("previous report", encoding="utf-8")
    out_json.chmod(0o644)
    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "fork",
            "--config",
            str(cfg_path),
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ],
    )
    assert result.exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
    assert out_json.is_file(), result.output
    assert out_md.is_file(), result.output
    if sys.platform != "win32":
        assert out_json.stat().st_mode & 0o777 == 0o600
        assert out_md.stat().st_mode & 0o777 == 0o600
    # The dated default location must NOT be used when flags are given.
    assert not (tmp_path / "reports").exists()


def test_whatif_fork_e2e_print_paths_emits_json_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#93: --print-paths emits a single JSON object {report_json,
    report_md, verdict} to stdout (no human 'report written' line), and the
    paths reflect any --output-* overrides."""
    import json

    monkeypatch.chdir(tmp_path)
    cfg_path = _write_config(tmp_path)
    out_json = tmp_path / "ci" / "r.json"
    out_md = tmp_path / "ci" / "r.md"
    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "fork",
            "--config",
            str(cfg_path),
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
            "--print-paths",
        ],
    )
    assert result.exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
    combined = (result.stdout or "") + (result.output or "")
    assert "report written to" not in combined, combined
    # The last non-empty stdout line is the JSON object.
    line = [ln for ln in combined.splitlines() if ln.strip()][-1]
    payload = json.loads(line)
    bundle_dir = Path(payload.pop("bundle_dir"))
    assert (bundle_dir / "manifest.json").is_file()
    assert payload == {
        "report_json": str(out_json),
        "report_md": str(out_md),
        "verdict": "inconclusive",
    }


def test_whatif_fork_e2e_print_paths_default_locations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without overrides, the published paths point into one complete run directory."""
    import json

    monkeypatch.chdir(tmp_path)
    cfg_path = _write_config(tmp_path)
    runner = CliRunner()
    result = runner.invoke(app, ["fork", "--config", str(cfg_path), "--print-paths"])
    combined = (result.stdout or "") + (result.output or "")
    line = [ln for ln in combined.splitlines() if ln.strip()][-1]
    payload = json.loads(line)
    assert payload["report_json"].endswith(".json")
    assert payload["report_md"].endswith(".md")
    assert "reports/whatifd-fork-" in payload["report_json"]
    assert Path(payload["report_json"]).parent == Path(payload["bundle_dir"])
    # And the file the JSON names actually exists.
    assert Path(payload["report_json"]).is_file()


def _forensic_reporting() -> dict:
    return {
        "profile": "forensic",
        "forensic_acknowledgment": {
            "accepted_by": "fixture",
            "accepted_at": "2026-12-20T00:00:00Z",
            "reason": "verify the audit bundle",
        },
    }


def test_fork_reports_executed_judge_and_verifies_forensic_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("whatifd_inspect_ai")
    monkeypatch.chdir(tmp_path)
    specimens = [
        StubTraceSpec(f"PRIVATE_ID_{i}", "PRIVATE_ORIGINAL_INPUT", "original", cohort="baseline")
        for i in range(80)
    ]
    monkeypatch.setattr(
        whatifd.adapters, "build_trace_source", lambda _: StubTraceSource(specimens)
    )
    calls = []

    def score(case):
        if not calls:
            sleep(0.035)
        calls.append(case.trace_id)
        return types.SimpleNamespace(value=0.125, explanation="PRIVATE_JUDGE_REASON")

    monkeypatch.setattr(sys.modules[_RUNNER_FIXTURE_MODULE], "score", score, raising=False)
    cfg_path = _write_config(tmp_path)
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    cfg["experiment_shape"] = "regression_check"
    cfg["selection"] = {"baseline_cohort": {"limit": 80}}
    cfg["decision"] = {"practical_delta_epsilon": 0.0509}
    cfg["scorer"] = {
        "adapter": "inspect_ai",
        "score_fn": f"python:{_RUNNER_FIXTURE_MODULE}:score",
        "judge_provider": "offline-fixture",
        "judge_model_id": "fixture-model",
        "judge_model_snapshot": "fixture-snapshot",
        "rubric_id": "fixture-rubric",
        "metric_id": "order_exact_match",
        "rubric_text": "PRIVATE_RUBRIC_TEXT",
        "cache_mode": "on",
    }
    cfg["reporting"] = _forensic_reporting()
    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    runner = CliRunner()
    result = runner.invoke(
        app, ["fork", "--config", str(cfg_path), "--profile", "forensic", "--print-paths"]
    )
    assert result.exit_code == 0, (result.output, result.exception)
    paths = json.loads(result.stdout)
    directory = Path(paths["bundle_dir"])
    report = json.loads(Path(paths["report_json"]).read_bytes())
    methodology = report["methodology"]
    judge = methodology["judge"]
    assert len(calls) == 80
    assert report["runtime"]["duration_ms"] >= 35
    assert report["runtime"]["started_at"] < report["runtime"]["finished_at"]
    assert "whatifd" in report["runtime"]["environment"]["dependencies"]
    assert judge["judge_provider"] == "offline-fixture"
    assert judge["judge_model"] == "fixture-model"
    assert judge["judge_model_version"] == "fixture-snapshot"
    assert len(judge["rubric_hash"]) == 64
    assert judge["rendered_prompt_hash"] == "unavailable"
    assert judge["scorer_cache_enabled"] is False
    assert judge["scorer_cache_mode"] == report["cache_summary"]["mode"] == "off"
    assert any("scorer.cache_mode=on" in item for item in methodology["limitations"])
    assert methodology["cohorts"] == ["baseline"]
    assert methodology["primary_metric"] == "order_exact_match"
    assert methodology["primary_endpoints"] == [
        "baseline.order_exact_match.non_regression_below_threshold",
        "baseline.order_exact_match.severe_regression",
    ]
    assert {e["metric"] for e in report["decision_policy"]["primary_endpoints"]} == {
        "order_exact_match"
    }
    rates = [f for f in report["decision_findings"] if f["code"] == "endpoint_rate_bound"]
    assert len(rates) == 2
    assert all(f["details"]["metric"] == "order_exact_match" for f in rates)
    markdown = Path(paths["report_md"]).read_text()
    assert "Primary metric: order_exact_match" in markdown
    assert "faithfulness" not in markdown
    assert methodology["effect_size"]["practical_delta"] == "0.0509"

    manifest_path = directory / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    evidence_path = directory / "evidence.json"
    evidence = json.loads(evidence_path.read_bytes())
    assert manifest["requested_scorer_cache_mode"] == "on"
    assert len(manifest["snapshot_commitment"]) == 64
    assert manifest["runner"]["fingerprint_scope"] == "python_module"
    assert len(manifest["runner"]["sha256"]) == 64
    assert evidence["evaluation_complete"]
    assert evidence["observations"][0]["sequence"] == 1
    assert evidence["observations"][-1]["sequence"] == 80
    for path in directory.iterdir():
        assert b"PRIVATE_" not in path.read_bytes()
    verify = runner.invoke(
        app, ["verify-bundle", "--expected-verdict", "ship", "--", str(directory)]
    )
    assert verify.exit_code == 0, (verify.output, verify.exception)

    # Even if the manifest digest is updated, the altered evidence must
    # reproduce the published decision and counts during offline verification.
    evidence["observations"][0]["delta"] = -0.75
    evidence_path.write_text(json.dumps(evidence), encoding="utf-8")
    manifest["sha256"]["evidence.json"] = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    verify = runner.invoke(app, ["verify-bundle", str(directory)])
    assert verify.exit_code == 2, verify.output
    assert "do not reproduce" in verify.output


@pytest.mark.parametrize("alias", ["same", "relative", "symlink", "hardlink"])
def test_fork_rejects_aliased_paths_before_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, alias: str
) -> None:
    monkeypatch.chdir(tmp_path)
    cfg_path = _write_config(tmp_path)
    original = tmp_path / "existing.json"
    original.write_text("previous report", encoding="utf-8")
    if alias == "same":
        other = original
    elif alias == "relative":
        other = Path(original.name)
    else:
        other = tmp_path / "alias.md"
        if alias == "symlink":
            other.symlink_to(original)
        else:
            other.hardlink_to(original)
    result = CliRunner().invoke(
        app,
        [
            "fork",
            "--config",
            str(cfg_path),
            "--output-json",
            str(original),
            "--output-md",
            str(other),
            "--print-paths",
        ],
    )
    assert result.exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
    assert not result.stdout.strip()
    assert original.read_text() == "previous report"
    assert other.read_text() == "previous report"
    assert not list(tmp_path.glob("whatifd-fork-*"))


def test_whatif_fork_e2e_experiment_shape_threaded_to_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #84 end-to-end: `experiment_shape: regression_check` in
    YAML reaches the wire-format report's top-level
    `experiment_shape` field via RunManifest → run_pipeline →
    project_to_report_v01. WhatifConfig acceptance alone
    (TestExperimentShapeConfig) is necessary but not sufficient — a
    config field that's accepted but not threaded is a silent-zero
    bug. This test pins the full CLI → JSON-on-disk path.
    """
    import json

    monkeypatch.chdir(tmp_path)
    cfg = textwrap.dedent(
        f"""\
        source:
          adapter: stub
        target:
          runner: python:{_RUNNER_FIXTURE_MODULE}:run
        selection:
          baseline_cohort:
            limit: 5
        change:
          system_prompt: e2e regression-check test
        scorer:
          adapter: stub
        decision: {{}}
        reporting:
          profile: default
        timeouts:
          replay_seconds: 5.0
          score_seconds: 5.0
        experiment_shape: regression_check
        """
    )
    cfg_path = tmp_path / "whatifd.config.yaml"
    cfg_path.write_text(cfg, encoding="utf-8")

    runner = CliRunner()
    result = runner.invoke(app, ["fork", "--config", str(cfg_path)])
    # Stub source yields zero traces → Inconclusive (exit 2). The
    # interesting bit is the JSON-on-disk, not the verdict.
    assert result.exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE

    # Read the emitted JSON report and assert the experiment_shape
    # field made it through CLI → cfg → manifest → pipeline →
    # projection → wire shape.
    json_files = sorted((tmp_path / "reports").glob("*/report.json"))
    assert json_files, "no JSON report emitted"
    report = json.loads(json_files[-1].read_text(encoding="utf-8"))
    assert report["experiment_shape"] == "regression_check"


def test_whatif_fork_e2e_default_experiment_shape_is_failure_rescue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Back-compat: a config WITHOUT experiment_shape (v0.1 shape)
    emits `experiment_shape: failure_rescue` in the wire report."""
    import json

    monkeypatch.chdir(tmp_path)
    cfg_path = _write_config(tmp_path)  # _write_config uses no experiment_shape key
    runner = CliRunner()
    result = runner.invoke(app, ["fork", "--config", str(cfg_path)])
    assert result.exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE

    json_files = sorted((tmp_path / "reports").glob("*/report.json"))
    assert json_files
    report = json.loads(json_files[-1].read_text(encoding="utf-8"))
    assert report["experiment_shape"] == "failure_rescue"


def test_whatif_fork_e2e_unknown_adapter_setup_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bogus `source.adapter` produces exit 2 + setup-failure
    stderr from the adapter factory, NOT a stack trace.
    Cardinal #1 at the CLI boundary."""
    monkeypatch.chdir(tmp_path)
    cfg = textwrap.dedent(
        f"""\
        source:
          adapter: not_a_real_adapter
        target:
          runner: python:{_RUNNER_FIXTURE_MODULE}:run
        selection:
          failure_cohort:
            limit: 5
          baseline_cohort:
            limit: 5
        change:
          system_prompt: x
        scorer:
          adapter: stub
        decision: {{}}
        reporting:
          profile: default
        timeouts:
          replay_seconds: 5.0
          score_seconds: 5.0
        """
    )
    cfg_path = tmp_path / "whatifd.config.yaml"
    cfg_path.write_text(cfg, encoding="utf-8")
    runner = CliRunner()
    result = runner.invoke(app, ["fork", "--config", str(cfg_path)])
    assert result.exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
    # No artifacts written — pipeline never ran.
    assert not (tmp_path / "reports").exists()


def test_whatif_fork_e2e_bad_runner_target_setup_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A malformed `target.runner` reference produces exit 2 +
    runner-loader stderr from the loader, NOT a stack trace."""
    monkeypatch.chdir(tmp_path)
    cfg = textwrap.dedent(
        """\
        source:
          adapter: stub
        target:
          runner: not_a_python_ref
        selection:
          failure_cohort:
            limit: 5
          baseline_cohort:
            limit: 5
        change:
          system_prompt: x
        scorer:
          adapter: stub
        decision: {}
        reporting:
          profile: default
        timeouts:
          replay_seconds: 5.0
          score_seconds: 5.0
        """
    )
    cfg_path = tmp_path / "whatifd.config.yaml"
    cfg_path.write_text(cfg, encoding="utf-8")
    runner = CliRunner()
    result = runner.invoke(app, ["fork", "--config", str(cfg_path)])
    assert result.exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE


@pytest.mark.parametrize(
    "incompatibility", ["snapshot", "tool_attributes", "policy", "metric", "key"]
)
def test_experimental_diff_checks_bundle_compatibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, incompatibility: str
) -> None:
    monkeypatch.setattr(
        whatifd.adapters, "build_scorer", lambda _cfg: StubScorer(score_fn=lambda _: 0.5)
    )
    monkeypatch.chdir(tmp_path)
    key = "a7" * 32
    monkeypatch.setenv("WHATIFD_COMPARISON_KEY", key)
    from whatifd.contract import ToolSpan

    def snapshot(*, count: int = 5, revision: int = 1) -> None:
        def traces():
            for i in range(count):
                trace = StubTraceSpec(f"baseline-{i}", "fixture", "original", cohort="baseline")
                row = trace.to_raw_trace()
                row.tool_spans.append(
                    ToolSpan(name="retrieval", kind="retrieval", attributes={"revision": revision})
                )
                yield row

        monkeypatch.setattr(
            whatifd.adapters,
            "build_trace_source",
            lambda _cfg: types.SimpleNamespace(
                iter_traces=traces, adapter_metadata=StubTraceSource([]).adapter_metadata
            ),
        )

    snapshot()
    config_path = _write_config(tmp_path)
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    runner = CliRunner()

    def fork() -> Path:
        config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
        result = runner.invoke(app, ["fork", "--config", str(config_path), "--print-paths"])
        assert result.exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE, result.output
        path = Path(json.loads(result.stdout)["bundle_dir"])
        assert key not in (path / "manifest.json").read_text(encoding="utf-8")
        return path

    previous = fork()
    config["change"]["system_prompt"] = "a different candidate"
    comparable = fork()
    result = runner.invoke(app, ["diff", "--experiment", str(previous), str(comparable)])
    assert result.exit_code == 0, (result.output, result.exception)
    assert "Experimental comparison" in result.stdout

    if incompatibility == "snapshot":
        snapshot(count=6)
        reason = "Snapshot fingerprints differ"
    elif incompatibility == "tool_attributes":
        snapshot(revision=2)
        reason = "Snapshot fingerprints differ"
    elif incompatibility == "metric":
        config["scorer"]["metric_id"] = "different_metric"
        reason = "Scorer build or configuration differs"
    elif incompatibility == "policy":
        config["decision"]["practical_delta_epsilon"] = 0.1
        reason = "decision_policy"
    else:
        monkeypatch.delenv("WHATIFD_COMPARISON_KEY")
        reason = "requires comparable fingerprints"
    different = fork()
    result = runner.invoke(app, ["diff", "--experiment", str(previous), str(different)])
    assert result.exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
    assert reason in result.output
    assert "# whatifd diff" not in result.stdout


@pytest.mark.parametrize("budget", ["source_bytes", "trace_bytes", "failure_records"])
def test_fork_reports_resource_limit_without_partial_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, budget: str
) -> None:
    from whatifd.resources import payload_cost

    monkeypatch.chdir(tmp_path)
    _patch_source(monkeypatch, baseline=5)
    cfg_path = _write_config(tmp_path)
    config = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    source = whatifd.adapters.build_trace_source(config)
    first_trace_bytes = payload_cost(next(source.iter_traces()), 64 * 1024 * 1024)
    if budget == "source_bytes":
        config["selection"]["max_source_bytes"] = first_trace_bytes
    elif budget == "trace_bytes":
        config["selection"]["max_trace_bytes"] = first_trace_bytes - 1
    else:
        config["execution"] = {"max_failure_records": 2}
    cfg_path.write_text(yaml.safe_dump(config), encoding="utf-8")

    calls = []

    def fail(*args):
        calls.append(args[0])
        raise RuntimeError("private failure text")

    monkeypatch.setattr(sys.modules[_RUNNER_FIXTURE_MODULE], "run", fail)
    result = CliRunner().invoke(app, ["fork", "--config", str(cfg_path), "--print-paths"])
    assert result.exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE, result.output
    paths = json.loads(result.stdout)
    assert paths["verdict"] == "inconclusive"
    manifest = json.loads((Path(paths["bundle_dir"]) / "manifest.json").read_text())
    report = json.loads(Path(paths["report_json"]).read_text())
    assert report["cohort_results"] == []
    assert len(report["failures"]) == 1
    assert report["failures"][0]["code"] == "execution_resource_limit"
    assert report["failures"][0]["details"]["resource"] == budget
    assert "private failure text" not in json.dumps(report)
    count = 3 if budget == "failure_records" else 0
    assert len(calls) == count
    assert manifest["execution_metrics"].get("replay_started", 0) == count


def test_fork_concurrency_is_bounded_and_keeps_source_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from threading import Barrier

    monkeypatch.chdir(tmp_path)
    _patch_source(monkeypatch, baseline=2)
    cfg_path = _write_config(tmp_path)
    config = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    config["execution"] = {"workers": 2}
    cfg_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    both_running = Barrier(2, timeout=2)

    def replay(*args):
        both_running.wait()
        raise RuntimeError("replay intentionally failed")

    monkeypatch.setattr(sys.modules[_RUNNER_FIXTURE_MODULE], "run", replay)
    result = CliRunner().invoke(app, ["fork", "--config", str(cfg_path), "--print-paths"])
    assert result.exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
    paths = json.loads(result.stdout)
    manifest = json.loads((Path(paths["bundle_dir"]) / "manifest.json").read_text())
    assert manifest["execution_metrics"]["replay_peak"] == 2
    report = json.loads(Path(paths["report_json"]).read_text())
    assert [row["trace_id"] for row in report["failures"]] == ["trace-1", "trace-2"]
    assert {row["details"]["exception_type"] for row in report["failures"]} == {"RuntimeError"}


@pytest.mark.parametrize(
    ("wrong_count", "expected_exit", "expected_model"),
    [(1, 0, "stub-judge"), (120, 2, "unavailable")],
)
def test_fork_excludes_scores_from_an_unrelated_trace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    wrong_count: int,
    expected_exit: int,
    expected_model: str,
) -> None:
    _patch_source(monkeypatch, baseline=120)
    original_score = StubScorer.score
    scorer = StubScorer(score_fn=lambda _: 0.0)

    def wrong_trace(self, case):
        result = original_score(self, case)
        if int(case.trace_id.removeprefix("baseline-")) < wrong_count:
            case.trace_id = "unrelated-private-trace"
            return result.model_copy(
                update={
                    "trace_id": "unrelated-private-trace",
                    "judge_model_id": "fixture-stale-model",
                }
            )
        return result

    monkeypatch.setattr(StubScorer, "score", wrong_trace)
    monkeypatch.setattr(whatifd.adapters, "build_scorer", lambda _cfg: scorer)
    cfg_path = _write_config(tmp_path)
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    cfg["experiment_shape"] = "regression_check"
    cfg["selection"] = {"baseline_cohort": {"limit": 120}}
    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")

    exit_code, report = _fork_json(tmp_path, cfg_path)
    assert exit_code == expected_exit
    assert report["verdict_state"] == ("ship" if expected_exit == 0 else "inconclusive")
    (cohort,) = report["cohort_results"]
    assert (cohort["selected"], cohort["replayed"], cohort["scored"]) == (
        120,
        120,
        120 - wrong_count,
    )
    assert report["methodology"]["judge"]["judge_model"] == expected_model
    assert len(report["failures"]) == wrong_count
    assert {failure["code"] for failure in report["failures"]} == {"scorer_invalid_output"}
    assert {failure["details"]["reason"] for failure in report["failures"]} == {
        "score_trace_mismatch"
    }
    assert "unrelated-private-trace" not in json.dumps(report)
    assert "fixture-stale-model" not in json.dumps(report)
    markdown = (tmp_path / "verdict.md").read_text()
    assert "unrelated-private-trace" not in markdown
    assert f"{wrong_count} rejected score" in markdown
    assert "different trace" in markdown
    assert "scorer.adapter=inspect_ai" not in markdown


@pytest.mark.parametrize(
    ("gain", "epsilon", "width", "limit", "expected"),
    [
        (math.nextafter(0.05, 0), 0.05, 0.0, 0.0, "dont_ship"),
        (0.05, 0.05, 0.0, 0.0, "dont_ship"),
        (math.nextafter(0.05, 1), 0.05, 0.0, 0.0, "ship"),
        (0.0504, 0.05, 0.0104, 0.0101, "dont_ship"),
        (0.0504, 0.0503, 0.0104, math.nextafter(0.0104, 0), "dont_ship"),
        (0.0504, 0.0503, 0.0104, 0.0104, "ship"),
        (0.0504, 0.0503, 0.0104, math.nextafter(0.0104, 1), "ship"),
        (0.0504, 0.0504, 0.0, 0.0, "dont_ship"),
        (1e-8, 1e-9, 0.0, 0.0, "ship"),
    ],
)
def test_fork_retains_policy_precision_in_verified_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    gain: float,
    epsilon: float,
    width: float,
    limit: float,
    expected: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    _patch_source(monkeypatch, baseline=100, failure=24)

    def paired_delta(case):
        if case.cohort == "failure":
            return gain
        return width if int(case.trace_id.split("-")[-1]) % 2 else 0.0

    monkeypatch.setattr(
        whatifd.adapters, "build_scorer", lambda _: StubScorer(score_fn=paired_delta)
    )
    path = _write_config(tmp_path)
    config = yaml.safe_load(path.read_text())
    config["selection"] = {"baseline_cohort": {"limit": 100}, "failure_cohort": {"limit": 24}}
    config["decision"] = {"practical_delta_epsilon": epsilon, "max_ci_width": limit}
    config["reporting"] = _forensic_reporting()
    config["scorer"]["metric_id"] = "fixture_gain"
    path.write_text(yaml.safe_dump(config))
    runner = CliRunner()
    result = runner.invoke(
        app, ["fork", "--config", str(path), "--profile", "forensic", "--print-paths"]
    )
    assert result.exit_code == (0 if expected == "ship" else 1), result.output
    paths = json.loads(result.stdout)
    report = json.loads(Path(paths["report_json"]).read_bytes())
    assert (Path(paths["bundle_dir"]) / "evidence.json").is_file()
    assert report["methodology"]["primary_endpoints"] == [
        "failure.fixture_gain.improvement_above_threshold",
        "baseline.fixture_gain.non_regression_below_threshold",
        "baseline.fixture_gain.severe_regression",
    ]
    assert report["verdict_state"] == expected
    cohorts = {row["name"]: row for row in report["cohort_results"]}
    failure = cohorts["failure"]
    assert failure["improved_count"] == (24 if gain > epsilon else 0)
    assert float(failure["median_delta"]) == gain
    assert "e" not in failure["median_delta"]
    assert float(cohorts["baseline"]["ci_upper"]) == width
    assert cohorts["baseline"]["ci_meaningful"] is (width <= limit)
    findings = {row["code"]: row["details"] for row in report["decision_findings"]}
    code = "improvement_observed" if gain > epsilon else "practical_delta_below_threshold"
    assert float(findings[code]["threshold"]) == epsilon
    if width > limit:
        assert float(findings["median_ci_too_wide"]["width"]) == width
    verified = runner.invoke(app, ["verify-bundle", paths["bundle_dir"]])
    assert verified.exit_code == 0, verified.output


def test_rejects_candidate_only_credit_for_identical_answers(tmp_path, monkeypatch):
    """Eighty unchanged answers once masked twenty regressions with a Ship."""
    _patch_source(monkeypatch, baseline=100, failure=24)

    def replay(trace_input, config, tool_cache):
        cohort, i = trace_input.trace_id.split("-")
        return ReplayOutput(text="original" if cohort == "baseline" and int(i) >= 20 else "other")

    def candidate_only(case):
        correct = case.cohort == "failure" or case.replayed_output.text == "original"
        # A mutable callback must not be able to change the comparison after replay.
        case.replayed_output.text = "private mutation"
        return types.SimpleNamespace(value=float(correct), explanation="private rationale")

    module = sys.modules[_RUNNER_FIXTURE_MODULE]
    monkeypatch.setattr(module, "run", replay)
    monkeypatch.setattr(module, "score", candidate_only, raising=False)
    path = _write_config(tmp_path)
    cfg = yaml.safe_load(path.read_text())
    cfg["selection"] = {"baseline_cohort": {"limit": 100}, "failure_cohort": {"limit": 24}}
    cfg["scorer"] = {
        "adapter": "inspect_ai",
        "score_fn": f"python:{_RUNNER_FIXTURE_MODULE}:score",
        "judge_provider": "fixture",
        "judge_model_id": "candidate-only",
        "rubric_id": "correctness",
        "rubric_text": "Compare the two answers.",
    }
    path.write_text(yaml.safe_dump(cfg))

    code, report = _fork_json(tmp_path, path)
    assert code == 2 and report["verdict_state"] == "inconclusive"
    cohorts = {row["name"]: row for row in report["cohort_results"]}
    base = cohorts["baseline"]
    assert (base["selected"], base["replayed"], base["scored"]) == (100, 100, 20)
    assert base["improved_count"] == 0
    assert cohorts["failure"]["improved_count"] == 24
    assert len(report["failures"]) == 80
    assert all(
        f["code"] == "scorer_invalid_output" and f["details"]["reason"] == "identical_output_delta"
        for f in report["failures"]
    )
    assert "private" not in json.dumps(report)
    markdown = (tmp_path / "verdict.md").read_text()
    assert "private" not in markdown
    assert markdown.count("80 rejected scores") == 1
    assert "nonzero delta for identical text-only outputs" in markdown
    assert "return zero for ties" in markdown
    assert markdown.index("80 rejected scores") < markdown.index("## Suggested next steps")
