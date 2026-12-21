"""Resolve the identities and judge disclosures that the fork CLI can observe."""

from __future__ import annotations

import hashlib
import inspect
import re
import shlex
import shutil
from dataclasses import replace
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict

from whatifd.serialization import canonical_json_bytes
from whatifd.types.statistical import JudgeMethodDisclosure

if TYPE_CHECKING:
    from whatifd.adapters.protocols import AdapterMetadata, JudgeResult, Scorer
    from whatifd.config import ScorerConfig
    from whatifd.runner_loader import LoadedRunner


class RunnerBuild(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    kind: str
    fingerprint_scope: Literal["python_module", "executable", "oci_image"] | None = None
    sha256: str | None = None


def runner_build(runner: LoadedRunner) -> RunnerBuild:
    kind = runner.reference.partition(":")[0]
    if kind == "oci":
        image = runner.reference.rsplit("sha256:", 1)[-1]
        return RunnerBuild(kind=kind, fingerprint_scope="oci_image", sha256=image)
    if kind == "exec":
        executable = shutil.which(shlex.split(runner.reference.removeprefix("exec:"))[0])
        scope: Literal["executable", "python_module"] = "executable"
    else:
        try:
            executable = inspect.getsourcefile(runner.callable_)
        except TypeError:
            executable = None
        scope = "python_module"
    digest = _file_fingerprint(executable)
    if digest is not None:
        return RunnerBuild(kind=kind, fingerprint_scope=scope, sha256=digest)
    return RunnerBuild(kind=kind)


def _file_fingerprint(filename: str | None) -> str | None:
    if filename is not None:
        path = Path(filename)
        try:
            if path.is_file():
                with path.open("rb") as stream:
                    return hashlib.file_digest(stream, "sha256").hexdigest()
        except OSError:
            pass
    return None


def scorer_build(scorer: Scorer) -> str | None:
    callback = getattr(scorer, "score_fn", scorer.score)
    try:
        return _file_fingerprint(inspect.getsourcefile(callback))
    except TypeError:
        return None


def dependency_versions(source: str, scorer: str) -> dict[str, str]:
    packages = {"whatifd", "pydantic", "httpx", "pyyaml", "typer", "jsonschema"}
    packages.update(
        {
            "langfuse": ("whatifd-langfuse", "langfuse"),
            "phoenix": ("whatifd-phoenix", "arize-phoenix-client"),
            "datadog": ("whatifd-datadog",),
        }.get(source, ())
    )
    if scorer == "inspect_ai":
        packages.update(("whatifd-inspect-ai", "inspect-ai"))
    dependencies: dict[str, str] = {}
    for package in sorted(packages):
        try:
            dependencies[package] = version(package)
        except PackageNotFoundError:
            continue
    return dependencies


def judge_disclosure(
    config: ScorerConfig, metadata: AdapterMetadata
) -> tuple[JudgeMethodDisclosure, tuple[str, ...]]:
    inspected = metadata.adapter_id == "inspect_ai" and config.adapter == "inspect_ai"
    rubric_hash = (
        hashlib.sha256(canonical_json_bytes([config.rubric_id, config.rubric_text])).hexdigest()
        if inspected
        else None
    )
    limitations = ["The scorer's rendered request prompt is unavailable to whatifd."]
    if config.cache_mode not in {"auto", "off"}:
        limitations.append(
            f"Requested scorer.cache_mode={config.cache_mode} is unavailable for fork. "
            "The effective scorer cache mode is off."
        )
    if inspected:
        limitations.append("Judge provider and rubric are declared by the scorer configuration.")
    return (
        JudgeMethodDisclosure(
            scorer=metadata.adapter_id,
            scorer_version=metadata.package_version,
            judge_provider=config.judge_provider if inspected else None,
            judge_model="unavailable",
            judge_model_version=None,
            rendered_prompt_hash="unavailable",
            rubric_hash=rubric_hash,
            scorer_cache_enabled=False,
            scorer_cache_mode="off",
            scorer_cache_hits=0,
            scorer_cache_misses=0,
            reproducibility_addressed=False,
            reliability_measured=False,
            validity_measured=False,
            calibration_measured=False,
            bias_audit_measured=False,
        ),
        tuple(limitations),
    )


_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,255}")


class JudgeObservations:
    """Keep model identifiers only, without collecting score payloads or rationales."""

    def __init__(self) -> None:
        self._identity: tuple[str, str | None] | None = None
        self._mixed = False
        self._lock = Lock()

    def record(self, result: JudgeResult) -> None:
        model = result.judge_model_id
        snapshot = result.judge_model_snapshot
        identity = (
            model if _MODEL_ID.fullmatch(model) else "unavailable",
            snapshot if snapshot and _MODEL_ID.fullmatch(snapshot) else None,
        )
        with self._lock:
            if self._identity is None:
                self._identity = identity
            elif self._identity != identity:
                self._mixed = True

    def apply_to(self, disclosure: JudgeMethodDisclosure) -> JudgeMethodDisclosure:
        with self._lock:
            if self._mixed:
                return replace(disclosure, judge_model="multiple_models", judge_model_version=None)
            if self._identity is None:
                return disclosure
            model, snapshot = self._identity
        return replace(disclosure, judge_model=model, judge_model_version=snapshot)
