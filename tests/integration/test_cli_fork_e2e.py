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

import json
import sys
import textwrap
import types
from pathlib import Path
from threading import Event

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
    assert len(baseline["selected_ids_sha256"]) == 64

    first_replays = replayed[:]
    replayed.clear()
    _, same_report = _fork_json(tmp_path, cfg_path)
    assert replayed == first_replays
    assert same_report["decision_findings"] == report["decision_findings"]


def test_fork_applies_tag_filter_before_limit_and_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    traces = [
        StubTraceSpec(f"baseline-{i}", f"fixture {i}", "original", cohort="baseline").to_raw_trace()
        for i in range(8)
    ]
    for i, trace in enumerate(traces):
        trace.metadata["tags"] = ["fixture-match" if i >= 6 else "other"]
    source = types.SimpleNamespace(iter_traces=lambda: iter(traces))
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

    cfg["selection"]["baseline_cohort"]["filter"] = "tag:absent"
    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    exit_code, report = _fork_json(tmp_path, cfg_path)
    assert exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
    assert report["cohort_results"] == []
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
        lambda _cfg: types.SimpleNamespace(iter_traces=traces),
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


@pytest.mark.parametrize("invalid", ["NaN", "Infinity", "-Infinity", "1.01"])
def test_fork_rejects_invalid_paired_scores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid: str
) -> None:
    _patch_source(monkeypatch, baseline=5)

    def score(_case):
        return types.SimpleNamespace(value=invalid, explanation="fixture")

    monkeypatch.setattr(sys.modules[_RUNNER_FIXTURE_MODULE], "score", score, raising=False)
    cfg_path = _write_config(tmp_path)
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    cfg["experiment_shape"] = "regression_check"
    del cfg["selection"]["failure_cohort"]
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
    (cohort,) = report["cohort_results"]
    assert cohort["selected"] == 5
    assert cohort["replayed"] == 5
    assert cohort["scored"] == 0
    assert cohort["unchanged_count"] == 0
    assert cohort["median_delta"] is None
    assert cohort["ci_computable"] is False
    assert len(report["failures"]) == 5
    assert {failure["code"] for failure in report["failures"]} == {"scorer_invalid_output"}
    assert {failure["details"]["provider"] for failure in report["failures"]} == {"inspect_ai"}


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
    artifacts = sorted(reports_dir.iterdir())
    md_files = [p for p in artifacts if p.suffix == ".md"]
    json_files = [p for p in artifacts if p.suffix == ".json"]
    assert md_files, artifacts
    assert json_files, artifacts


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
    assert payload == {
        "report_json": str(out_json),
        "report_md": str(out_md),
        "verdict": "inconclusive",
    }


def test_whatif_fork_e2e_print_paths_default_locations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--print-paths works with the dated defaults too (no --output-* flags):
    the emitted paths point at ./reports/whatifd-fork-<date>.{json,md}."""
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
    # And the file the JSON names actually exists.
    assert Path(payload["report_json"]).is_file()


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
    json_files = sorted((tmp_path / "reports").glob("*.json"))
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

    json_files = sorted((tmp_path / "reports").glob("*.json"))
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
