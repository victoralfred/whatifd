"""Tests for `whatifd.cli` — Phase 8.2.

Pin properties:

1. `whatifd --help` succeeds (typer app loads).
2. `whatifd fork` with valid config exits 2 (Phase 4 adapter
   integration not yet wired); the message names the gap.
3. `whatifd fork` with missing config file exits 2 with
   ConfigFileError.
4. `whatifd fork` with invalid config exits 2 with
   `format_validation_errors` output (Hint: lines visible).
5. `whatifd fork --profile forensic` against non-forensic config
   exits 2 with ForensicAffirmationError.
6. `whatifd fork --profile forensic` against forensic config (with
   acknowledgment block) reaches the Phase 4 stub (exit 2 setup-
   failure with that specific message).
7. Subcommand stubs (`cache rebuild|unlock|verify`, `diff`,
   `report-migrate`) all exit 2 with their phase-stub messages.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest
from click.testing import Result
from typer.testing import CliRunner

from whatifd.cli import (
    EXIT_INCONCLUSIVE_OR_SETUP_FAILURE,
    EXIT_SUCCESS,
    _close_runner,
    app,
)


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


class TestCloseRunner:
    """Deterministic runner teardown for the exec: lane (and no-op for python:)."""

    def test_closes_a_closeable_runner(self) -> None:
        class Spy:
            closed = False

            def close(self) -> None:
                self.closed = True

        spy = Spy()
        _close_runner(spy)
        assert spy.closed is True

    def test_noop_on_stateless_runner(self) -> None:
        # A plain function (the python: lane) has no close(); must not raise.
        _close_runner(lambda *a, **k: None)

    def test_noncallable_close_attr_is_ignored(self) -> None:
        class NotReally:
            close = "not a method"

        _close_runner(NotReally())  # must not raise

    def test_teardown_failure_is_suppressed(self) -> None:
        class Boom:
            def close(self) -> None:
                raise RuntimeError("teardown blew up")

        # Cardinal #1: a cleanup failure must not mask the verdict.
        _close_runner(Boom())


_EXEC_CHECK_CONFORMING_CHILD = """\
import sys, json

def send(o):
    sys.stdout.write(json.dumps(o) + "\\n"); sys.stdout.flush()

def recv():
    line = sys.stdin.readline()
    return json.loads(line) if line else None

send({"v":1,"type":"hello","protocol":"whatifd-exec/1",
      "runner_name":"conformant","runner_version":"9.9"})
recv()  # hello_ack
while True:
    f = recv()
    if f is None or f.get("type") == "shutdown":
        break
    send({"v":1,"type":"replay_response","request_id":f.get("request_id"),
          "output":{"text":"ok","tool_spans":[],"metadata":{}}})
"""

_EXEC_CHECK_BAD_CHILD = """\
import sys, json
sys.stdout.write(json.dumps({"v":1,"type":"nope"}) + "\\n"); sys.stdout.flush()
sys.stdin.readline()
"""


@pytest.mark.skipif(sys.platform == "win32", reason="exec: lane is POSIX-only in v1")
class TestExecCheck:
    def _target(self, tmp_path, src: str) -> str:
        import sys as _sys

        script = tmp_path / "agent.py"
        script.write_text(src, encoding="utf-8")
        return f"exec:{_sys.executable} {script}"

    def test_conforming_runner_passes(self, runner: CliRunner, tmp_path) -> None:
        target = self._target(tmp_path, _EXEC_CHECK_CONFORMING_CHILD)
        result = runner.invoke(app, ["exec-check", target])
        assert result.exit_code == EXIT_SUCCESS, _all_output(result)
        out = _all_output(result)
        assert "handshake" in out
        assert "conforms to whatifd-exec/1" in out

    def test_non_exec_target_rejected(self, runner: CliRunner) -> None:
        result = runner.invoke(app, ["exec-check", "python:foo.bar:run"])
        assert result.exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
        assert "not an `exec:` target" in _all_output(result)

    def test_nonconforming_runner_fails(self, runner: CliRunner, tmp_path) -> None:
        target = self._target(tmp_path, _EXEC_CHECK_BAD_CHILD)
        result = runner.invoke(app, ["exec-check", target])
        assert result.exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
        assert "does NOT conform" in _all_output(result)

    @pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
    def test_node_reference_runner_conforms(self, runner: CliRunner) -> None:
        # The shipped Node reference runner must speak whatifd-exec/1 — keeps
        # examples/exec_agent_node/agent.js from bit-rotting wherever node is
        # available (locally + CI runners that have it).
        repo_root = Path(__file__).resolve().parents[3]
        agent = repo_root / "examples" / "exec_agent_node" / "agent.js"
        assert agent.exists(), agent
        result = runner.invoke(app, ["exec-check", f"exec:node {agent}"])
        assert result.exit_code == EXIT_SUCCESS, _all_output(result)
        assert "exec-agent-node" in _all_output(result)
        assert "conforms to whatifd-exec/1" in _all_output(result)


def _all_output(result: Result) -> str:
    """Combined stdout/stderr — newer click/typer versions mix
    streams in `result.output` by default, dropping the
    `mix_stderr` constructor arg. This helper smooths the
    difference so assertions read whichever of the two is
    populated.

    Note on potential double-counting: `result.stdout` and
    `result.output` may overlap on some click/typer versions
    (newer versions alias them; older versions don't). The
    concatenation can technically duplicate content. We accept
    this for the assertion use case — `assert "foo" in <combined>`
    only cares about presence, not count, so duplicates are
    benign. If a future test asserts on substring counts, that
    test should call `result.stdout` / `result.stderr` directly
    rather than going through this helper.
    """
    return (result.stdout or "") + (getattr(result, "stderr", "") or "") + (result.output or "")


def _minimal_config_dict() -> dict[str, object]:
    return {
        "source": {"adapter": "langfuse"},
        "target": {"runner": "python:my_agent.replay:run"},
        "selection": {
            "failure_cohort": {"limit": 20},
            "baseline_cohort": {"limit": 20},
        },
        "change": {"system_prompt": "be concise"},
        "scorer": {"adapter": "stub", "cache_mode": "auto"},
        "decision": {},
        "reporting": {},
        "timeouts": {},
    }


def _forensic_config_dict() -> dict[str, object]:
    d = _minimal_config_dict()
    d["reporting"] = {
        "profile": "forensic",
        "forensic_acknowledgment": {
            "accepted_by": "ops",
            "accepted_at": "2026-05-07",
            "reason": "audit",
        },
    }
    return d


# ---------------------------------------------------------------------------
# Help / app load
# ---------------------------------------------------------------------------


class TestHelp:
    def test_help_succeeds(self, runner: CliRunner) -> None:
        # `whatifd --help` exits 0 — typer convention for help.
        result = runner.invoke(app, ["--help"])
        assert result.exit_code == 0
        assert "whatifd: trust-first" in _all_output(result)

    def test_no_args_prints_help(self, runner: CliRunner) -> None:
        # no_args_is_help=True on the root app.
        result = runner.invoke(app, [])
        # typer convention: exit 2 (usage error) when no args; help
        # text is shown.
        assert result.exit_code != 0
        assert "Usage:" in _all_output(result)


# ---------------------------------------------------------------------------
# `whatifd fork` config-load / setup failures
# ---------------------------------------------------------------------------


class TestForkConfigFailures:
    def test_missing_config_file_exits_2(self, runner: CliRunner, tmp_path) -> None:
        result = runner.invoke(app, ["fork", "--config", str(tmp_path / "nonexistent.yaml")])
        assert result.exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
        assert "config error" in _all_output(result)
        assert "not found" in _all_output(result)

    def test_invalid_config_exits_2_with_hints(self, runner: CliRunner, tmp_path) -> None:
        # selection.failure_cohort.limit=0 triggers a registered
        # hint; CLI surfaces format_validation_errors output.
        d = _minimal_config_dict()
        d["selection"]["failure_cohort"]["limit"] = 0
        p = tmp_path / "invalid.json"
        p.write_text(json.dumps(d), encoding="utf-8")

        result = runner.invoke(app, ["fork", "--config", str(p)])
        assert result.exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
        assert "selection.failure_cohort.limit" in _all_output(result)
        assert "Hint:" in _all_output(result)

    def test_unknown_section_exits_2(self, runner: CliRunner, tmp_path) -> None:
        d = _minimal_config_dict()
        d["mystery"] = {}
        p = tmp_path / "extra.json"
        p.write_text(json.dumps(d), encoding="utf-8")

        result = runner.invoke(app, ["fork", "--config", str(p)])
        assert result.exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
        assert "mystery" in _all_output(result)


# ---------------------------------------------------------------------------
# Two-affirmation cross-surface (cardinal #7)
# ---------------------------------------------------------------------------


class TestForkTwoAffirmation:
    def test_cli_forensic_without_config_exits_2(self, runner: CliRunner, tmp_path) -> None:
        # Default-profile config + --profile forensic → CLI flag
        # alone is insufficient (cardinal #7).
        p = tmp_path / "cfg.json"
        p.write_text(json.dumps(_minimal_config_dict()), encoding="utf-8")

        result = runner.invoke(app, ["fork", "--config", str(p), "--profile", "forensic"])
        assert result.exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
        assert "CLI flag alone is insufficient" in _all_output(result)

    def test_config_forensic_without_cli_exits_2(self, runner: CliRunner, tmp_path) -> None:
        # Forensic config + no --profile flag → config alone
        # insufficient. Pin the cross-surface check fires.
        p = tmp_path / "forensic.json"
        p.write_text(json.dumps(_forensic_config_dict()), encoding="utf-8")

        result = runner.invoke(app, ["fork", "--config", str(p)])
        assert result.exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
        assert "CLI invocation did not include" in _all_output(result)

    def test_both_forensic_reaches_dispatcher_setup_failure(
        self, runner: CliRunner, tmp_path
    ) -> None:
        # Both surfaces forensic-aligned → two-affirmation passes;
        # CLI proceeds into _run_fork_pipeline. The minimal config
        # uses the stub trace source (empty by default) so the
        # dispatcher exits 2 with a setup-failure message after the
        # adapters return zero traces. The witness-token threading
        # is proven by reaching the dispatcher body at all — the
        # stderr is the real adapter pipeline outcome, not a
        # witness-token bypass.
        p = tmp_path / "forensic.json"
        p.write_text(json.dumps(_forensic_config_dict()), encoding="utf-8")

        result = runner.invoke(app, ["fork", "--config", str(p), "--profile", "forensic"])
        assert result.exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
        assert "setup failure" in _all_output(result)


# ---------------------------------------------------------------------------
# Default (non-forensic) flow reaches the Phase 4 stub
# ---------------------------------------------------------------------------


class TestForkDefaultFlow:
    def test_default_profile_reaches_dispatcher_setup_failure(
        self, runner: CliRunner, tmp_path
    ) -> None:
        # Non-forensic config + no --profile → two-affirmation
        # returns proof with forensic_active=False; CLI proceeds
        # into _run_fork_pipeline. The minimal config uses the stub
        # trace source (empty by default), so the dispatcher exits 2
        # with a setup-failure message after the adapters return
        # zero traces (cardinal #1: structured data, not a stack
        # trace). Pin that the path completes cleanly.
        p = tmp_path / "cfg.json"
        p.write_text(json.dumps(_minimal_config_dict()), encoding="utf-8")
        result = runner.invoke(app, ["fork", "--config", str(p)])
        assert result.exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
        assert "setup failure" in _all_output(result)


# ---------------------------------------------------------------------------
# Subcommand stubs
# ---------------------------------------------------------------------------


class TestWitnessThreading:
    def test_run_fork_pipeline_signature_requires_proof(self) -> None:
        # Cardinal #2 / #7 mirror: the dispatcher's signature is
        # the structural contract surface. A future Phase 4
        # contributor can extend the body but cannot drop the
        # `proof: TwoAffirmationProof` parameter without breaking
        # this test (and every typed caller). Pin the resolved
        # annotations via `get_type_hints` (the module uses
        # `from __future__ import annotations` so raw signature
        # values are strings; `get_type_hints` evaluates them).
        import inspect
        import typing

        from whatifd.cli import _run_fork_pipeline
        from whatifd.config import TwoAffirmationProof, WhatifConfig

        sig = inspect.signature(_run_fork_pipeline)
        params = list(sig.parameters.values())
        # cfg + proof remain the required positional contract surface. #93
        # added keyword-only output_json/output_md/print_paths (with defaults),
        # which is additive and must not weaken the witness requirement.
        assert params[0].name == "cfg"
        assert params[1].name == "proof"
        # Both parameters required (no defaults).
        assert params[0].default is inspect.Parameter.empty
        assert params[1].default is inspect.Parameter.empty
        # Any further params are keyword-only with defaults (non-breaking).
        extra = params[2:]
        assert {p.name for p in extra} == {
            "output_json",
            "output_md",
            "print_paths",
            "require_isolated_runner",
            "demo_scenario",
        }
        assert sig.parameters["demo_scenario"].default is None
        assert all(p.kind is inspect.Parameter.KEYWORD_ONLY for p in extra)
        assert all(p.default is not inspect.Parameter.empty for p in extra)
        # Resolved annotations match the declared types.
        hints = typing.get_type_hints(_run_fork_pipeline)
        assert hints["cfg"] is WhatifConfig
        assert hints["proof"] is TwoAffirmationProof
        assert hints["return"] is int


class TestSubcommands:
    """Subcommand smoke tests at the CLI surface.

    Renamed from `TestSubcommandStubs`: the cache subcommands
    became real implementations in Phase 8.3 (PR #54). `diff`
    and `report-migrate` are still stub paths but exit with
    their own documented semantics — a future contributor wiring
    Phase 8.4 / 8.5 should treat these as the surface contract,
    not as placeholders to delete.
    """

    def test_cache_rebuild_without_force_refuses(self, runner: CliRunner, tmp_path) -> None:
        # Phase 8.3 landed: cache rebuild is real. Without --force
        # it's a no-op safety belt. Detailed integration coverage
        # is in tests/unit/whatifd/cache/test_recovery.py.
        result = runner.invoke(app, ["cache", "rebuild", "--cache-root", str(tmp_path)])
        assert result.exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
        assert "refusing to delete without --force" in _all_output(result)

    def test_cache_unlock_idempotent_when_no_lock(self, runner: CliRunner, tmp_path) -> None:
        # No lock file in tmp_path → idempotent success.
        result = runner.invoke(app, ["cache", "unlock", "--cache-root", str(tmp_path)])
        assert result.exit_code == EXIT_SUCCESS
        assert "already unlocked" in _all_output(result)

    def test_cache_verify_vacuously_clean(self, runner: CliRunner, tmp_path) -> None:
        # No entries dir → vacuously clean (exit 0).
        result = runner.invoke(app, ["cache", "verify", "--cache-root", str(tmp_path)])
        assert result.exit_code == EXIT_SUCCESS
        assert "vacuously clean" in _all_output(result)

    def test_diff_missing_file_exits_2(self, runner: CliRunner, tmp_path) -> None:
        new = tmp_path / "new.json"
        result = runner.invoke(app, ["diff", str(tmp_path / "missing.json"), str(new)])
        assert result.exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
        assert "not found" in _all_output(result)

    def test_diff_renders_markdown(
        self, runner: CliRunner, tmp_path, legacy_wire_report: dict, current_wire_report: dict
    ) -> None:
        prev = tmp_path / "prev.json"
        new = tmp_path / "new.json"
        legacy_wire_report["verdict_state"] = "dont_ship"
        current_wire_report["verdict_state"] = "ship"
        prev.write_text(json.dumps(legacy_wire_report), encoding="utf-8")
        new.write_text(json.dumps(current_wire_report), encoding="utf-8")
        result = runner.invoke(app, ["diff", str(prev), str(new)])
        assert result.exit_code == EXIT_SUCCESS
        out = _all_output(result)
        assert "# whatifd diff" in out
        assert "Don't Ship" in out and "Ship" in out
        assert "Structural comparison" in out and "0.1" in out and "0.2" in out

    def test_report_migrate_v0_1_to_v0_2(
        self, runner: CliRunner, tmp_path, legacy_wire_report: dict
    ) -> None:
        report = tmp_path / "report.json"
        report.write_text(json.dumps(legacy_wire_report), encoding="utf-8")
        result = runner.invoke(app, ["report-migrate", str(report)])
        assert result.exit_code == EXIT_SUCCESS, _all_output(result)
        out_path = tmp_path / "report.v0.2.json"
        assert out_path.exists()
        upgraded = json.loads(out_path.read_text(encoding="utf-8"))
        assert upgraded["schema_version"] == "0.2"
        assert upgraded["experiment_shape"] == "failure_rescue"

    def test_report_migrate_already_current_is_noop(
        self, runner: CliRunner, tmp_path, current_wire_report: dict
    ) -> None:
        report = tmp_path / "report.json"
        report.write_text(json.dumps(current_wire_report), encoding="utf-8")
        result = runner.invoke(app, ["report-migrate", str(report)])
        assert result.exit_code == EXIT_SUCCESS
        assert "No-op" in _all_output(result)

    def test_report_migrate_malformed_input_exits_two(self, runner: CliRunner, tmp_path) -> None:
        # Missing `schema_version` — exercises the MigrationError
        # branch (structural problem inside `migrate_report`), not
        # the ReportLoadError branch (file/JSON-parse problems).
        # Both branches map to exit 2; this test pins the migration-
        # error path specifically.
        report = tmp_path / "report.json"
        report.write_text("{}", encoding="utf-8")
        result = runner.invoke(app, ["report-migrate", str(report)])
        assert result.exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE

    def test_report_migrate_in_place_overwrites_input(
        self, runner: CliRunner, tmp_path, legacy_wire_report: dict
    ) -> None:
        report = tmp_path / "report.json"
        report.write_text(json.dumps(legacy_wire_report), encoding="utf-8")
        result = runner.invoke(app, ["report-migrate", str(report), "--in-place"])
        assert result.exit_code == EXIT_SUCCESS, _all_output(result)
        assert not (tmp_path / "report.v0.2.json").exists()
        upgraded = json.loads(report.read_text(encoding="utf-8"))
        assert upgraded["schema_version"] == "0.2"
        assert upgraded["experiment_shape"] == "failure_rescue"

    def test_report_migrate_indents_by_default(
        self, runner: CliRunner, tmp_path, legacy_wire_report: dict
    ) -> None:
        # #79: the migrator artifact's audience is a human diffing v0.1 vs
        # v0.2, so the default output is multi-line indented JSON.
        report = tmp_path / "report.json"
        report.write_text(json.dumps(legacy_wire_report), encoding="utf-8")
        result = runner.invoke(app, ["report-migrate", str(report)])
        assert result.exit_code == EXIT_SUCCESS, _all_output(result)
        text = (tmp_path / "report.v0.2.json").read_text(encoding="utf-8")
        assert "\n" in text.strip(), "default output should be multi-line (indented)"
        assert '  "experiment_shape"' in text, "indent=2 should pad keys"

    def test_report_migrate_no_indent_is_compact(
        self, runner: CliRunner, tmp_path, legacy_wire_report: dict
    ) -> None:
        report = tmp_path / "report.json"
        report.write_text(json.dumps(legacy_wire_report), encoding="utf-8")
        result = runner.invoke(app, ["report-migrate", str(report), "--no-indent"])
        assert result.exit_code == EXIT_SUCCESS, _all_output(result)
        text = (tmp_path / "report.v0.2.json").read_text(encoding="utf-8")
        # Compact canonical form: single line (plus the trailing newline)
        # and no ", " / ": " whitespace separators.
        assert text.strip().count("\n") == 0, "--no-indent should be single-line"
        assert (
            json.dumps(json.loads(text), separators=(",", ":"), ensure_ascii=False) == text.strip()
        )
        # Same semantic content regardless of formatting.
        assert json.loads(text)["experiment_shape"] == "failure_rescue"


@pytest.mark.parametrize("defect", ["missing_field", "duplicate_member", "nonfinite", "oversize"])
def test_report_commands_reject_bad_input(
    runner: CliRunner, tmp_path, current_wire_report: dict, defect: str
) -> None:
    from whatifd.serialization.load import MAX_REPORT_BYTES

    valid = tmp_path / "valid.json"
    valid.write_text(json.dumps(current_wire_report), encoding="utf-8")
    broken = tmp_path / "broken.json"
    if defect == "oversize":
        with broken.open("wb") as stream:
            stream.truncate(MAX_REPORT_BYTES + 1)
        message = "report exceeds"
    elif defect == "missing_field":
        current_wire_report.pop("cohort_results")
        broken.write_text(json.dumps(current_wire_report), encoding="utf-8")
        message = "does not conform to schema"
    else:
        text = valid.read_text(encoding="utf-8")
        repeated = '"schema_version": "0.2",'
        invalid = '"runtime": NaN,'
        broken.write_text("{" + (repeated if defect == "duplicate_member" else invalid) + text[1:])
        message = "JSON parse error"

    before = broken.stat()
    for args in (
        ["diff", str(broken), str(valid)],
        ["report-migrate", str(broken), "--in-place"],
    ):
        result = runner.invoke(app, args)
        assert result.exit_code == EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
        assert message in _all_output(result)
        assert "# whatifd diff" not in result.stdout
    after = broken.stat()
    assert (after.st_ino, after.st_mtime_ns, after.st_size) == (
        before.st_ino,
        before.st_mtime_ns,
        before.st_size,
    )
