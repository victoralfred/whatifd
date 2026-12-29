"""Adapter protocols + result types.

Phase 4A.1. Two `Protocol`s — `TraceSource` and `Scorer` — and the
small data classes they exchange with core. No implementation.

## Why Protocol, not ABC

Adapter packages are external (`whatifd-langfuse`, `whatifd-inspect-ai`)
and may want to implement the protocol via a callable, a class, or
a module-level shim. `runtime_checkable` Protocol matches the
existing `whatifd.contract.Runner` pattern and gives us `isinstance`
checks at the boundary without forcing inheritance.

## Cardinal alignment

- **#1 failures-as-data:** the protocols don't raise for typed
  adapter problems — failures surface as `RawTrace.skip_reason` or
  `JudgeResult.score is None`. Genuine boundary errors (network
  outage mid-stream, unparseable response) propagate as exceptions
  that the replay/score pipeline converts into `FailureRecord` /
  `ReplayFailure` per cardinal #1.
- **#5 Sensitive[T] at the boundary:** every text field that
  carries user content (`RawTrace.user_message`,
  `RawTrace.original_response`, `JudgeResult.rationale`) is typed
  `Sensitive[str]`. The conformance harness (Phase 4A.2) and
  graph-walk (`whatifd.serialization.graph_walk`) enforce this at
  test and serialization boundaries.
- **#6 typed boundaries:** result types are Pydantic models with
  `extra="forbid"` so an adapter can't smuggle a free-form dict
  into the report shape.
- **#10 statistical claims:** `TraceSource.cluster_key_support()`
  is mandatory — the methodology disclosure depends on knowing
  whether the adapter can supply cluster keys.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator

from whatifd.adapters.pii import (
    PII_ATTRIBUTE_KEYS,
    PIIAttributeTypeError,
    format_pii_violation,
)
from whatifd.cache.keying import CacheKeyComponents
from whatifd.contract import ScoreCase, ToolSpan
from whatifd.types.primitives import JsonPrimitive
from whatifd.types.sensitive import Sensitive
from whatifd.types.statistical import ClusterKeySupport


@dataclass(frozen=True, slots=True)
class AdapterMetadata:
    """Adapter identity surfaced into `RunManifest` and the report's
    methodology disclosure.

    `adapter_id` is the short string used by the loader (e.g.,
    `"langfuse"`, `"inspect_ai"`, `"stub"`); `package_version` is
    the adapter package's own version string (PEP 440); `sdk_version`
    is the upstream SDK version (Langfuse / Inspect AI), `None` if
    the adapter doesn't wrap a third-party SDK.

    Frozen + slotted to match the rest of the type system (cardinal
    #6); these values are recorded once per run and never mutated.
    """

    adapter_id: str
    package_version: str
    sdk_version: str | None = None


@dataclass(frozen=True, slots=True)
class ToolRecordingFailure:
    """Safe diagnostics for a tool transcript the adapter could not collect."""

    reason: str
    exception_type: str | None = None
    http_status: int | None = None

    def details(self) -> dict[str, JsonPrimitive]:
        details: dict[str, JsonPrimitive] = {"reason": self.reason}
        if self.exception_type is not None:
            details["exception_type"] = self.exception_type
        if self.http_status is not None:
            details["http_status"] = self.http_status
        return details


class TraceSourceError(ValueError):
    """The provider snapshot could not be collected safely."""

    class Reason(StrEnum):
        AUTHENTICATION = "authentication failed. Check the provider's read credentials."
        RATE_LIMITED = "rate limited. Retry after the provider's rate-limit window."
        REQUEST_FAILED = "request failed. Check provider availability and connectivity."
        INVALID_RESPONSE = "returned malformed data. Check the provider's export format."
        PAGINATION = "returned invalid pagination. Retry the export."
        PAGE_LIMIT = "exceeded the page budget. Narrow the export window."
        SPAN_LIMIT = "exceeded the span budget. Narrow the export window."
        PAYLOAD_LIMIT = "exceeded its payload byte budget. Narrow the export window."
        REQUEST_TIMEOUT = (
            "timed out while collecting the snapshot. Narrow the export window or retry."
        )
        OBSERVATION_LIMIT = "exceeded the observation limit. Narrow the Langfuse query window."
        INVALID_WINDOW = "requires increasing, timezone-aware Langfuse query bounds."
        LEGACY_UNAVAILABLE = (
            "does not support legacy Langfuse reads. Use SDK v4 or Observations v2."
        )
        CLIENT_SETUP = (
            "could not initialize the Langfuse SDK. Check LANGFUSE_HOST and the installed SDK."
        )
        DATADOG_SPAN_TREE = (
            "returned an invalid Datadog span tree. Export one root and all linked spans "
            "with unique span IDs per trace."
        )
        PHOENIX_TAGS = (
            "returned ambiguous Phoenix tags. Supply one root per trace and consistent "
            "lists of nonempty tag strings without surrounding whitespace."
        )
        PHOENIX_FAILURE_FLAG = (
            "returned an invalid Phoenix tag.failed. Supply consistent true or false flags "
            "for each span."
        )
        DATADOG_CLIENT_SETUP = "requires HTTPX. Install the whatifd-datadog[live] extra."

    def __init__(
        self,
        reason: Reason,
        *,
        http_status: int | None = None,
        exception_type: str | None = None,
    ) -> None:
        self.reason = reason
        self.http_status = http_status
        self.exception_type = exception_type
        super().__init__(reason.value)


class TraceSkipReason(StrEnum):
    """Adapter diagnostics safe to include in a report."""

    ROOT_MISSING = "root_span_missing"
    ROOT_AMBIGUOUS = "root_span_ambiguous"
    ROOT_CONTENT_MISSING = "root_content_missing"
    WINDOW_INCOMPLETE = "trace_exceeds_query_window"
    SPAN_TREE_INVALID = "span_tree_invalid"
    SPAN_INVALID = "span_invalid"
    SPAN_CONTENT_INVALID = "span_content_invalid"


class RawTrace(BaseModel):
    """One trace as the adapter sees it, before projection into
    `whatifd.contract.TraceInput`.

    The adapter is responsible for:
      1. Wrapping `user_message` and `original_response` as
         `Sensitive[str]` (cardinal #5).
      2. Setting `cluster_key` when the source can supply one
         (per `cluster_key_support()` declaration).
      3. Setting `skip_reason` to a non-None string when the trace
         is structurally unusable (e.g., no user message, malformed
         tool span). Skipped traces still flow through so the
         pipeline records the skip in `FailureRecord`s rather than
         silently dropping rows (cardinal #1).
    """

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    trace_id: str = Field(..., description="Stable identifier from the source backend.")
    cohort: str = Field(
        ...,
        description=(
            "Cohort label assigned by the source-side selection rule. v0.1 "
            'expects `"failure"` or `"baseline"`; the schema deliberately '
            "leaves this `str` so future cohort families don't break adapters."
        ),
    )
    user_message: Sensitive[str] = Field(
        ..., description="The original user input. Wrapped at the adapter boundary."
    )
    original_response: Sensitive[str] = Field(
        ..., description="The original agent response. Wrapped at the adapter boundary."
    )
    replay_context: Sensitive[str] | None = Field(
        default=None, description="Recorded structured input as a JSON object."
    )
    tool_recording_error: ToolRecordingFailure | None = Field(
        default=None, description="Why a required tool transcript could not be collected."
    )
    # `tool_spans` is the typed `whatifd.contract.ToolSpan` (issue #108):
    # tool input/output are `Sensitive[str]` and `attributes` enforce the
    # `PII_ATTRIBUTE_KEYS` contract, matching `ReplayOutput.tool_spans`. A
    # plain `dict` still coerces (ToolSpan's before-validator wraps string
    # content) so adapter call sites that build dicts keep working during
    # the 108a soft window.
    tool_spans: list[ToolSpan] = Field(
        default_factory=list,
        description="Per-tool spans recorded in the original trace (typed ToolSpan, #108).",
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Free-form trace metadata pulled from the source tracer. "
            "Values at keys in `whatifd.adapters.PII_ATTRIBUTE_KEYS` "
            "MUST be `Sensitive[str]` or `None`; the model validator "
            "enforces this at construction time. Use "
            "`whatifd.adapters.wrap_pii_attributes(...)` to wrap the "
            "raw dict at the adapter boundary — that's the typical "
            "happy path. Cardinal #5."
        ),
    )
    cluster_key: str | None = Field(
        default=None,
        description=(
            "Cluster key for stratified bootstrap (cardinal #10). "
            "`None` when the source has no cluster signal or the adapter "
            "declares `cluster_key_support().supported is False`."
        ),
    )
    skip_reason: str | None = Field(
        default=None,
        description=(
            "Non-None when the trace is structurally unusable. Adapters may supply custom "
            "reasons. Only registered TraceSkipReason strings are included verbatim in reports."
        ),
    )

    @model_validator(mode="after")
    def _enforce_pii_attribute_wrapping(self) -> RawTrace:
        """Boundary enforcement for cardinal #5 (PII at known-PII
        attribute keys must be wrapped).

        For each key in `PII_ATTRIBUTE_KEYS` that appears in
        `metadata`, the value must be `Sensitive[str]` or `None`. A
        raw `str` (or any other type) at a registered PII key fails
        validation at construction — *before* the trace flows
        through the replay / scoring / serialization pipeline.

        Per `references/enforcement.md`'s hierarchy of strength,
        this is layer (a) of the cardinal-#5 chain: type-level
        prevention via the Pydantic boundary check. Pre-serialization
        graph-walk (`assert_no_unredacted_sensitive`) is layer (b);
        the JSON encoder fallback is layer (c). Catching at layer
        (a) means an adapter author who forgets to call
        `wrap_pii_attributes` sees the failure at the first
        `RawTrace(...)` construction in their integration test,
        not after a full pipeline run.

        The validator is mode='after' so it sees the post-coercion
        dict (Pydantic has already validated the outer
        `dict[str, Any]` shape). It does NOT walk nested values
        under non-PII keys — those are legitimately free-form
        tooling state per the docstring on `metadata`.

        Routes the violation message through `format_pii_violation`
        so the text stays in sync with the helper's
        `PIIAttributeTypeError` surface — a future registry-shape
        change updates both callers consistently.
        """
        for key, value in self.metadata.items():
            if key not in PII_ATTRIBUTE_KEYS:
                continue
            if value is None or isinstance(value, Sensitive):
                continue
            # Cardinal #1 taxonomy symmetry: both the helper-surface
            # raise (`wrap_pii_attributes`) and this validator-surface
            # raise use `PIIAttributeTypeError`. A single exception
            # class for one structural concern simplifies the public
            # API — callers `pytest.raises(PIIAttributeTypeError)` or
            # `except PIIAttributeTypeError` covers both paths.
            # Pydantic propagates `TypeError` subclasses directly
            # (verified empirically), so this does NOT get wrapped
            # into `ValidationError`; the exception surfaces as
            # `PIIAttributeTypeError` to the caller.
            raise PIIAttributeTypeError(
                format_pii_violation(
                    key,
                    f"unwrapped ({type(value).__name__})",
                    context=(
                        "Cardinal #5: PII-bearing attributes must be "
                        "wrapped as `Sensitive[str]` at the adapter "
                        "boundary"
                    ),
                )
            )
        return self


class JudgeResult(BaseModel):
    """One scorer output. Projected from `ScoreCase` by `Scorer.score`.

    `score` carries the scorer's numeric result. A scorer wired into
    `whatifd fork` must return the paired delta (candidate minus original
    on a shared [0, 1] scale), a finite value in [-1, 1]. `None` indicates
    a structural scoring failure. The pipeline records missing or invalid
    scores as failures rather than substituting a neutral value.
    `trace_id` must match the input `ScoreCase.trace_id`.
    """

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    trace_id: str = Field(..., description="Trace ID from the scored case.")
    score: float | None = Field(
        ...,
        description=(
            "Numeric scorer result. Fork requires a finite paired delta in [-1, 1]. "
            "None signals a structural scoring failure."
        ),
    )
    rationale: Sensitive[str] = Field(
        ...,
        description="Judge rationale. Wrapped at the adapter boundary (cardinal #5).",
    )
    judge_model_id: str = Field(
        ..., description="Provider model identifier (e.g., `claude-opus-4-7`)."
    )
    judge_model_snapshot: str | None = Field(
        default=None,
        description=(
            "Provider snapshot/version pin if the provider exposes one. "
            "`None` if absent — adapters MUST pass `None` explicitly so "
            "the cache-key field shape is constant."
        ),
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="Free-form per-score metadata (token counts, latency, etc.).",
    )


@runtime_checkable
class TraceSource(Protocol):
    """Protocol for trace-source adapters.

    Concrete implementations live in separate packages
    (`whatifd-langfuse`, `whatifd/adapters/stub.py`). The conformance
    harness (Phase 4A.2) parameterizes over the protocol and is the
    single source of truth for "what makes a trace source valid".

    TODO(Phase 4A.2): `runtime_checkable` `isinstance(...)` only
    verifies attribute presence — it does NOT catch signature drift
    (wrong argument counts, swapped return types, etc.). The
    conformance harness at `tests/adapters/test_conformance.py`
    invokes each method with realistic inputs and asserts return
    shapes, which IS the gate for signature drift. New contributors
    extending this protocol should add a matching conformance case
    in the same PR.
    """

    def iter_traces(self) -> Iterator[RawTrace]:
        """Stream traces. MUST be a generator/iterator — Phase 4
        explicitly forbids returning a list to keep memory bounded
        for large backfills."""
        ...

    def adapter_metadata(self) -> AdapterMetadata:
        """Identity surfaced into `RunManifest`."""
        ...

    def cluster_key_support(self) -> ClusterKeySupport:
        """Declare whether this source can supply cluster keys
        (cardinal #10). Drives `MethodologyDisclosure.bootstrap.cluster_key`
        — a source that returns `supported=False` forces the
        clustering policy to fall back to per-trace bootstrap with
        the appropriate disclosure."""
        ...


@runtime_checkable
class Scorer(Protocol):
    """Protocol for scorer adapters.

    Implementations consume `ScoreCase` (constructed by `whatifd`
    core from a `RawTrace` projection plus the user runner's
    `ReplayOutput`) and produce `JudgeResult`. Cache-key components
    flow through `cache_key_components()` so the cache subsystem
    can hash them deterministically without ever seeing raw judge
    prompts (cardinal #5: hashes pre-computed at the boundary).

    TODO(Phase 4A.2): same caveat as `TraceSource` — isinstance only
    checks attribute presence; signature drift is caught by the
    conformance harness at `tests/adapters/test_conformance.py`.
    """

    def score(self, case: ScoreCase) -> JudgeResult:
        """Run the judge. Adapters wrap any free-text outputs in
        `Sensitive[str]` before construction."""
        ...

    def cache_key_components(self, case: ScoreCase) -> CacheKeyComponents:
        """Return the full set of components for cache keying.
        Hash fields MUST be pre-hashed (the `CacheKeyComponents`
        `__post_init__` validates hex-digest shape — raw text fails
        construction)."""
        ...

    def adapter_metadata(self) -> AdapterMetadata:
        """Identity surfaced into `RunManifest`."""
        ...
