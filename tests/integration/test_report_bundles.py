"""Verify publication is all-or-failed and preserves existing report artifacts."""

import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest

import whatifd.report.bundle as bundles
from whatifd.adapters.stub import StubTraceSource, StubTraceSpec
from whatifd.pipeline import run_pipeline
from whatifd.report.evidence import EvidenceCapture
from whatifd.report.run_provenance import RunnerBuild
from whatifd.types.policy import DecisionPolicy, TrustFloor

from ._fixtures import _default_cache_summary, _default_methodology, _default_runtime


@pytest.fixture(scope="module")
def publish():
    capture = EvidenceCapture(retain_observations=True)
    source = StubTraceSource(
        [
            StubTraceSpec(str(i), "fixture input", "fixture output", cohort="baseline")
            for i in range(80)
        ]
    )
    floor, policy = TrustFloor(), DecisionPolicy()
    report = run_pipeline(
        source,
        delta_fn=lambda _: 0.125,
        floor=floor,
        policy=policy,
        runtime=replace(
            _default_runtime(floor=floor, policy=policy), experiment_shape="regression_check"
        ),
        methodology=_default_methodology(),
        cache_summary=_default_cache_summary(),
        evidence=capture,
    )
    assert report.verdict_state == "ship"

    def run(**options):
        return bundles.publish_bundle(
            report,
            source_adapter_version="fixture",
            source_sdk_version=None,
            runner=RunnerBuild(kind="python"),
            requested_scorer_cache_mode="off",
            snapshot_commitment=capture.snapshot_commitment,
            evidence=capture.to_file(),
            **options,
        )

    return run


def _contents(directory: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in directory.iterdir()}


@pytest.mark.parametrize("filename", ["report.json", "report.md", "evidence.json", "manifest.json"])
def test_staging_failure_preserves_previous_bundle_and_exports(
    tmp_path, monkeypatch, publish, filename
):
    output_json = tmp_path / "json" / "report.json"
    output_md = tmp_path / "markdown" / "report.md"
    previous = publish(output_json=output_json, output_md=output_md)
    contents = _contents(previous.directory)
    exports = (output_json.read_bytes(), output_md.read_bytes())
    write = bundles._write

    def fail_write(path, data):
        if path.name == filename:
            raise OSError("fixture disk failure")
        write(path, data)

    monkeypatch.setattr(bundles, "_write", fail_write)
    with pytest.raises(OSError, match="fixture disk failure"):
        publish(output_json=output_json, output_md=output_md)
    assert _contents(previous.directory) == contents
    assert (output_json.read_bytes(), output_md.read_bytes()) == exports
    assert list(output_json.parent.glob("whatifd-fork-*")) == [previous.directory]
    assert not list(output_json.parent.glob(".whatifd-*"))
    assert not list(output_md.parent.glob(".whatifd-*"))


def test_export_failure_rolls_back_first_replacement(tmp_path, monkeypatch, publish):
    output_json = tmp_path / "json" / "report.json"
    output_md = tmp_path / "markdown" / "report.md"
    previous = publish(output_json=output_json, output_md=output_md)
    output_json.write_bytes(b"previous explicit JSON")
    output_md.write_bytes(b"previous explicit Markdown")
    contents = _contents(previous.directory)
    replace_file = bundles.os.replace

    def fail_second_export(source, target):
        if source.name == "new" and target == output_md:
            raise PermissionError("fixture replacement denied")
        replace_file(source, target)

    monkeypatch.setattr(bundles.os, "replace", fail_second_export)
    with pytest.raises(PermissionError, match="fixture replacement denied"):
        publish(output_json=output_json, output_md=output_md)
    assert _contents(previous.directory) == contents
    assert output_json.read_bytes() == b"previous explicit JSON"
    assert output_md.read_bytes() == b"previous explicit Markdown"
    assert list(output_json.parent.glob("whatifd-fork-*")) == [previous.directory]


def test_invalid_encoded_report_cannot_be_published(tmp_path, monkeypatch, publish):
    monkeypatch.chdir(tmp_path)
    previous = publish()
    contents = _contents(previous.directory)
    monkeypatch.setattr(bundles, "encode_report_v01", lambda _: b'{"verdict_state":"ship"}')
    with pytest.raises(bundles.BundleError, match="does not conform"):
        publish()
    assert _contents(previous.directory) == contents
    assert list(Path("reports").iterdir()) == [previous.directory]


def test_successive_runs_publish_distinct_valid_bundles(tmp_path, monkeypatch, publish):
    monkeypatch.chdir(tmp_path)
    first = publish()
    second = publish()
    assert first.directory != second.directory
    for outcome in (first, second):
        assert bundles.verify_bundle(outcome.directory).verdict == "ship"
        assert outcome.report_md.read_text().endswith("[Manifest →](manifest.json)\n")
    second.report_md.write_text("changed")
    with pytest.raises(bundles.BundleError, match="digest"):
        bundles.verify_bundle(second.directory)


def test_old_severe_label_verifies_only_with_matching_findings(tmp_path, monkeypatch, publish):
    monkeypatch.chdir(tmp_path)
    bundle = publish()
    manifest_path = bundle.directory / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    report = json.loads(bundle.report_json.read_bytes())

    def republish():
        data = json.dumps(report).encode()
        bundle.report_json.write_bytes(data)
        manifest["sha256"]["report.json"] = hashlib.sha256(data).hexdigest()
        manifest_path.write_text(json.dumps(manifest))

    severe = next(
        f["details"]
        for f in report["decision_findings"]
        if f["details"].get("endpoint") == "severe regression"
    )
    severe["metric"] = "paired delta"
    republish()
    with pytest.raises(bundles.BundleError, match="do not reproduce"):
        bundles.verify_bundle(bundle.directory)

    report["methodology"]["primary_endpoints"][-1] = "baseline.severe_regression"
    republish()
    assert bundles.verify_bundle(bundle.directory).verdict == "ship"

    severe["events"] += 1
    republish()
    with pytest.raises(bundles.BundleError, match="do not reproduce"):
        bundles.verify_bundle(bundle.directory)
