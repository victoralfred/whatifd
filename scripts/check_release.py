"""Check workspace release versions, publication status, and built wheels."""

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
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import urlopen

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


def publication_status(project: Project, index: str) -> str:
    name = quote(project.name, safe="")
    version = quote(project.version, safe="")
    url = f"https://{index}/pypi/{name}/{version}/json"
    try:
        with urlopen(url, timeout=15) as response:
            payload = json.load(response)
    except HTTPError as exc:
        if exc.code == 404:
            return "missing"
        raise ValueError(f"{url} returned HTTP {exc.code}.") from exc
    except (URLError, TimeoutError, ValueError) as exc:
        raise ValueError(f"Unable to check publication at {url}: {exc}") from exc

    files = payload.get("urls") if isinstance(payload, dict) else None
    if not isinstance(files, list) or any(
        not isinstance(file, dict)
        or not isinstance(file.get("packagetype"), str)
        or type(file.get("yanked")) is not bool
        for file in files
    ):
        raise ValueError(f"Invalid release metadata at {url}.")
    available = {file["packagetype"] for file in files if not file["yanked"]}
    return "published" if {"bdist_wheel", "sdist"} <= available else "incomplete"


def check_publication(projects: list[Project], index: str) -> None:
    statuses = set()
    for project in projects:
        status = publication_status(project, index)
        print(f"{project.name}=={project.version} on {index}: {status}.")
        statuses.add(status)
    if statuses == {"published"}:
        print("All workspace distributions are already published. Skipping release jobs.")
        publish = "false"
    elif statuses == {"missing"}:
        publish = "true"
    else:
        raise ValueError(
            "The release is partially published or has missing or yanked distributions. "
            "Review the package statuses above before publishing."
        )
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write(f"publish={publish}\n")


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
    parser.add_argument(
        "--pypi-preflight",
        choices=("pypi.org", "test.pypi.org"),
        help="Check release files on this index and write the publish decision to GITHUB_OUTPUT.",
    )
    args = parser.parse_args()
    if args.pypi_preflight and (not args.tag or not os.environ.get("GITHUB_OUTPUT")):
        parser.error("--pypi-preflight requires --tag and GITHUB_OUTPUT")
    projects = release_projects(ROOT)
    check_versions(projects, args.tag.removeprefix("v") if args.tag else projects[0].version)
    if args.pypi_preflight:
        check_publication(projects, args.pypi_preflight)
    if args.wheels:
        smoke_wheels(projects, *args.wheels)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Release check failed. {exc}")
