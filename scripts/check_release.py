"""Check workspace release versions and smoke-test its built wheels."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Project:
    name: str
    version: str
    extras: tuple[str, ...]


def release_projects(root: Path) -> list[Project]:
    """Use the same workspace membership as uv build --all-packages."""
    document = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    workspace = document["tool"]["uv"]["workspace"]
    excluded = {path for pattern in workspace.get("exclude", []) for path in root.glob(pattern)}
    members = {path for pattern in workspace["members"] for path in root.glob(pattern)}
    if not members - excluded:
        raise ValueError("The release workspace has no adapter members.")
    projects = []
    for path in (root, *sorted(members - excluded)):
        metadata = tomllib.loads((path / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        extras = tuple(sorted(set(metadata.get("optional-dependencies", {})) - {"dev"}))
        projects.append(Project(metadata["name"], metadata["version"], extras))
    return projects


def check_versions(projects: list[Project], expected: str) -> None:
    mismatches = [
        f"{project.name}=={project.version}" for project in projects if project.version != expected
    ]
    if mismatches:
        raise ValueError(f"Release version {expected} disagrees with {', '.join(mismatches)}.")
    print(f"Release version {expected} matches {', '.join(project.name for project in projects)}.")


def find_wheels(projects: list[Project], directory: Path) -> dict[str, Path]:
    wheels = {}
    unassigned = set(directory.glob("*.whl"))
    for project in projects:
        prefix = f"{project.name.replace('-', '_')}-{project.version}-"
        matches = [wheel for wheel in unassigned if wheel.name.startswith(prefix)]
        if len(matches) != 1:
            raise ValueError(f"Expected one built wheel for {project.name}=={project.version}.")
        wheels[project.name] = matches[0]
        unassigned.remove(matches[0])
    if unassigned:
        names = ", ".join(sorted(wheel.name for wheel in unassigned))
        raise ValueError(f"Unexpected wheels outside the release workspace: {names}.")
    return wheels


def smoke_wheels(projects: list[Project], directory: Path, constraints: Path) -> None:
    wheels = find_wheels(projects, directory.resolve())
    constraints = constraints.resolve()
    env = {
        key: value for key, value in os.environ.items() if key not in {"PYTHONPATH", "PYTHONHOME"}
    }
    with TemporaryDirectory(prefix="whatifd-release-") as workdir:
        cwd = Path(workdir)

        def run(
            *command: str, check: bool = True, capture: bool = False
        ) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                command, cwd=cwd, env=env, check=check, capture_output=capture, text=True
            )

        def install(venv: str, requirements: list[str]) -> Path:
            run("uv", "venv", "--python", sys.executable, venv)
            python = cwd / venv / "bin/python"
            run(
                "uv",
                "pip",
                "install",
                "--python",
                str(python),
                "--constraint",
                str(constraints),
                *requirements,
            )
            run("uv", "pip", "check", "--python", str(python))
            return python

        core_python = install("core", [str(wheels["whatifd"])])
        cli = str(core_python.with_name("whatifd"))
        for scenario, expected in (("ship", 0), ("dont-ship", 1), ("inconclusive", 2)):
            result = run(cli, "demo", scenario, "--print-paths", check=False, capture=True)
            verdict = scenario.replace("-", "_")
            if result.returncode != expected:
                raise ValueError(
                    f"Wheel demo {scenario} exited {result.returncode} instead of {expected}."
                )
            payload = json.loads(result.stdout)
            run(cli, "verify-bundle", "--expected-verdict", verdict, payload["bundle_dir"])
            report = json.loads((cwd / payload["report_json"]).read_text(encoding="utf-8"))
            if report["runtime"]["source"] != "offline-demo":
                raise ValueError(f"Wheel demo {scenario} did not label its synthetic report.")

        sdk_modules = {
            "whatifd": ("anthropic", "inspect_ai", "langfuse"),
            "whatifd-datadog": ("httpx",),
            "whatifd-inspect-ai": ("inspect_ai",),
            "whatifd-langfuse": ("langfuse",),
            "whatifd-phoenix": ("phoenix.client",),
        }
        for project in projects:
            extras = f"[{','.join(project.extras)}]" if project.extras else ""
            requirements = [f"{project.name}{extras} @ {wheels[project.name].as_uri()}"]
            if project.name != "whatifd":
                requirements.append(str(wheels["whatifd"]))
            python = install(project.name, requirements)
            module = project.name.replace("-", "_")
            run(
                str(python),
                "-I",
                "-c",
                "from importlib import import_module; import sys; "
                "list(map(import_module, sys.argv[1:]))",
                module,
                *sdk_modules.get(project.name, ()),
            )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", help="Require every package version to match this release tag.")
    parser.add_argument("--wheels", nargs=2, type=Path, metavar=("DIST_DIR", "CONSTRAINTS"))
    args = parser.parse_args()
    projects = release_projects(ROOT)
    check_versions(projects, args.tag.removeprefix("v") if args.tag else projects[0].version)
    if args.wheels:
        smoke_wheels(projects, *args.wheels)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Release check failed. {exc}")
