"""Typed exceptions raised by `whatifd.cli_pipeline.build_delta_fn`'s
closure and consumed by `whatifd.pipeline.run_pipeline`'s exception
projection.

These live here (`whatifd.replay`) — NOT in `whatifd.cli_pipeline` —
because the CORE pipeline (`whatifd.pipeline`) reads them via
`isinstance` to project structured fields into `FailureRecord.details`.
Putting them in the CLI-layer module would create a core → CLI
import inversion: every non-CLI caller of `run_pipeline` (e.g.,
programmatic consumers, integration tests) would transitively load
the CLI pipeline module on first trace failure.

The shared module is at the replay-result layer because:
- `_ReplayStageError` projects a kernel `ReplayFailure` into the
  closure surface; replay-result is its natural home.
- `_ScorerStructuralError` fits less neatly but co-locating with
  the replay error keeps pipeline.py's import path single-source.

Cardinal #1: failure classification is type-level (`isinstance`),
NOT convention-based (`getattr` on attribute names).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal, TypeGuard

from whatifd.types.primitives import JsonPrimitive


class _ReplayStageError(Exception):
    """Internal: replay-stage failure raised inside the cli_pipeline
    `delta_fn` closure to signal `run_pipeline`'s exception capture.

    Carries the kernel's `ReplayFailure.code` as a structured
    attribute (NOT only baked into the message). The pipeline reads
    `exc.replay_code` after `isinstance` narrowing so consumers
    walking the report graph see a typed code, not a parsed string.
    The pipeline projects the kernel's replay code and details into
    a replay-stage FailureRecord.
    """

    def __init__(
        self, *, replay_code: str, message: str, details: Mapping[str, JsonPrimitive] | None = None
    ) -> None:
        super().__init__(message)
        self.replay_code = replay_code
        self.details = {} if details is None else details


class _ScorerUnavailableError(Exception):
    """A scorer raised after replay completed."""

    def __init__(self, exc: Exception) -> None:
        super().__init__("Scoring raised after replay completed.")
        self.exc_type = type(exc).__name__


class _ScorerStructuralError(Exception):
    """Missing or invalid scorer output, recorded without its raw value."""

    def __init__(
        self,
        *,
        message: str,
        rationale_classification: str | None = None,
        reason: Literal[
            "invalid_paired_score", "score_trace_mismatch", "identical_output_delta"
        ] = "invalid_paired_score",
    ) -> None:
        super().__init__(message)
        self.rationale_classification = rationale_classification
        self.reason = reason


def is_paired_delta(value: object) -> TypeGuard[int | float]:
    """Accept real numeric paired deltas on the supported scale."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and -1 <= value <= 1


__all__ = ["_ReplayStageError", "_ScorerStructuralError", "_ScorerUnavailableError"]
