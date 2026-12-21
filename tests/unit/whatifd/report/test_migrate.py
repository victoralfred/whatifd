"""Tests for `whatifd.report.migrate` — Phase A (v0.1 → v0.2)."""

from __future__ import annotations

import pytest

from whatifd.report.migrate import MigrationError, migrate_report
from whatifd.report.models_v01 import REPORT_SCHEMA_URI, REPORT_SCHEMA_VERSION


class TestV01ToV02:
    def test_injects_experiment_shape(self, legacy_wire_report: dict) -> None:
        migrated, changed = migrate_report(legacy_wire_report)
        assert changed is True
        assert migrated["experiment_shape"] == "failure_rescue"
        assert migrated["runtime"]["experiment_shape"] == "failure_rescue"
        assert migrated["schema_version"] == REPORT_SCHEMA_VERSION
        assert migrated["schema_uri"] == REPORT_SCHEMA_URI

    def test_preserves_other_fields(self, legacy_wire_report: dict) -> None:
        migrated, _ = migrate_report(legacy_wire_report)
        for field in ("verdict_state", "cohort_results", "failures"):
            assert migrated[field] == legacy_wire_report[field]


class TestIdempotence:
    def test_v0_2_is_noop(self, current_wire_report: dict) -> None:
        migrated, changed = migrate_report(current_wire_report)
        assert changed is False
        assert migrated is current_wire_report


class TestChainIntegrity:
    """Step-level integrity guard: a buggy migrator that returns the
    same version (or corrupts it) must be caught immediately rather
    than triggering a misleading 'no migration path' error.
    """

    def test_migrator_returning_same_version_is_caught(
        self, monkeypatch: pytest.MonkeyPatch, legacy_wire_report: dict
    ) -> None:
        from whatifd.report import migrate as migrate_mod

        def buggy(report: dict) -> dict:
            # Doesn't advance schema_version — chain corruption.
            return dict(report)

        monkeypatch.setitem(migrate_mod._MIGRATIONS, "0.1", buggy)
        with pytest.raises(MigrationError, match="chain corruption"):
            migrate_report(legacy_wire_report)

    def test_migrator_corrupting_version_is_caught(
        self, monkeypatch: pytest.MonkeyPatch, legacy_wire_report: dict
    ) -> None:
        from whatifd.report import migrate as migrate_mod

        def corrupt(report: dict) -> dict:
            out = dict(report)
            out["schema_version"] = 42  # non-string
            return out

        monkeypatch.setitem(migrate_mod._MIGRATIONS, "0.1", corrupt)
        with pytest.raises(MigrationError, match="chain corruption"):
            migrate_report(legacy_wire_report)


class TestStructuralErrors:
    def test_non_dict_input(self) -> None:
        with pytest.raises(MigrationError, match="must be a JSON object"):
            migrate_report([1, 2, 3])  # type: ignore[arg-type]

    def test_missing_schema_version(self) -> None:
        with pytest.raises(MigrationError, match="missing required `schema_version`"):
            migrate_report({"verdict_state": "ship"})

    def test_non_string_schema_version(self) -> None:
        with pytest.raises(MigrationError, match="must be a string"):
            migrate_report({"schema_version": 1})

    def test_unknown_source_version(self) -> None:
        with pytest.raises(MigrationError, match="unsupported report schema version"):
            migrate_report({"schema_version": "9.9"})


class TestRoundTripThroughTypedReport:
    """Migrating a v0.1 dict and using it to construct a typed
    ReportV01 fixture would fail without the migration. This is the
    structural reason `migrate_report` operates on dict, not on the
    typed ReportV01 (cardinal #6 boundary)."""

    def test_v0_1_lacks_experiment_shape(self, legacy_wire_report: dict) -> None:
        assert "experiment_shape" not in legacy_wire_report
        assert "experiment_shape" not in legacy_wire_report["runtime"]
        migrated, _ = migrate_report(legacy_wire_report)
        assert "experiment_shape" in migrated
