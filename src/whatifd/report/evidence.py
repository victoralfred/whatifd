"""Privacy-preserving inputs to the verdict, retained only for forensic runs."""

from __future__ import annotations

import hmac
import secrets
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from whatifd.serialization import canonical_json_bytes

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

    def __init__(self, *, retain_observations: bool) -> None:
        # A fresh secret keeps the commitment useful as a run identifier
        # without providing a dictionary check for raw trace IDs or content.
        self._snapshot = hmac.new(secrets.token_bytes(32), digestmod="sha256")
        self.snapshot_commitment: str | None = None
        self.observations: list[Observation] | None = [] if retain_observations else None
        self.evaluation_complete = False

    def observe_source(self, trace_id: str, signature: bytes) -> None:
        self._snapshot.update(canonical_json_bytes([trace_id, signature.hex()]))

    def finish_selection(self) -> None:
        self.snapshot_commitment = self._snapshot.hexdigest()

    def to_file(self) -> EvidenceFile | None:
        if self.observations is None:
            return None
        return EvidenceFile(
            evaluation_complete=self.evaluation_complete,
            observations=tuple(self.observations) if self.evaluation_complete else (),
        )
