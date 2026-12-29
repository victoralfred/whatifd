"""Regression coverage for release membership and clean offline evaluation."""

import json
import runpy
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from whatifd.cli import app

_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def release_checks():
    return runpy.run_path(str(_ROOT / "scripts/check_release.py"))


@pytest.mark.parametrize("adapter", ["whatifd-datadog", "whatifd-phoenix", "whatifd-new-adapter"])
def test_modeled_release_rejects_drift_in_every_workspace_member(
    tmp_path: Path, release_checks, adapter: str
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "whatifd"\nversion = "1.0.0"\n'
        '[tool.uv.workspace]\nmembers = ["packages/*"]\n',
        encoding="utf-8",
    )
    for name in ("whatifd-datadog", "whatifd-phoenix", "whatifd-new-adapter"):
        member = tmp_path / "packages" / name
        member.mkdir(parents=True)
        version = "1.0.1" if name == adapter else "1.0.0"
        (member / "pyproject.toml").write_text(
            f'[project]\nname = "{name}"\nversion = "{version}"\n',
            encoding="utf-8",
        )
    projects = release_checks["release_projects"](tmp_path)
    assert len(projects) == 4
    with pytest.raises(ValueError, match=f"{adapter}==1.0.1"):
        release_checks["check_versions"](projects, "1.0.0")


def test_release_uploads_every_workspace_distribution(release_checks) -> None:
    path = _ROOT / ".github/workflows/release.yml"
    jobs = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]
    projects = release_checks["release_projects"](_ROOT)
    uploads = {
        step["with"]["name"]: step["with"]["path"].splitlines()
        for step in jobs["build"]["steps"]
        if step.get("uses", "").startswith("actions/upload-artifact@")
    }
    expected = {}
    for project in projects:
        prefix = project.name.replace("-", "_")
        artifact = f"dist-{project.name}"
        expected[artifact] = [f"dist/{prefix}-*.whl", f"dist/{prefix}-*.tar.gz"]
        assert any(
            step.get("with", {}).get("name") == artifact
            for step in jobs[f"publish-{project.name}"]["steps"]
        )
    assert uploads == expected


@pytest.mark.parametrize(
    ("scenario", "exit_code"),
    [("ship", 0), ("dont-ship", 1), ("inconclusive", 2)],
)
def test_offline_demo_emits_a_verified_synthetic_bundle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    exit_code: int,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("WHATIFD_COMPARISON_KEY", "demo does not use this")
    runner = CliRunner()
    result = runner.invoke(app, ["demo", scenario, "--print-paths"])
    assert result.exit_code == exit_code, (result.output, result.exception)
    paths = json.loads(result.stdout)
    assert paths["verdict"] == scenario.replace("-", "_")
    assert result.stderr.startswith("whatifd: offline demonstration")
    report = json.loads(Path(paths["report_json"]).read_text(encoding="utf-8"))
    assert report["runtime"]["source"] == "offline-demo"
    assert report["methodology"]["primary_metric"] == "exact_match"
    assert report["runtime"]["experiment_id"] == "whatifd-offline-demo"
    assert report["cohort_results"][0]["selected"] == (3 if exit_code == 2 else 80)
    verified = runner.invoke(app, ["verify-bundle", paths["bundle_dir"]])
    assert verified.exit_code == 0, verified.output
