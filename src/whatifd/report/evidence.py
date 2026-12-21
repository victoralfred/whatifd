"""Privacy-preserving inputs to the verdict, retained only for forensic runs."""

from __future__ import annotations

import hmac
import secrets
from typing import TYPE_CHECKING, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from whatifd.serialization import canonical_json_bytes
from whatifd.types.sensitive import Sensitive

if TYPE_CHECKING:
    from whatifd.adapters.protocols import RawTrace


def _comparison_value(value: object) -> object:
    if isinstance(value, Sensitive):
        return _comparison_value(
            value.unwrap(reason="comparison: fingerprint recorded scorer inputs")
        )
    if isinstance(value, dict):
        return {key: _comparison_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_comparison_value(item) for item in value]
    return value


ObservationState = Literal["unusable", "replay_failed", "score_failed", "scored", "stage_unknown"]


class Observation(BaseModel):
    """One selected unit, identified only by its order within the run."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    sequence: int = Field(ge=1)
    cohort: str
    state: ObservationState
    delta: float | None = Field(ge=-1.0, le=1.0, allow_inf_nan=False)
    failure_code: str | None
    recorded_tools: bool
    recorded_context: bool

    @model_validator(mode="after")
    def _consistent_outcome(self) -> Self:
        if self.state == "scored":
            if self.delta is None or self.failure_code is not None:
                raise ValueError("A scored unit requires a delta and no failure.")
        elif self.delta is not None or not self.failure_code:
            raise ValueError("A failed unit requires a failure code and no delta.")
        return self


class EvidenceFile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    version: Literal[1] = 1
    evaluation_complete: bool
    observations: tuple[Observation, ...]

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if not self.evaluation_complete and self.observations:
            raise ValueError("An interrupted evaluation has no published observations.")
        if any(row.sequence != index for index, row in enumerate(self.observations, start=1)):
            raise ValueError("Evidence must contain consecutive run-local observation IDs.")
        return self


class EvidenceCapture:
    """Capture a run-local snapshot commitment and optionally keep decision inputs."""

    def __init__(self, *, retain_observations: bool, comparison_key: bytes | None = None) -> None:
        # A fresh secret keeps the commitment useful as a run identifier
        # without providing a dictionary check for raw trace IDs or content.
        self._snapshot = hmac.new(secrets.token_bytes(32), digestmod="sha256")
        self._comparison = (
            hmac.new(comparison_key, b"whatifd-comparison-v1/snapshot\0", "sha256")
            if comparison_key is not None
            else None
        )
        self.snapshot_commitment: str | None = None
        self.comparison_snapshot: str | None = None
        self.observations: list[Observation] | None = [] if retain_observations else None
        self.evaluation_complete = False

    def observe_source(self, trace: RawTrace, signature: bytes) -> None:
        record = canonical_json_bytes([trace.trace_id, signature.hex()])
        self._snapshot.update(record)
        if self._comparison is not None:
            try:
                # The scorer receives the full original tool spans. Their
                # attributes and extension fields also affect comparability.
                scorer_inputs = canonical_json_bytes(
                    [
                        [_comparison_value(span.attributes), _comparison_value(span.model_extra)]
                        for span in trace.tool_spans
                    ]
                )
            except (TypeError, ValueError, RecursionError):
                self._comparison = None
                return
            self._comparison.update(record)
            self._comparison.update(scorer_inputs)

    def finish_selection(self) -> None:
        self.snapshot_commitment = self._snapshot.hexdigest()
        if self._comparison is not None:
            self.comparison_snapshot = self._comparison.hexdigest()

    def to_file(self) -> EvidenceFile | None:
        if self.observations is None:
            return None
        return EvidenceFile(
            evaluation_complete=self.evaluation_complete,
            observations=tuple(self.observations) if self.evaluation_complete else (),
        )
