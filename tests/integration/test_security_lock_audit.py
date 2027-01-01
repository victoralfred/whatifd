"""Regression coverage for auditing packages from all lockfile environments."""

import subprocess
import sys
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[2]
_EXPORT = _ROOT / "scripts/export_audit_requirements.py"


def test_audit_exports_all_locked_registry_versions(tmp_path: Path) -> None:
    lock = tmp_path / "uv.lock"
    lock.write_text(
        """\
version = 1

[[package]]
name = "marker-split"
version = "1.0"
source = { registry = "https://pypi.org/simple" }
resolution-markers = ["python_full_version < '3.12'"]

[[package]]
name = "marker-split"
version = "2.0"
source = { registry = "https://pypi.org/simple" }
resolution-markers = ["python_full_version >= '3.12'"]

[[package]]
name = "security-tool"
version = "3.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "workspace"
version = "1.0"
source = { editable = "." }

[[package]]
name = "workspace-no-build"
version = "1.0"
source = { virtual = "." }
""",
        encoding="utf-8",
    )
    output = tmp_path / "audit"
    subprocess.run([sys.executable, str(_EXPORT), str(lock), str(output)], check=True)
    assert {p.name: p.read_text(encoding="utf-8").splitlines() for p in output.iterdir()} == {
        "requirements-1.txt": ["marker-split==1.0", "security-tool==3.0"],
        "requirements-2.txt": ["marker-split==2.0"],
    }


def test_audit_rejects_an_unsupported_source(tmp_path: Path) -> None:
    lock = tmp_path / "uv.lock"
    lock.write_text(
        """\
version = 1

[[package]]
name = "other-source"
version = "1.0"
source = { git = "https://example.invalid/repo" }
""",
        encoding="utf-8",
    )
    output = tmp_path / "audit"
    result = subprocess.run(
        [sys.executable, str(_EXPORT), str(lock), str(output)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "Unsupported lockfile source" in result.stderr
    assert not output.exists()


def test_ci_audits_the_unfiltered_export_without_resolving() -> None:
    workflow = yaml.safe_load(
        (_ROOT / ".github/workflows/security.yml").read_text(encoding="utf-8")
    )
    script = next(step["run"] for step in workflow["jobs"]["pip-audit"]["steps"] if "run" in step)
    assert 'python scripts/export_audit_requirements.py uv.lock "$audit_inputs"' in script
    assert 'for requirements in "$audit_inputs"/requirements-*.txt' in script
    assert 'exit "$failed"' in script
    assert 'pip-audit --strict --no-deps --disable-pip -r "$requirements"' in script
