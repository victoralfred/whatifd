"""`PhoenixTraceSource` — implementation of `whatifd.adapters.TraceSource`.

Constructor takes a `spans_provider` callable returning an iterable
of OpenInference-shaped span dicts; `iter_traces` groups spans by
`context.trace_id` and projects each trace into a `RawTrace` with
content fields wrapped as `Sensitive[str]`. The runtime contract
follows `whatifd.adapters.protocols.TraceSource`; the conformance
harness at `tests/adapters/conformance.py` is the gating test.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from math import isnan

from whatifd.adapters.pii import PII_ATTRIBUTE_KEYS, wrap_pii_attributes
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
    datetime_order,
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

ADAPTER_ID = "phoenix"

# OpenInference attribute keys this adapter reads. Defined as
# constants so a future OpenInference-spec revision (e.g.,
# `input.value` → `llm.input_messages`) lands in one place rather
# than scattered through projection logic. See
# https://github.com/Arize-ai/openinference/blob/main/spec/semantic_conventions.md
_ATTR_INPUT = "input.value"
_ATTR_OUTPUT = "output.value"
_ATTR_TRACE_ID = "context.trace_id"
_ATTR_SPAN_ID = "context.span_id"
_ATTR_PARENT_ID = "parent_id"
_ATTR_SPAN_KIND = "openinference.span.kind"
_ATTR_TOOL_NAME = "tool.name"
_FAILURE_FLAGS = ("tag.failed", "attributes.tag.failed")
_NORMALIZED_ATTRIBUTES = PII_ATTRIBUTE_KEYS | {
    _ATTR_INPUT,
    _ATTR_OUTPUT,
    _ATTR_SPAN_KIND,
    _ATTR_TOOL_NAME,
    "tags",
    "input.mime_type",
    "output.mime_type",
    "tool_call.id",
    "tool_call.function.name",
    "tool_call.function.arguments",
}
_UNUSABLE_SPAN_IDENTITY = (
    _ATTR_TRACE_ID,
    _ATTR_SPAN_ID,
    _ATTR_PARENT_ID,
    _ATTR_SPAN_KIND,
    "session.id",
)


def _missing(value: object) -> bool:
    # Phoenix DataFrames can fill absent string columns with float NaN.
    return value is None or (isinstance(value, float) and isnan(value))


def _unusable_span_classification_fields(span: Mapping[str, object]) -> dict[str, object]:
    """Keep grouping, tags and explicit cohort flags when a span's content is malformed."""
    fields: dict[str, object] = {
        key: value for key in _UNUSABLE_SPAN_IDENTITY if isinstance(value := span.get(key), str)
    }
    if "tags" in span:
        fields["tags"] = span["tags"]
    for key in _FAILURE_FLAGS:
        if isinstance(flag := span.get(key), bool):
            fields[key] = flag
    return wrap_pii_attributes(fields)


def _tags(value: object) -> list[str]:
    """Selection uses set membership. Compare aliases independently of order."""
    if not isinstance(value, (list, tuple)):
        raise TraceSourceError(TraceSourceError.Reason.PHOENIX_TAGS)
    labels: set[str] = set()
    for label in value:
        if not isinstance(label, str) or not label or label != label.strip():
            raise TraceSourceError(TraceSourceError.Reason.PHOENIX_TAGS)
        labels.add(label)
    return sorted(labels)


def _failure_flag(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "false"):
            return text == "true"
    raise TraceSourceError(TraceSourceError.Reason.PHOENIX_FAILURE_FLAG)


def _normalize_span(record: Mapping[str, object]) -> tuple[dict[str, object], bool]:
    """Normalize Phoenix DataFrame rows, nested SDK spans, and flat OpenInference records."""
    span: dict[str, object] = {}
    conflict = False

    def add(key: str, value: object) -> None:
        nonlocal conflict
        if _missing(value):
            return
        # Parse before alias comparison (0 == False in Python) and before
        # reducing malformed rows to their safe classification fields.
        if key == "tags":
            value = _tags(value)
            if key in span and span[key] != value:
                raise TraceSourceError(TraceSourceError.Reason.PHOENIX_TAGS)
        if key in _FAILURE_FLAGS:
            value = _failure_flag(value)
            if any(alias in span and span[alias] != value for alias in _FAILURE_FLAGS):
                raise TraceSourceError(TraceSourceError.Reason.PHOENIX_FAILURE_FLAG)
        if key == _ATTR_SPAN_KIND and isinstance(value, str):
            value = value.upper()
        if key in span and span[key] != value:
            if key == _ATTR_TRACE_ID:
                raise TraceSourceError(TraceSourceError.Reason.INVALID_RESPONSE)
            conflict = True
        else:
            span[key] = value

    def add_attribute(key: str, value: object) -> None:
        add(key if key in _NORMALIZED_ATTRIBUTES else f"attributes.{key}", value)

    for key, value in record.items():
        if key == "context" and isinstance(value, Mapping):
            add(_ATTR_TRACE_ID, value.get("trace_id"))
            add(_ATTR_SPAN_ID, value.get("span_id"))
        elif key == "attributes" and isinstance(value, Mapping):
            for name, attribute in value.items():
                if isinstance(name, str):
                    add_attribute(name, attribute)
                else:
                    conflict = True
        elif key == "span_kind":
            add(_ATTR_SPAN_KIND, value)
        elif key == "span_id":
            add(_ATTR_SPAN_ID, value)
        elif key.startswith("attributes."):
            add_attribute(key.removeprefix("attributes."), value)
        elif key not in ("context", "attributes", CAPTURED_IO):
            add(key, value)
        elif key != CAPTURED_IO and not _missing(value):
            conflict = True
    # Flat OpenInference records can explicitly supply a native JSON null.
    # Phoenix export placeholders are absent values and stay excluded.
    if record.get(_ATTR_OUTPUT, MISSING) is None:
        span.setdefault(_ATTR_OUTPUT, None)
    return span, conflict


def _stringify(value: object) -> str:
    """Project an OpenInference attribute value into a canonical string.

    Phoenix attributes are typed Any in practice — string is the
    common case (Phoenix renders dict/list payloads as JSON before
    storing), but tool-call outputs and structured response payloads
    occasionally arrive as raw dicts/lists. Using `str(value)` on
    those produces Python-repr garbage (`"{'k': 'v'}"`); routing
    through `whatifd.serialization.canonical.canonical_json_bytes`
    produces stable JSON instead. None and empty values render as
    the empty string so downstream `Sensitive[str]` wrapping always
    succeeds with a real `str` value.

    Mirrors `whatifd_langfuse.source._stringify` exactly — both
    adapters route non-string values through the canonical encoder
    so any downstream rendering of `metadata` (which may include
    pre-stringified attribute values) sees byte-stable JSON, not
    repr output.
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    decoded: str = canonical_json_bytes(value).decode("ascii")
    return decoded


def _wrap_user_content_in_span(span: dict[str, object]) -> dict[str, object]:
    """Return a shallow copy of `span` with `input.value` and
    `output.value` wrapped as `Sensitive[str]`.

    Cardinal #5 boundary: any span attribute that may carry user
    content is wrapped at adapter ingress so the classifier callable
    (and any other downstream consumer of the span list) sees a
    `Sensitive[str]` rather than a raw user-content string. Other
    attributes pass through unchanged because they carry tooling
    state (model names, latencies, span kinds), not user content.

    Original spans are NOT mutated — the caller may reuse them.
    """
    if (
        _ATTR_INPUT not in span
        and _ATTR_OUTPUT not in span
        and "tool_call.function.arguments" not in span
    ):
        return span
    wrapped: dict[str, object] = dict(span)
    if _ATTR_INPUT not in span and "tool_call.function.arguments" in span:
        wrapped[CAPTURED_IO] = captured_io(span, "tool_call.function.arguments", _ATTR_OUTPUT)
    else:
        wrapped[CAPTURED_IO] = captured_io(span, _ATTR_INPUT, _ATTR_OUTPUT)
    wrapped.pop("tool_call.function.arguments", None)
    if _ATTR_INPUT in wrapped:
        wrapped[_ATTR_INPUT] = Sensitive(
            _stringify(wrapped[_ATTR_INPUT]),
            classification="user_content",
        )
    if _ATTR_OUTPUT in wrapped:
        wrapped[_ATTR_OUTPUT] = Sensitive(
            _stringify(wrapped[_ATTR_OUTPUT]),
            classification="user_content",
        )
    return wrapped


def _project_tool_span(span: dict[str, object]) -> ToolSpan:
    """Project a non-root OpenInference span into a typed `ToolSpan` (#108).

    Strip → WRAP. Where the prior v0.2 stopgap *dropped* `input.value` /
    `output.value` (because `RawTrace.tool_spans` was an untyped `dict` the
    graph walk couldn't distinguish wrapped-from-leaked), the typed
    `ToolSpan` carries them safely as `Sensitive[str]`. The report
    projection omits span content from the wire unless `forensic`, so the
    `Sensitive` content stays in-process for the runner/scorer.

    Content arrives pre-wrapped: `_wrap_user_content_in_span` (ingress) has
    already turned `input.value` / `output.value` into `Sensitive[str]`, so
    they pass straight through `ToolSpan`'s validator. Structural attributes
    go through `wrap_pii_attributes` so any registered-PII key is wrapped,
    satisfying `ToolSpan`'s attribute validator.

    ## Caller precondition (doctrine-review iter-1)

    The call site at `_project` uses `s is not root` (identity, not
    equality) to exclude the root span. Callers MUST pass the same span dict
    instance that was selected as `root` — defensively copying or remapping
    the `spans` list before iteration would break the identity match and
    silently include the root span in `tool_spans`. The current `_project`
    body satisfies this by iterating the same `spans` list it picked `root`
    from; any refactor that materializes a fresh copy in between must restore
    root-exclusion by a different mechanism (e.g., parent_id absence).
    """
    name = span.get(_ATTR_TOOL_NAME) or span.get(_ATTR_SPAN_KIND) or "tool"
    kind = span.get(_ATTR_SPAN_KIND) or "tool"
    # `attributes` is the structural span state minus the content slots
    # (which become the typed input/output). `wrap_pii_attributes` wraps any
    # registered-PII key so the ToolSpan attribute validator is satisfied.
    attributes = {
        k: v for k, v in span.items() if k not in (_ATTR_INPUT, _ATTR_OUTPUT, CAPTURED_IO)
    }
    # input/output are already Sensitive[str] (or None) from
    # _wrap_user_content_in_span. The span dict is `dict[str, object]`, so
    # narrow back to `Sensitive[str] | None` with an isinstance check rather
    # than leaking `object` into ToolSpan's typed field (no blind cast).
    raw_input = span.get(_ATTR_INPUT)
    raw_output = span.get(_ATTR_OUTPUT)
    if str(kind).lower() == "tool":
        arguments, result = read_captured_io(span)
        return recorded_tool_span(
            name=span.get(_ATTR_TOOL_NAME) or span.get("tool_call.function.name"),
            invocation_id=span.get("tool_call.id") or span.get("context.span_id"),
            arguments=arguments,
            result=result,
            result_is_json=span.get("output.mime_type") == "application/json",
            input_text=raw_input if isinstance(raw_input, Sensitive) else None,
            attributes=wrap_pii_attributes(attributes),
            kind=str(kind),
        )
    return ToolSpan(
        name=str(name),
        kind=str(kind),
        input=raw_input if isinstance(raw_input, Sensitive) else None,
        output=raw_output if isinstance(raw_output, Sensitive) else None,
        attributes=wrap_pii_attributes(attributes),
    )


def _validate_tree(spans: list[dict[str, object]], root: dict[str, object]) -> bool:
    if len(spans) == 1 and _ATTR_SPAN_ID not in root:
        return True  # A flat, standalone OpenInference record has no links to validate.
    parents: dict[str, str | None] = {}
    for span in spans:
        span_id = span.get(_ATTR_SPAN_ID)
        parent = span.get(_ATTR_PARENT_ID)
        if not isinstance(span_id, str) or not span_id or span_id in parents:
            return False
        if parent is not None and not isinstance(parent, str):
            return False
        parents[span_id] = parent or None
    root_id = root[_ATTR_SPAN_ID]
    assert isinstance(root_id, str)
    return spans_reach_root(parents, root_id)


@dataclass(frozen=True, slots=True)
class PhoenixTraceSource:
    """Phoenix / OpenInference `TraceSource` adapter.

    Construct with:

    - `spans_provider`: a zero-argument callable returning an iterable
      of span dicts. Each span dict is OpenInference-shaped — `context.trace_id`
      identifies the trace, `parent_id` builds the tree, and
      `input.value` / `output.value` carry user content. Callers wire
      this from their Phoenix client (`Client.spans.get_spans_dataframe`)
      or any OTLP collector emitting OpenInference attributes.
    - `cohort_classifier`: a callable mapping the span list of a single
      trace to a cohort name (`"failure"` / `"baseline"` for
      failure-rescue scope; `"baseline"` only for regression-check).
      Receives the full span list so classifiers can read non-root
      attributes (e.g., a tag set on a tool span).
    - `max_traces`: optional cap on the total iteration; matches the
      `LangfuseTraceSource.max_traces` behavior. None means unbounded.
    - `sdk_version`: optional override for the `arize-phoenix-client`
      version string. None = best-effort detection via
      `_resolve_sdk_version`.
    """

    spans_provider: Callable[[], Iterable[Mapping[str, object]]]
    cohort_classifier: Callable[[list[dict[str, object]]], str]
    max_traces: int | None = None
    sdk_version: str | None = None
    max_source_spans: int = DEFAULT_MAX_SPANS
    max_source_bytes: int = DEFAULT_MAX_SOURCE_BYTES

    def iter_traces(self) -> Iterator[RawTrace]:
        spans_by_trace: defaultdict[str, list[dict[str, object]]] = defaultdict(list)
        invalid: dict[str, TraceSkipReason] = {}
        budget = SpanBudget(self.max_source_spans, self.max_source_bytes)
        for record in self.spans_provider():
            budget.add(record)
            if not isinstance(record, Mapping):
                raise TraceSourceError(TraceSourceError.Reason.INVALID_RESPONSE)
            span, conflict = _normalize_span(record)
            trace_id = span.get(_ATTR_TRACE_ID)
            if not isinstance(trace_id, str) or not trace_id:
                raise TraceSourceError(TraceSourceError.Reason.INVALID_RESPONSE)
            if conflict:
                invalid.setdefault(trace_id, TraceSkipReason.SPAN_INVALID)
                spans_by_trace[trace_id].append(_unusable_span_classification_fields(span))
                continue
            try:
                wrapped = _wrap_user_content_in_span(span)
            except (TypeError, ValueError, RecursionError):
                invalid.setdefault(trace_id, TraceSkipReason.SPAN_CONTENT_INVALID)
                wrapped = _unusable_span_classification_fields(span)
            spans_by_trace[trace_id].append(wrapped)

        for emitted, trace_id in enumerate(tuple(spans_by_trace)):
            if self.max_traces is not None and emitted >= self.max_traces:
                return
            spans = spans_by_trace.pop(trace_id)
            yield self._project(trace_id, spans, skip_reason=invalid.get(trace_id))

    def adapter_metadata(self) -> AdapterMetadata:
        from whatifd_phoenix import __version__ as package_version

        return AdapterMetadata(
            adapter_id=ADAPTER_ID,
            package_version=package_version,
            sdk_version=self.sdk_version or _resolve_sdk_version(),
        )

    def cluster_key_support(self) -> ClusterKeySupport:
        return ClusterKeySupport(available_keys=("session_id",))

    def _skipped(
        self,
        trace_id: str,
        spans: list[dict[str, object]],
        reason: TraceSkipReason,
        root: dict[str, object] | None = None,
    ) -> RawTrace:
        session_id = root.get("session.id") if root else None
        if isinstance(session_id, Sensitive):
            session_id = session_id.unwrap(
                reason="adapter: retain session grouping for an unusable span"
            )
        return RawTrace(
            trace_id=trace_id,
            cohort=self.cohort_classifier(spans),
            user_message=Sensitive("", classification="user_content"),
            original_response=Sensitive("", classification="user_content"),
            skip_reason=reason,
            metadata={"tags": root["tags"]} if root and "tags" in root else {},
            cluster_key=session_id if isinstance(session_id, str) else None,
        )

    def _project(
        self,
        trace_id: str,
        spans: list[dict[str, object]],
        *,
        skip_reason: TraceSkipReason | None = None,
    ) -> RawTrace:
        roots = [span for span in spans if span.get(_ATTR_PARENT_ID) in (None, "")]
        if len(roots) != 1:
            reason = TraceSkipReason.ROOT_AMBIGUOUS if roots else TraceSkipReason.ROOT_MISSING
            return self._skipped(trace_id, spans, reason)
        [root] = roots
        if skip_reason is not None:
            return self._skipped(trace_id, spans, skip_reason, root)
        if not _validate_tree(spans, root):
            return self._skipped(trace_id, spans, TraceSkipReason.SPAN_TREE_INVALID, root)
        captured_input, captured_output = read_captured_io(root)
        if (
            captured_input is MISSING
            or captured_output is MISSING
            or captured_input in (None, "")
            or captured_output in (None, "")
        ):
            return self._skipped(trace_id, spans, TraceSkipReason.ROOT_CONTENT_MISSING, root)

        # `input.value` / `output.value` arrived pre-wrapped as
        # Sensitive[str] from `_wrap_user_content_in_span` (cardinal
        # #5 ingress boundary). Re-bind to the typed slots on
        # RawTrace; fall back to an empty Sensitive[""] if the root
        # span lacks them (downstream guards surface that as a
        # structured failure).
        wrapped_input = root.get(_ATTR_INPUT)
        wrapped_output = root.get(_ATTR_OUTPUT)
        user_message = (
            wrapped_input
            if isinstance(wrapped_input, Sensitive)
            else Sensitive(_stringify(wrapped_input), classification="user_content")
        )
        original_response = (
            wrapped_output
            if isinstance(wrapped_output, Sensitive)
            else Sensitive(_stringify(wrapped_output), classification="user_content")
        )
        # Project non-root spans into `RawTrace.tool_spans` so the
        # verdict report sees the trace's tool-call structure (which
        # tools fired, in what order, with what timing). Each entry
        # is content-stripped + PII-stripped per `_project_tool_span`
        # — issue #108 tracks the typed `ToolSpan` upgrade that will
        # surface content via Sensitive[T]; until then, stripping is
        # the structural fix that preserves cardinal #5. Identity
        # comparison (`s is not root`) is correct because `root` was
        # picked from `spans`; the same list object never has two
        # references to the same span dict.
        tool_spans = [
            _project_tool_span(s)
            for s in ordered_spans(
                [span for span in spans if span is not root],
                lambda span: datetime_order(span.get("start_time")),
                include=lambda span: str(span.get(_ATTR_SPAN_KIND) or "tool").lower() == "tool",
            )
        ]
        session_id = root.get("session.id")

        return RawTrace(
            trace_id=trace_id,
            cohort=self.cohort_classifier(spans),
            user_message=user_message,
            original_response=original_response,
            tool_spans=tool_spans,
            cluster_key=session_id if isinstance(session_id, str) else None,
            replay_context=structured_input(
                captured_input,
                encoded_json=root.get("input.mime_type") == "application/json",
            ),
            # Wrap PII-bearing OpenInference attributes at the
            # boundary (cardinal #5, issue #87). Phoenix span
            # attributes routinely surface `user.id` / `user.email` /
            # `session.id`; `wrap_pii_attributes` wraps registered
            # keys as `Sensitive[str]` and passes everything else
            # through unchanged.
            metadata=wrap_pii_attributes(
                {k: v for k, v in root.items() if k not in (_ATTR_INPUT, _ATTR_OUTPUT, CAPTURED_IO)}
            ),
        )


def _resolve_sdk_version() -> str | None:
    """Identify the optional Phoenix SDK distribution without importing it."""
    try:
        return version("arize-phoenix-client")
    except PackageNotFoundError:
        return None
