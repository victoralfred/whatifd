"""`DatadogTraceSource` — implementation of `whatifd.adapters.TraceSource`.

Constructor takes a `spans_provider` callable returning an iterable of
normalized Datadog LLM-Observability span dicts; `iter_traces` groups spans
by `trace_id` and projects each trace into a `RawTrace` with content fields
wrapped as `Sensitive[str]`. The runtime contract follows
`whatifd.adapters.protocols.TraceSource`; the conformance harness at
`tests/adapters/conformance.py` is the gating test.

The span dict shape is the Datadog LLM-Obs Export API span attributes,
flattened by `whatifd_datadog.client.make_spans_provider`:

    {
      "trace_id": "...", "span_id": "...", "parent_id": "..." | None,
      "span_kind": "agent" | "llm" | "tool" | "workflow" | "retrieval" | ...,
      "name": "...",
      "input":  {"value": "...", "messages": [...]} ,   # SearchedIO
      "output": {"value": "...", "messages": [...]} ,   # SearchedIO
      "model_name": "...", "tags": [...] | {...}, "meta": {...}, ...
    }
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass

from whatifd.adapters.pii import wrap_pii_attributes
from whatifd.adapters.protocols import (
    AdapterMetadata,
    RawTrace,
    TraceSkipReason,
    TraceSourceError,
)
from whatifd.adapters.span_tree import spans_reach_root
from whatifd.adapters.tool_recording import (
    CAPTURED_IO,
    MISSING,
    captured_io,
    ordered_spans,
    read_captured_io,
    recorded_tool_span,
    structured_input,
)
from whatifd.contract import ToolSpan
from whatifd.resources import DEFAULT_MAX_SOURCE_BYTES, DEFAULT_MAX_SPANS, SpanBudget
from whatifd.serialization.canonical import canonical_json_bytes
from whatifd.types.sensitive import Sensitive
from whatifd.types.statistical import ClusterKeySupport

_log = logging.getLogger(__name__)

ADAPTER_ID = "datadog"

# Datadog LLM-Obs span attribute keys this adapter reads. Defined as
# constants so a future Export-API field rename lands in one place rather
# than scattered through projection logic.
# https://docs.datadoghq.com/llm_observability/evaluations/export_api/
_ATTR_TRACE_ID = "trace_id"
_ATTR_PARENT_ID = "parent_id"
_ATTR_SPAN_KIND = "span_kind"
_ATTR_NAME = "name"
_ATTR_INPUT = "input"
_ATTR_OUTPUT = "output"
# Content slots are excluded from the metadata projection so user content
# never double-exposes through `RawTrace.metadata` (cardinal #5).
_CONTENT_ATTRS = frozenset({_ATTR_INPUT, _ATTR_OUTPUT, CAPTURED_IO})


def _stringify(value: object) -> str:
    """Project an arbitrary attribute value into a canonical string.

    None / empty render as the empty string so downstream `Sensitive[str]`
    wrapping always succeeds with a real `str`. Dicts/lists route through
    `canonical_json_bytes` (stable JSON, not Python repr). Mirrors
    `whatifd_phoenix.source._stringify` and `whatifd_langfuse.source._stringify`.
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    decoded: str = canonical_json_bytes(value).decode("ascii")
    return decoded


def _io_to_str(io_value: object, *, root: bool = False) -> str:
    """Project a Datadog `SearchedIO` (`{value, messages}`) into a string.

    The Export API returns span `input` / `output` as a `SearchedIO` object
    with a `value` (a rendered string) and/or a `messages` array. Prefer
    `value`; fall back to concatenating message `content` fields; preserve
    structured child payloads as JSON. Root content must be usable text.
    Plain strings (some spans store the raw string) pass through.
    """
    if io_value is None:
        return ""
    if isinstance(io_value, str):
        return io_value
    if isinstance(io_value, dict):
        value = io_value.get("value")
        if isinstance(value, str) and value.strip():
            return value
        messages = io_value.get("messages")
        if isinstance(messages, list) and messages:
            parts = [
                content
                for m in messages
                if isinstance(m, dict)
                and isinstance(content := m.get("content"), str)
                and content.strip()
            ]
            if parts:
                return "\n".join(parts)
    # An empty envelope such as {"messages": []} is not a recorded answer.
    return "" if root else _stringify(io_value)


def _wrap_user_content_in_span(span: dict[str, object]) -> dict[str, object]:
    """Return a shallow copy of `span` with `input` and `output` wrapped as
    `Sensitive[str]`.

    Cardinal #5 boundary: any span attribute that may carry user content is
    wrapped at adapter ingress so the classifier callable (and any other
    downstream consumer) sees a `Sensitive[str]` rather than a raw
    user-content string. Original spans are NOT mutated — the caller may
    reuse them.
    """
    if _ATTR_INPUT not in span and _ATTR_OUTPUT not in span:
        return span
    wrapped: dict[str, object] = dict(span)
    wrapped[CAPTURED_IO] = captured_io(span, _ATTR_INPUT, _ATTR_OUTPUT)
    if _ATTR_INPUT in wrapped:
        wrapped[_ATTR_INPUT] = Sensitive(
            _io_to_str(wrapped[_ATTR_INPUT]), classification="user_content"
        )
    if _ATTR_OUTPUT in wrapped:
        wrapped[_ATTR_OUTPUT] = Sensitive(
            _io_to_str(wrapped[_ATTR_OUTPUT]), classification="user_content"
        )
    return wrapped


def _project_tool_span(span: dict[str, object]) -> ToolSpan:
    """Project a non-root Datadog span into a typed `ToolSpan` (#108).

    Content (`input` / `output`) arrives pre-wrapped as `Sensitive[str]` from
    `_wrap_user_content_in_span`, so it passes straight through `ToolSpan`'s
    before-validator. Structural attributes route through
    `wrap_pii_attributes` so any registered-PII key is wrapped, satisfying
    `ToolSpan`'s attribute validator.

    ## Caller precondition
    The call site uses `s is not root` (identity, not equality) to exclude
    the root span; callers MUST pass the same span dict instance selected as
    `root`. Mirrors the Phoenix adapter's documented precondition.
    """
    name = span.get(_ATTR_NAME) or span.get(_ATTR_SPAN_KIND) or "tool"
    kind = span.get(_ATTR_SPAN_KIND) or "tool"
    attributes = {k: v for k, v in span.items() if k not in _CONTENT_ATTRS}
    # input/output are already Sensitive[str] (or absent) from
    # _wrap_user_content_in_span. The span dict is `dict[str, object]`, so
    # narrow back to `Sensitive[str] | None` with an isinstance check rather
    # than leaking `object` into ToolSpan's typed field (no blind cast).
    raw_input = span.get(_ATTR_INPUT)
    raw_output = span.get(_ATTR_OUTPUT)
    if kind == "tool":
        arguments, result = read_captured_io(span)
        return recorded_tool_span(
            name=span.get(_ATTR_NAME),
            invocation_id=span.get("tool_id") or span.get("span_id"),
            arguments=arguments.get("value", MISSING)
            if isinstance(arguments, dict) and ("value" in arguments or "messages" in arguments)
            else arguments,
            result=result.get("value", MISSING)
            if isinstance(result, dict) and ("value" in result or "messages" in result)
            else result,
            result_is_json=span.get("output_mime_type") == "application/json",
            input_text=raw_input if isinstance(raw_input, Sensitive) else None,
            attributes=wrap_pii_attributes(attributes),
        )
    return ToolSpan(
        name=str(name),
        kind=str(kind),
        input=raw_input if isinstance(raw_input, Sensitive) else None,
        output=raw_output if isinstance(raw_output, Sensitive) else None,
        attributes=wrap_pii_attributes(attributes),
    )


def _trace_root(spans: list[dict[str, object]]) -> dict[str, object]:
    """Resolve the structural root before deriving tags, session or replay inputs."""
    parents: dict[str, str | None] = {}
    root = None
    root_id = None
    for span in spans:
        span_id = span.get("span_id")
        parent = span.get(_ATTR_PARENT_ID)
        if not isinstance(span_id, str) or not span_id.strip() or span_id in parents:
            raise TraceSourceError(TraceSourceError.Reason.DATADOG_SPAN_TREE)
        if parent is not None and not isinstance(parent, str):
            raise TraceSourceError(TraceSourceError.Reason.DATADOG_SPAN_TREE)
        if not parent:
            if root is not None:
                raise TraceSourceError(TraceSourceError.Reason.DATADOG_SPAN_TREE)
            root, root_id = span, span_id
        parents[span_id] = parent or None
    if root is None or root_id is None or not spans_reach_root(parents, root_id):
        raise TraceSourceError(TraceSourceError.Reason.DATADOG_SPAN_TREE)
    return root


@dataclass(frozen=True, slots=True)
class DatadogTraceSource:
    """Datadog LLM Observability `TraceSource` adapter (read-only).

    Construct with:

    - `spans_provider`: a zero-argument callable returning an iterable of
      normalized Datadog LLM-Obs span dicts (see module docstring for the
      shape). Wire it from `whatifd_datadog.client.make_spans_provider`, or
      any source emitting the same dict shape (offline tests pass a list).
    - `cohort_classifier`: a callable mapping the span list of a single
      trace to a cohort name (`"failure"` / `"baseline"` for failure-rescue;
      `"baseline"` only for regression-check). Receives the full span list
      so classifiers can read non-root attributes (e.g., a tag on a tool
      span).
    - `max_traces`: optional cap on total iteration. None = unbounded.
    - `sdk_version`: optional override for the transport version string.
    """

    spans_provider: Callable[[], Iterable[dict[str, object]]]
    cohort_classifier: Callable[[list[dict[str, object]]], str]
    max_traces: int | None = None
    sdk_version: str | None = None
    max_source_spans: int = DEFAULT_MAX_SPANS
    max_source_bytes: int = DEFAULT_MAX_SOURCE_BYTES

    def iter_traces(self) -> Iterator[RawTrace]:
        spans_by_trace: defaultdict[str, list[dict[str, object]]] = defaultdict(list)
        budget = SpanBudget(self.max_source_spans, self.max_source_bytes)
        for span in self.spans_provider():
            budget.add(span)
            if not isinstance(span, dict):
                raise TraceSourceError(TraceSourceError.Reason.INVALID_RESPONSE)
            trace_id = span.get(_ATTR_TRACE_ID)
            if not isinstance(trace_id, str) or not trace_id.strip():
                raise TraceSourceError(TraceSourceError.Reason.INVALID_RESPONSE)
            # Cardinal #5: pre-wrap input/output on EVERY span (not just the
            # root) before the classifier sees them — a child span may carry
            # user content in its own input/output (e.g., a sub-agent call).
            try:
                spans_by_trace[trace_id].append(_wrap_user_content_in_span(span))
            except (TypeError, ValueError, RecursionError):
                raise TraceSourceError(TraceSourceError.Reason.INVALID_RESPONSE) from None

        for emitted, trace_id in enumerate(tuple(spans_by_trace)):
            if self.max_traces is not None and emitted >= self.max_traces:
                return
            spans = spans_by_trace.pop(trace_id)
            yield self._project(trace_id, spans)

    def adapter_metadata(self) -> AdapterMetadata:
        from whatifd_datadog import __version__ as package_version

        return AdapterMetadata(
            adapter_id=ADAPTER_ID,
            package_version=package_version,
            sdk_version=self.sdk_version or _resolve_sdk_version(),
        )

    def cluster_key_support(self) -> ClusterKeySupport:
        return ClusterKeySupport(available_keys=("session_id",))

    def _project(self, trace_id: str, spans: list[dict[str, object]]) -> RawTrace:
        root = _trace_root(spans)
        captured_input, captured_output = read_captured_io(root)
        question = _io_to_str(captured_input, root=True)
        answer = _io_to_str(captured_output, root=True)
        session_id = root.get("session_id")
        cluster_key = session_id if isinstance(session_id, str) else None
        cohort = self.cohort_classifier(spans)
        metadata = wrap_pii_attributes({k: v for k, v in root.items() if k not in _CONTENT_ATTRS})
        if not question.strip() or not answer.strip():
            # Keep the unit eligible for the same tag filters and session grouping.
            return RawTrace(
                trace_id=trace_id,
                cohort=cohort,
                user_message=Sensitive("", classification="user_content"),
                original_response=Sensitive("", classification="user_content"),
                cluster_key=cluster_key,
                metadata=metadata,
                skip_reason=TraceSkipReason.ROOT_CONTENT_MISSING,
            )

        # Project non-root spans into `RawTrace.tool_spans`. Identity
        # comparison (`s is not root`) is correct because `root` was picked
        # from `spans`.
        tool_spans = [
            _project_tool_span(s)
            for s in ordered_spans(
                [span for span in spans if span is not root],
                _span_start,
                include=lambda span: str(span.get(_ATTR_SPAN_KIND) or "tool").lower() == "tool",
            )
        ]
        return RawTrace(
            trace_id=trace_id,
            cohort=cohort,
            user_message=Sensitive(question, classification="user_content"),
            original_response=Sensitive(answer, classification="user_content"),
            tool_spans=tool_spans,
            cluster_key=cluster_key,
            replay_context=structured_input(captured_input),
            metadata=metadata,
        )


def _span_start(span: dict[str, object]) -> int | None:
    value = span.get("start_ns")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _resolve_sdk_version() -> str | None:
    """Best-effort transport version (`httpx`) read lazily so importing this
    module doesn't require the `[live]` extra. Returns None if httpx isn't
    installed — the resulting `AdapterMetadata.sdk_version` is None, which
    the manifest accepts."""
    try:
        import httpx  # type: ignore[import-not-found,unused-ignore]

        version = getattr(httpx, "__version__", None)
        sdk_version: str | None = version
        return sdk_version
    except ImportError:
        _log.debug(
            "httpx not installed; AdapterMetadata.sdk_version will be None. "
            "Install via `pip install whatifd-datadog[live]` for the Export "
            "API client."
        )
        return None
