"""Wire-boundary helpers for `whatifd.statistical` outputs.

Cardinal #4 (determinism opt-in per field): in-memory floats are
not byte-stable across platforms; the wire-canonical view is
`DecimalString`. This module's `to_decimal_string` wraps the
common `f"{value:.{precision}f}"` boilerplate so callers wiring
`BootstrapResult` (or any other statistical output) into a wire
shape don't have to repeat the format string at every site.

Lives in its own module (not on the bootstrap helper itself)
because it's a generic boundary helper — Holm-correction outputs
in Phase E.3 will use the same helper.
"""

from __future__ import annotations

import math
from decimal import Decimal

from whatifd.types.primitives import DecimalString


def decision_decimal(value: float) -> DecimalString:
    """Retain the shortest round-trip decimal, padded to at least three places.

    Decimal expands exponent notation without rounding. The fixed minimum
    preserves the wire form of existing three-place medians and thresholds.
    """
    if not math.isfinite(value):
        raise ValueError("decision_decimal requires a finite value")
    whole, _, fraction = format(Decimal(str(value)), "f").partition(".")
    return DecimalString(f"{whole}.{fraction.ljust(3, '0')}")


def to_decimal_string(value: float, precision: int = 3) -> DecimalString:
    """Format a float as a `DecimalString` for the wire boundary.

    `precision` defaults to 3 — the convergent display precision
    for display only. Use `decision_decimal` for policy inputs. Callers wanting
    different precision (e.g., a probability surface that needs
    4-5 decimal places) override explicitly.

    Non-finite values and negative precision raise `ValueError` so
    `nan` and `inf` cannot be emitted as decimal strings.

    Cardinal #4: the wire shape is the deterministic surface.
    Floats produced by the bootstrap or any other statistical
    function MUST round-trip through this helper before crossing
    into a `CohortResult` / `ReportV01` field.
    """
    if not math.isfinite(value):
        raise ValueError("to_decimal_string requires a finite value")
    if precision < 0:
        raise ValueError(
            f"to_decimal_string: precision must be >= 0, got {precision}. "
            "Use precision=0 for integer-precision wire output."
        )
    return DecimalString(f"{value:.{precision}f}")
