"""Publish and validate private, versioned fork artifact bundles."""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
from collections import Counter
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import mkdtemp
from typing import TYPE_CHECKING, Annotated, Literal
from urllib.parse import quote
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from whatifd.render.markdown import render_full_report
from whatifd.report.comparability import ComparisonFingerprint
from whatifd.report.evidence import EvidenceFile
from whatifd.report.models_v01 import REPORT_SCHEMA_VERSION, VerdictState
from whatifd.report.run_provenance import RunnerBuild
from whatifd.report.validation import ReportValidationError, validate_report
from whatifd.serialization import (
    assert_no_unredacted_sensitive,
    canonical_json_bytes,
    encode_report_v01,
)
from whatifd.serialization.encoder import WhatifJSONEncoder
from whatifd.serialization.load import (
    MAX_REPORT_BYTES,
    RawReport,
    ReportLoadError,
    decode_report_json,
)
from whatifd.types.manifest import ExperimentShape
from whatifd.types.policy import DecisionPolicy, TrustFloor

if TYPE_CHECKING:
    from collections.abc import Iterator

    from whatifd.report.models_v01 import ReportV01

_REPORT_JSON = "report.json"
_REPORT_MD = "report.md"
_MANIFEST = "manifest.json"
_EVIDENCE = "evidence.json"
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class BundleError(ValueError):
    """The report bundle could not be published or verified."""


class BundleManifest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    version: Literal[1] = 1
    verdict: VerdictState
    config_hash: Digest
    snapshot_commitment: Digest | None
    runner: RunnerBuild
    source_adapter_version: str | None
    source_sdk_version: str | None
    requested_scorer_cache_mode: Literal["off", "auto", "on", "read_only", "refresh"]
    sha256: dict[str, Digest]
    comparison: ComparisonFingerprint | None = None
    execution_metrics: dict[str, int] = Field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class PublishedBundle:
    directory: Path
    report_json: Path
    report_md: Path


def validate_output_paths(report_json: Path | None, report_md: Path | None) -> None:
    for path in (report_json, report_md):
        if path is not None and (path.is_symlink() or (path.exists() and not path.is_file())):
            raise BundleError("An explicit report path must be a regular file.")
    if report_json is None or report_md is None:
        return
    one, two = report_json.resolve(), report_md.resolve()
    if (
        one == two
        or one in two.parents
        or two in one.parents
        or (one.exists() and two.exists() and one.samefile(two))
    ):
        raise BundleError("JSON and Markdown must use distinct, non-aliased report paths.")


def _write(path: Path, data: bytes) -> None:
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _sync_directory(path: Path) -> None:
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


@contextmanager
def _lock_output_parents(paths: tuple[Path, ...]) -> Iterator[None]:
    # Lock directories by their canonical names so cooperating publishers
    # serialize replacements and rollback even when using two output roots.
    with ExitStack() as stack:
        for parent in sorted({path.parent.resolve() for path in paths}):
            parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if os.name == "posix":
                import fcntl

                fd = os.open(parent, os.O_RDONLY)
                stack.callback(os.close, fd)
                fcntl.flock(fd, fcntl.LOCK_EX)
        yield


@dataclass(slots=True)
class _Export:
    destination: Path
    scratch: Path
    previous: Path | None = None
    installed: bool = False
    retain_backup: bool = False


def _install_bundle(staging: Path, bundle: Path, outputs: tuple[tuple[Path, bytes], ...]) -> None:
    exports: list[_Export] = []
    with _lock_output_parents(tuple(path for path, _ in outputs)):
        paths = tuple(path for path, _ in outputs)
        validate_output_paths(paths[0] if paths else None, paths[1] if len(paths) == 2 else None)
        installed_bundle = False
        try:
            for path, data in outputs:
                export = _Export(path, Path(mkdtemp(prefix=".whatifd-export-", dir=path.parent)))
                exports.append(export)
                _write(export.scratch / "new", data)
                if path.exists():
                    export.previous = export.scratch / "previous"
                    os.link(path, export.previous)
            for export in exports:
                os.replace(export.scratch / "new", export.destination)
                export.installed = True
                _sync_directory(export.destination.parent)
            os.replace(staging, bundle)
            installed_bundle = True
            _sync_directory(bundle.parent)
        except BaseException as exc:
            failed_restore = False
            if installed_bundle:
                try:
                    os.replace(bundle, staging)
                except OSError:
                    failed_restore = True
            for export in reversed(exports):
                if not export.installed:
                    continue
                try:
                    if export.previous is None:
                        export.destination.unlink()
                    else:
                        os.replace(export.previous, export.destination)
                except OSError:
                    export.retain_backup = True
                    failed_restore = True
            if failed_restore:
                raise BundleError(
                    "An output could not be restored. Its backup directory was retained."
                ) from exc
            raise
        finally:
            for export in exports:
                if not export.retain_backup:
                    shutil.rmtree(export.scratch, ignore_errors=True)


def publish_bundle(
    report: ReportV01,
    *,
    source_adapter_version: str | None,
    source_sdk_version: str | None,
    runner: RunnerBuild,
    requested_scorer_cache_mode: Literal["off", "auto", "on", "read_only", "refresh"],
    snapshot_commitment: str | None,
    evidence: EvidenceFile | None,
    comparison: ComparisonFingerprint | None = None,
    execution_metrics: dict[str, int] | None = None,
    output_json: Path | None = None,
    output_md: Path | None = None,
) -> PublishedBundle:
    validate_output_paths(output_json, output_md)
    preferred_output = output_json or output_md
    root = preferred_output.parent if preferred_output is not None else Path("reports")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    bundle = root / f"whatifd-fork-{uuid4().hex}"
    assert_no_unredacted_sensitive(report)
    artifacts = {
        _REPORT_JSON: encode_report_v01(report),
        _REPORT_MD: render_full_report(report).encode("utf-8"),
    }
    if evidence is not None:
        artifacts[_EVIDENCE] = canonical_json_bytes(evidence.model_dump(mode="json"))
    manifest = BundleManifest(
        verdict=report.verdict_state,
        config_hash=report.runtime.config_hash,
        snapshot_commitment=snapshot_commitment,
        runner=runner,
        source_adapter_version=source_adapter_version,
        source_sdk_version=source_sdk_version,
        requested_scorer_cache_mode=requested_scorer_cache_mode,
        sha256={name: hashlib.sha256(data).hexdigest() for name, data in artifacts.items()},
        comparison=comparison,
        execution_metrics=execution_metrics or {},
    )
    outputs = []
    if output_json is not None:
        outputs.append((output_json, artifacts[_REPORT_JSON]))
    if output_md is not None:
        href = quote(os.path.relpath(bundle / _MANIFEST, output_md.parent), safe="/")
        outputs.append((output_md, render_full_report(report, manifest_href=href).encode("utf-8")))
    staging = Path(mkdtemp(prefix=".whatifd-staging-", dir=root))
    try:
        for name, data in artifacts.items():
            _write(staging / name, data)
        _write(staging / _MANIFEST, canonical_json_bytes(manifest.model_dump(mode="json")))
        _read_verified_bundle(staging)
        _sync_directory(staging)
        _install_bundle(staging, bundle, tuple(outputs))
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return PublishedBundle(
        bundle, output_json or bundle / _REPORT_JSON, output_md or bundle / _REPORT_MD
    )


def _read_artifact(path: Path) -> bytes:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise BundleError(f"{path.name} must be a regular bundle file.")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise BundleError(f"{path.name} must be a regular bundle file.")
        if metadata.st_size > MAX_REPORT_BYTES:
            raise BundleError(f"{path.name} exceeds the bundle file size limit.")
        data = stream.read(MAX_REPORT_BYTES + 1)
    if len(data) > MAX_REPORT_BYTES:
        raise BundleError(f"{path.name} exceeds the bundle file size limit.")
    return data


def _read_verified_bundle(directory: Path) -> tuple[BundleManifest, RawReport, EvidenceFile | None]:
    try:
        manifest = BundleManifest.model_validate_json(_read_artifact(directory / _MANIFEST))
        names = {_REPORT_JSON, _REPORT_MD}
        if _EVIDENCE in manifest.sha256:
            names.add(_EVIDENCE)
        if manifest.sha256.keys() != names:
            raise BundleError("The manifest does not describe the required bundle files.")
        artifacts = {name: _read_artifact(directory / name) for name in sorted(names)}
        for name, data in artifacts.items():
            if hashlib.sha256(data).hexdigest() != manifest.sha256[name]:
                raise BundleError(f"{name} does not match the manifest digest.")
        report = decode_report_json(artifacts[_REPORT_JSON])
        try:
            validate_report(report, expected_version=REPORT_SCHEMA_VERSION)
        except ReportValidationError as exc:
            raise BundleError(
                f"Report JSON does not conform to the whatifd report schema: {exc}"
            ) from None
        if (
            report["verdict_state"] != manifest.verdict
            or report["runtime"]["config_hash"] != manifest.config_hash
            or report["runtime"]["trust_floor"] != report["trust_floor"]
            or report["runtime"]["decision_policy"] != report["decision_policy"]
        ):
            raise BundleError("The report verdict or run metadata is inconsistent.")
        if not artifacts[_REPORT_MD].endswith("[Manifest →](manifest.json)\n".encode()):
            raise BundleError("The Markdown report must point to the bundle manifest.")
        evidence = (
            EvidenceFile.model_validate_json(artifacts[_EVIDENCE]) if _EVIDENCE in names else None
        )
    except (OSError, ReportLoadError, ValidationError):
        raise BundleError("The bundle is missing a readable, valid artifact.") from None
    return manifest, report, evidence


def load_bundle_report(directory: Path) -> tuple[BundleManifest, RawReport]:
    """Load the report and its provenance after verifying bundle integrity."""
    manifest, report, _ = _read_verified_bundle(directory)
    return manifest, report


def verify_bundle(directory: Path) -> BundleManifest:
    """Validate bundle integrity and re-evaluate the verdict when evidence is present."""
    manifest, report, evidence = _read_verified_bundle(directory)
    if evidence is not None:
        try:
            _verify_evidence(report, evidence)
        except BundleError:
            raise
        except (ValueError, TypeError, ArithmeticError, RecursionError):
            raise BundleError("The bundle contains invalid decision inputs.") from None
    return manifest


def _verify_evidence(report: RawReport, evidence: EvidenceFile) -> None:
    from whatifd.decision.guards.endpoint_evidence import active_endpoints, endpoint_labels
    from whatifd.pipeline import decide_from_observations
    from whatifd.report.projection import _flatten_verdict

    if not evidence.evaluation_complete:
        if (
            report["verdict_state"] != "inconclusive"
            or report["cohort_results"]
            or not any(failure["scope"] == "run" for failure in report["failures"])
        ):
            raise BundleError("An interrupted evaluation cannot support a completed verdict.")
        return
    floor = TypeAdapter(TrustFloor).validate_python(report["trust_floor"])
    policy = TypeAdapter(DecisionPolicy).validate_python(report["decision_policy"])
    shape = TypeAdapter(ExperimentShape).validate_python(report["experiment_shape"])
    verdict, cohorts, findings = _flatten_verdict(
        decide_from_observations(evidence.observations, floor, policy, shape)
    )
    endpoints = active_endpoints(policy, shape)
    labels = endpoint_labels(endpoints)
    published = tuple(report["methodology"]["primary_endpoints"])
    metrics = {e.metric for e in endpoints}
    if len(metrics) == 1 and report["methodology"]["primary_metric"] not in metrics:
        raise BundleError("The reported metric does not match the decision policy.")
    if published != labels:
        # Older fork reports called the severe endpoint "paired delta".
        # Reproduce only that label, keeping every numeric comparison intact.
        if not (
            labels
            and labels[-1].endswith(".severe_regression")
            and published == (*labels[:-1], "baseline.severe_regression")
        ):
            raise BundleError("The reported endpoints do not match the decision policy.")
        findings = [
            replace(f, details={**f.details, "metric": "paired delta"})
            if f.details.get("endpoint") == "severe regression"
            else f
            for f in findings
        ]
    encoder = WhatifJSONEncoder(sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    presentation_codes = {
        "cohort_selection_applied",
        "source_identity_accounting",
        "cohort_identity_accounting",
        "cohort_observation_accounting",
        "replay_recording_coverage",
    }
    published_findings = [
        finding
        for finding in report["decision_findings"]
        if finding["code"] not in presentation_codes
    ]
    if (
        verdict != report["verdict_state"]
        or encoder.encode(cohorts) != encoder.encode(report["cohort_results"])
        or encoder.encode(findings) != encoder.encode(published_findings)
    ):
        raise BundleError("Retained observations do not reproduce the report decision.")

    failed = {
        f"trace-{row.sequence}": row.failure_code
        for row in evidence.observations
        if row.failure_code
    }
    if len(failed) != len(report["failures"]) or failed != {
        failure["trace_id"]: failure["code"] for failure in report["failures"]
    }:
        raise BundleError("Retained observations do not reproduce the report failures.")
    counts: dict[str, Counter[str]] = {cohort.name: Counter() for cohort in cohorts}
    for row in evidence.observations:
        counts[row.cohort][row.state] += 1
    coverage = []
    for finding in report["decision_findings"]:
        details = finding["details"]
        if finding["code"] == "cohort_observation_accounting":
            states = counts.pop(details.get("cohort"), None)
            if states is None:
                raise BundleError("Retained observations do not reproduce the cohort accounting.")
            selected = sum(states.values())
            expected = {
                "selected": selected,
                "scored": states["scored"],
                "replayed": states["scored"] + states["score_failed"],
                "missing": selected - states["scored"],
                "unusable": states["unusable"],
                "replay_failed": states["replay_failed"],
                "score_failed": states["score_failed"],
                "stage_unknown": states["stage_unknown"],
            }
            if any(details.get(key) != value for key, value in expected.items()):
                raise BundleError("Retained observations do not reproduce the cohort accounting.")
        if finding["code"] == "replay_recording_coverage":
            coverage.append(details)
    if counts:
        raise BundleError("The report is missing cohort accounting for retained observations.")
    if coverage != [
        {
            "selected": len(evidence.observations),
            "recorded_tool_traces": sum(row.recorded_tools for row in evidence.observations),
            "structured_input_traces": sum(row.recorded_context for row in evidence.observations),
        }
    ]:
        raise BundleError("Retained observations do not reproduce recording coverage.")
