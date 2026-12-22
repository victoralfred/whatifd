"""Exercise the actual GitLab component scripts with local fork fixtures."""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from whatifd.cli import app

_REPO_ROOT = Path(__file__).resolve().parents[2]
_COMPONENT = _REPO_ROOT / "integrations" / "gitlab" / "templates" / "whatifd-fork.yml"


def _docs() -> tuple[dict[str, Any], dict[str, Any]]:
    spec, job = yaml.safe_load_all(_COMPONENT.read_text(encoding="utf-8"))
    return spec, job


def _job() -> dict[str, Any]:
    return _docs()[1]["whatifd-fork"]


def _script_text() -> str:
    return "\n".join(_job()["script"])


def test_component_has_two_documents_and_spec_inputs() -> None:
    spec, job = _docs()
    assert "spec" in spec and "inputs" in spec["spec"]
    assert {"stage", "image", "config", "pip-install", "fail-on-dont-ship", "comment-on-mr"} <= set(
        spec["spec"]["inputs"]
    )
    assert "whatifd-fork" in job, "the component must define the `whatifd-fork` job."


def test_job_runs_fork_with_print_paths() -> None:
    script = _script_text()
    assert "whatifd fork --config" in script and "--print-paths" in script, (
        "component must run `whatifd fork --print-paths` (the #93 surface)."
    )


def test_job_gates_on_exit_code() -> None:
    script = _script_text()
    assert 'exit "$exit_code"' in script, (
        "component must gate the pipeline on the verdict exit code."
    )
    assert "WHATIFD_FAIL_ON_DONT_SHIP" in script, "gate must respect the fail-on-dont-ship input."


def test_job_uploads_only_verdict_artifact() -> None:
    job = _job()
    artifacts = job.get("artifacts", {})
    assert artifacts.get("when") == "always"
    assert artifacts["paths"] == [".whatifd-gitlab/$CI_JOB_ID/verdict.json"]


def test_mr_note_uses_marker_dedup() -> None:
    script = _script_text()
    assert "<!-- whatifd-fork -->" in script, (
        "MR-note must embed the shared `<!-- whatifd-fork -->` marker for dedup (#94 parity)."
    )
    assert "merge_requests/" in script and "/notes" in script, (
        "MR-note must target the GitLab Notes API."
    )
    # Only on MR pipelines.
    assert "CI_MERGE_REQUEST_IID" in script


def _note_script() -> str:
    match = re.search(r"<<'PYEOF'\n(.*?)\nPYEOF", _script_text(), re.S)
    assert match
    return match.group(1)


def _run_component(
    tmp_path: Path,
    stdout: str,
    exit_code: int,
    *,
    advisory: bool = False,
) -> tuple[subprocess.CompletedProcess[str], dict]:
    (tmp_path / "fork.stdout").write_text(stdout, encoding="utf-8")
    mock = """
whatifd() {
    if [ "$1" = fork ]; then
        cat fork.stdout
        return "$FIXTURE_EXIT"
    fi
    "$FIXTURE_PYTHON" -c 'from whatifd.cli import app; app()' "$@"
}
"""
    result = subprocess.run(
        ["sh", "-eu", "-c", mock + "\n".join(_job()["script"][1:])],
        cwd=tmp_path,
        env={
            "PATH": os.environ["PATH"],
            "CI_JOB_ID": "42",
            "CI_MERGE_REQUEST_IID": "17",
            "WHATIFD_CONFIG": "fixture.yaml",
            "WHATIFD_COMMENT_ON_MR": "true",
            "WHATIFD_FAIL_ON_DONT_SHIP": "false" if advisory else "true",
            "FIXTURE_EXIT": str(exit_code),
            "FIXTURE_PYTHON": sys.executable,
        },
        capture_output=True,
        text=True,
    )
    path = tmp_path / ".whatifd-gitlab" / "42" / "verdict.json"
    assert path.is_file(), (result.stdout, result.stderr)
    return result, json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("scenario", "exit_code"),
    [("ship", 0), ("dont-ship", 1), ("inconclusive", 2)],
)
def test_component_uses_actual_verified_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str, exit_code: int
) -> None:
    monkeypatch.chdir(tmp_path)
    demo = CliRunner().invoke(app, ["demo", scenario, "--print-paths"])
    assert demo.exit_code == exit_code, (demo.output, demo.exception)
    result, summary = _run_component(tmp_path, demo.stdout, exit_code)
    assert result.returncode == exit_code, result.stderr
    assert summary == {
        "verdict": scenario.replace("-", "_"),
        "exit_code": exit_code,
        "bundle_verified": True,
    }
    assert "MR note skipped. Configure GITLAB_TOKEN" in result.stdout
    assert "bundle_dir" not in result.stdout


@pytest.mark.parametrize(
    ("output", "exit_code"),
    [
        ("", 0),
        ("", 2),
        ("fixture stdout with no result", 0),
        ('{"verdict":"ship","report_md":"reports/missing.md"}', 0),
        ("{}", 42),
    ],
)
def test_component_cannot_pass_on_ship_without_bundle(
    tmp_path: Path,
    output: str,
    exit_code: int,
) -> None:
    result, summary = _run_component(tmp_path, output, exit_code)
    assert result.returncode == 2, result.stdout
    assert summary == {"verdict": "inconclusive", "exit_code": 2, "bundle_verified": False}
    assert "MR note skipped" not in result.stdout
    assert "fixture stdout" not in result.stdout


@pytest.mark.parametrize("defect", ["digest", "exit", "path", "manifest_verdict"])
def test_component_rejects_inconsistent_bundle_and_honors_advisory_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, defect: str
) -> None:
    monkeypatch.chdir(tmp_path)
    demo = CliRunner().invoke(app, ["demo", "ship", "--print-paths"])
    assert demo.exit_code == 0
    payload = json.loads(demo.stdout)
    exit_code = 0
    if defect == "digest":
        with Path(payload["report_md"]).open("a", encoding="utf-8") as stream:
            stream.write("fixture changed after publication\n")
    elif defect == "exit":
        exit_code = 1
    elif defect == "path":
        payload["report_json"] = "reports/unrelated.json"
    else:
        payload["verdict"] = "dont_ship"
        exit_code = 1
    result, summary = _run_component(tmp_path, json.dumps(payload), exit_code, advisory=True)
    assert result.returncode == 0, result.stderr
    assert summary == {"verdict": "inconclusive", "exit_code": 2, "bundle_verified": False}
    assert "matching its exit code" in result.stdout
    assert "MR note skipped" not in result.stdout


@pytest.mark.parametrize("existing_note", [False, True])
def test_mr_note_sends_only_fixed_summary(
    monkeypatch: pytest.MonkeyPatch,
    existing_note: bool,
) -> None:
    requests = []

    def respond(request, *, timeout):
        requests.append(request)
        assert timeout == 10
        assert request.get_header("Private-token") == "test-token"
        if request.get_method() == "GET" and existing_note:
            return io.BytesIO(b'[{"body":"<!-- whatifd-fork -->","id":9}]')
        return io.BytesIO(b"[]")

    for key, value in {
        "CI_API_V4_URL": "https://gitlab.invalid/api/v4",
        "CI_PROJECT_ID": "10",
        "CI_COMMIT_SHA": "a" * 40,
        "CI_MERGE_REQUEST_IID": "17",
        "WHATIFD_VERDICT": "dont_ship",
        "GITLAB_TOKEN": "test-token",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(urllib.request, "urlopen", respond)
    exec(compile(_note_script(), "<mr-note>", "exec"), {})
    get, write = requests
    notes_url = "https://gitlab.invalid/api/v4/projects/10/merge_requests/17/notes"
    assert get.full_url.startswith(notes_url + "?")
    assert write.get_method() == ("PUT" if existing_note else "POST")
    assert write.full_url == (notes_url + "/9" if existing_note else notes_url)
    assert json.loads(write.data) == {
        "body": (
            "<!-- whatifd-fork -->\n## ❌ whatifd: Don't Ship\n\n"
            f"Bundle verified for evaluated commit `{'a' * 40}`."
        )
    }
