"""Fixtures for archived and current report wire contracts."""

import json
from pathlib import Path

import pytest

from whatifd.report.migrate import migrate_report
from whatifd.serialization.load import RawReport


@pytest.fixture
def legacy_wire_report() -> RawReport:
    path = Path(__file__).parent / "fixtures" / "report-v0.1.json"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def current_wire_report(legacy_wire_report: RawReport) -> RawReport:
    return migrate_report(legacy_wire_report)[0]
