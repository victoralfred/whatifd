"""Opt-in provenance for experimental comparisons between trusted bundles."""

from __future__ import annotations

import hmac
import os
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from whatifd.serialization import canonical_json_bytes

Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class ComparisonFingerprint(BaseModel):
    """Keyed fingerprints omit source identifiers and scorer configuration text."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    version: Literal[1] = 1
    snapshot: Digest
    selection: Digest
    scorer: Digest


def comparison_key() -> bytes | None:
    value = os.getenv("WHATIFD_COMPARISON_KEY")
    if not value:
        return None
    if not re.fullmatch(r"[a-fA-F0-9]{64}", value):
        raise ValueError("WHATIFD_COMPARISON_KEY must be a 32-byte key encoded as 64 hex digits.")
    return bytes.fromhex(value)


def fingerprint(key: bytes, purpose: str, data: object) -> str:
    return hmac.digest(
        key, canonical_json_bytes(["whatifd-comparison-v1", purpose, data]), "sha256"
    ).hex()
