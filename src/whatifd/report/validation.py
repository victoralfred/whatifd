"""Validate report versions with their packaged JSON schemas."""

from __future__ import annotations

from functools import lru_cache
from importlib.resources import files
from typing import Any

from jsonschema import Draft202012Validator  # type: ignore[import-untyped, unused-ignore]

from whatifd.report.models_v01 import REPORT_SCHEMA_VERSION
from whatifd.serialization.load import RawReport, decode_report_json


class ReportValidationError(ValueError):
    """A report has an unsupported version or violates its declared schema."""


def _legacy_numeric_unions(node: Any) -> None:
    # The frozen v0.1 schema used exclusive unions for number and integer.
    # Interpret these overlapping arms as inclusive without editing the
    # archived schema or bypassing any other validation.
    if isinstance(node, dict):
        arms = node.get("oneOf")
        if isinstance(arms, list) and {"type": "number"} in arms and {"type": "integer"} in arms:
            node["anyOf"] = node.pop("oneOf")
        for value in node.values():
            _legacy_numeric_unions(value)
    elif isinstance(node, list):
        for value in node:
            _legacy_numeric_unions(value)


@lru_cache(maxsize=2)
def _report_validator(version: str) -> Draft202012Validator:
    schema = files("whatifd.report").joinpath("schema", f"v{version}.schema.json")
    document = decode_report_json(schema.read_bytes(), label="report schema")
    if version == "0.1":
        _legacy_numeric_unions(document)
    return Draft202012Validator(document)


def validate_report(report: RawReport, *, expected_version: str | None = None) -> str:
    if not isinstance(report, dict):
        raise ReportValidationError("report must be a JSON object")
    if "schema_version" not in report:
        raise ReportValidationError("report missing required `schema_version` field")
    version = report["schema_version"]
    if not isinstance(version, str):
        raise ReportValidationError("`schema_version` must be a string")
    if version not in {"0.1", REPORT_SCHEMA_VERSION}:
        raise ReportValidationError("unsupported report schema version")
    if expected_version is not None and version != expected_version:
        raise ReportValidationError(f"expected a v{expected_version} report")
    error = next(_report_validator(version).iter_errors(report), None)
    if error is not None:
        # Report schema paths identify the failing contract without echoing
        # provider text or arbitrary keys from the input.
        path = "/".join(str(part) for part in error.absolute_schema_path)
        raise ReportValidationError(f"v{version} report does not conform to schema ({path})")
    names = [cohort["name"] for cohort in report["cohort_results"]]
    if len(names) != len(set(names)):
        raise ReportValidationError("report repeats a cohort name")
    return version
