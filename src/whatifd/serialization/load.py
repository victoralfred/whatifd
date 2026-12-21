"""Report-JSON load helper — keeps `json.loads` inside the serialization
boundary (cardinal #5 module-discipline).

`canonical_json_bytes` (write side) already lives here; this module is
the matching read-side helper. Callers outside `whatifd.serialization.*`
should NOT call `json.loads` on report-shaped JSON directly.

The helper is intentionally thin: it returns the raw `dict[str, Any]`
wire shape, NOT a typed `ReportV01`. Typed instantiation belongs to the
projection / migration layer because v0.X dicts may legitimately lack
fields required at v0.Y.
"""

from __future__ import annotations

import json
import os
import stat
from math import isfinite
from pathlib import Path
from typing import Any, NoReturn, TypeAlias

# Defined locally (not re-exported from `whatifd.report.migrate`) to
# avoid a circular import: `serialization` is initialized eagerly via
# `whatifd/serialization/__init__.py`, while `report.migrate` imports
# from `report.models_v01`, which transitively pulls serialization.
# The TypeAlias is a zero-cost duplicate signaling the same cardinal #6
# wire-shape boundary.
RawReport: TypeAlias = dict[str, Any]
MAX_REPORT_BYTES = 64 * 1024 * 1024


class ReportLoadError(Exception):
    """Structured I/O or parse error reading a report file (cardinal #1)."""


def load_report_json(path: Path, *, max_bytes: int = MAX_REPORT_BYTES) -> RawReport:
    """Read and JSON-decode a report file.

    Returns the raw wire shape; callers (migrator, validator) are
    responsible for any further structural checks.

    Raises `ReportLoadError` on missing file, permission error, or
    JSON-decode failure. Cardinal #1: never lets a stdlib exception
    escape unwrapped.
    """
    try:
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            metadata = os.fstat(stream.fileno())
            if not stat.S_ISREG(metadata.st_mode):
                raise ReportLoadError(f"{path}: report must be a regular file")
            if metadata.st_size > max_bytes:
                raise ReportLoadError(f"{path}: report exceeds the {max_bytes}-byte limit")
            data = stream.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ReportLoadError(f"{path}: report exceeds the {max_bytes}-byte limit")
        return decode_report_json(data, label=str(path))
    except FileNotFoundError as exc:
        raise ReportLoadError(f"report file not found: {path}") from exc
    except OSError as exc:
        raise ReportLoadError(f"cannot read {path} ({type(exc).__name__})") from exc


def decode_report_json(data: bytes, *, label: str = "report") -> RawReport:
    """Decode the exact bytes that an artifact verifier has hashed."""
    try:
        decoded = json.loads(
            data.decode("utf-8"),
            parse_constant=_reject_constant,
            parse_float=_finite_float,
            object_pairs_hook=_unique_members,
        )
    except json.JSONDecodeError as exc:
        raise ReportLoadError(
            f"JSON parse error in {label} at line {exc.lineno}, column {exc.colno}"
        ) from exc
    except (ValueError, RecursionError) as exc:
        raise ReportLoadError(f"JSON parse error in {label}: invalid object or number") from exc
    if not isinstance(decoded, dict):
        raise ReportLoadError(
            f"{label}: report must parse to a mapping, got {type(decoded).__name__}"
        )
    return decoded


def _reject_constant(token: str) -> NoReturn:
    raise ValueError(f"{token} is not a JSON number.")


def _finite_float(value: str) -> float:
    number = float(value)
    if not isfinite(number):
        raise ValueError("JSON number is outside the supported range.")
    return number


def _unique_members(pairs: list[tuple[str, object]]) -> dict[str, object]:
    members = dict(pairs)
    if len(members) != len(pairs):
        raise ValueError("JSON object has duplicate members.")
    return members
