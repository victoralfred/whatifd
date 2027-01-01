"""Regression coverage for release membership and clean offline evaluation."""

import json
import runpy
import sys
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError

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


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("published", "false"),
        ("new", "true"),
        ("partial", None),
        ("wheel_only", None),
        ("yanked", None),
        ("no_files", None),
        ("malformed", None),
        ("unavailable", None),
        ("wrong_tag", None),
    ],
)
def test_release_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, release_checks, scenario: str, expected
) -> None:
    main = release_checks["main"]
    projects = release_checks["release_projects"](_ROOT)
    version = projects[0].version
    calls = []
    missing = f"/{projects[-1].name}/"

    def fetch(url, *, timeout):
        assert timeout > 0
        calls.append(url)
        if scenario == "new" or (scenario == "partial" and missing in url):
            raise HTTPError(url, 404, "Not Found", {}, None)
        if scenario == "unavailable":
            raise HTTPError(url, 503, "Service Unavailable", {}, None)
        files = [{"packagetype": "bdist_wheel", "yanked": False}]
        if scenario != "wheel_only":
            files.append({"packagetype": "sdist", "yanked": scenario == "yanked"})
        if scenario == "no_files":
            files = []
        payload = {} if scenario == "malformed" else {"urls": files}
        return BytesIO(json.dumps(payload).encode())

    output = tmp_path / "github-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setitem(main.__globals__, "urlopen", fetch)
    tag = "v999.999.999" if scenario == "wrong_tag" else f"v{version}"
    index = "test.pypi.org" if scenario == "new" else "pypi.org"
    monkeypatch.setattr(sys, "argv", ["check_release.py", "--tag", tag, "--pypi-preflight", index])
    urls = [f"https://{index}/pypi/{project.name}/{version}/json" for project in projects]

    if expected is not None:
        main()
        assert calls == urls
        assert output.read_text(encoding="utf-8") == f"publish={expected}\n"
        return

    errors = {
        "malformed": "Invalid release metadata",
        "unavailable": "HTTP 503",
        "wrong_tag": "disagrees",
    }
    with pytest.raises(ValueError, match=errors.get(scenario, "partially published")):
        main()
    assert not output.exists()
    if scenario == "wrong_tag":
        assert calls == []
    elif scenario in {"malformed", "unavailable"}:
        assert calls == urls[:1]
    else:
        assert calls == urls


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

    preflight = jobs["preflight"]
    assert preflight["outputs"]["publish"] == "${{ steps.publication.outputs.publish }}"
    step = next(step for step in preflight["steps"] if step.get("id") == "publication")
    assert step["run"] == (
        'python scripts/check_release.py --tag "$GITHUB_REF_NAME" --pypi-preflight test.pypi.org'
    )
    assert jobs["build"]["needs"] == "preflight"
    assert jobs["build"]["if"] == "needs.preflight.outputs.publish == 'true'"
    assert jobs["publish-whatifd"]["needs"] == "build"
    adapters = {f"publish-{p.name}" for p in projects if p.name != "whatifd"}
    assert all(jobs[job]["needs"] == "publish-whatifd" for job in adapters)
    assert "github-release" not in jobs
    for job in {"publish-whatifd", *adapters}:
        publisher = next(
            step
            for step in jobs[job]["steps"]
            if step.get("uses", "").startswith("pypa/gh-action-pypi-publish@")
        )
        assert publisher["with"]["repository-url"] == "https://test.pypi.org/legacy/"
    # These jobs use GitHub's default success condition to propagate skips.
    assert all("if" not in jobs[job] for job in {"publish-whatifd", *adapters})


def test_published_ci_integrations_match_workspace_release(release_checks) -> None:
    version = release_checks["release_projects"](_ROOT)[0].version
    action_dir = _ROOT / ".github/actions/whatifd-fork"
    metadata = yaml.safe_load((action_dir / "action.yml").read_text(encoding="utf-8"))
    assert 0 < len(metadata["description"].strip()) < 125
    action_readme = (action_dir / "README.md").read_text(encoding="utf-8")
    assert f"whatifd=={version}" in action_readme
    assert f"whatifd-inspect-ai=={version}" in action_readme

    component_dir = _ROOT / "integrations/gitlab"
    template = (component_dir / "templates/whatifd-fork.yml").read_text(encoding="utf-8")
    spec, _ = yaml.safe_load_all(template)
    assert spec["spec"]["inputs"]["pip-install"]["default"] == f"whatifd=={version}"
    readme = (component_dir / "README.md").read_text(encoding="utf-8")
    assert f"whatifd-fork@v{version}" in readme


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
