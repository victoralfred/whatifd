"""`LangfuseTraceSource` — implementation of `whatifd.adapters.TraceSource`.

Read a bounded Langfuse Observations v2 snapshot and assemble trace trees
before projecting `RawTrace` records. Explicit legacy clients remain
available for self-hosted servers with the v1 trace endpoints.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from json import JSONDecodeError
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from httpx import HTTPError, HTTPStatusError
from pydantic import ValidationError
from whatifd.adapters.pii import wrap_pii_attributes
from whatifd.adapters.protocols import (
    AdapterMetadata,
    RawTrace,
    ToolRecordingFailure,
    TraceSkipReason,
    TraceSourceError,
)
from whatifd.adapters.span_tree import spans_reach_root
from whatifd.adapters.tool_recording import (
    MISSING,
    datetime_order,
    decode_recorded_json,
    ordered_spans,
    recorded_tool_span,
    structured_input,
)
from whatifd.contract import ToolSpan
from whatifd.deadlines import remaining_seconds
from whatifd.resources import DEFAULT_MAX_SOURCE_BYTES, SpanBudget
from whatifd.serialization.canonical import canonical_json_bytes
from whatifd.types.sensitive import Sensitive
from whatifd.types.statistical import ClusterKeySupport

if TYPE_CHECKING:
    from langfuse.api import ObservationsV2Response, ObservationV2

_log = logging.getLogger(__name__)

ADAPTER_ID = "langfuse"
_OBSERVATION_FIELDS = "core,basic,io,metadata,trace_context"
_TRACE_FILTERS = frozenset({"trace_id", "user_id", "session_id", "environment", "expand_metadata"})


@runtime_checkable
class _TraceLike(Protocol):
    """Structural shape this adapter needs from a Langfuse `Trace`.

    Defined as a Protocol so tests can hand a mock object without
    importing langfuse, AND so any future Langfuse SDK that renames
    or restructures fields can be adapted with a small wrapper
    rather than a rewrite. Mirrors the field set the Langfuse v4
    `Trace` model exposes (`langfuse.api.commons.types.trace.Trace`).
    """

    @property
    def id(self) -> str: ...
    @property
    def input(self) -> Any: ...
    @property
    def output(self) -> Any: ...
    @property
    def metadata(self) -> Any: ...
    @property
    def tags(self) -> Any: ...
    @property
    def user_id(self) -> Any: ...
    @property
    def session_id(self) -> Any: ...


@runtime_checkable
class _TracesResponseLike(Protocol):
    data: list[Any]


@runtime_checkable
class _TraceClientLike(Protocol):
    def list(
        self,
        *,
        page: int | None = None,
        limit: int | None = None,
        **kwargs: Any,
    ) -> _TracesResponseLike: ...


@runtime_checkable
class _LegacyAPI(Protocol):
    trace: _TraceClientLike


class _ObservationsClient(Protocol):
    def get_many(self, **kwargs: Any) -> ObservationsV2Response: ...


@runtime_checkable
class _ObservationsAPI(Protocol):
    observations: _ObservationsClient


@dataclass(frozen=True, slots=True)
class _ObservationTrace:
    id: str
    input: Sensitive[str]
    output: Sensitive[str]
    metadata: Mapping[str, Any]
    tags: tuple[str, ...]
    user_id: Sensitive[str] | None
    session_id: Sensitive[str] | None
    name: str | None


def _decode_io(value: object) -> object:
    if isinstance(value, str):
        try:
            return decode_recorded_json(value)
        except (ValueError, RecursionError):
            return value  # The v2 API also returns plain text.
    return value


def _stringify(value: object) -> str:
    """Project a Langfuse `input` / `output` field (typed Any —
    str | dict | list | None per the SDK) into a canonical string.

    `None` and empty values render as the empty string so downstream
    `Sensitive[str]` wrapping always succeeds with a real `str`
    value. Dicts/lists round-trip through `canonical_json_bytes` so
    the same trace always projects to the same string (cardinal #4
    determinism for the projection step; determinism beyond that is
    the report layer's responsibility).

    Routes through `whatifd.serialization.canonical.canonical_json_bytes`
    rather than calling `json.dumps` directly. The project's banned-
    import discipline keeps `json.dumps` inside `whatifd/serialization/`
    so all canonical encoding goes through a single review surface
    (one layer of cardinal #5's three-layer defense — the encoder
    rejects unwrapped `Sensitive[T]` values).
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    # `canonical_json_bytes` returns ASCII bytes; decode to str for
    # the `Sensitive[str]` wrap downstream. The encoding is stable
    # across platforms (sort_keys=True + ensure_ascii=True per the
    # canonical helper). Explicit `str(...)` so mypy knows the
    # decoded value matches the declared return type without
    # leaking `Any` from the canonical helper's signature.
    decoded: str = canonical_json_bytes(value).decode("ascii")
    return decoded


@dataclass(frozen=True, slots=True)
class LangfuseTraceSource:
    """Langfuse `TraceSource` adapter.

    `max_observations` bounds the complete v2 snapshot. `max_traces`
    caps emitted traces only after all pages have been assembled.
    """

    api: _ObservationsAPI | _LegacyAPI | Callable[[], _ObservationsAPI]
    cohort_classifier: Callable[[_TraceLike], str]
    page_limit: int = 50
    max_traces: int | None = None
    # `Mapping[str, Any]` (not `dict[str, Any]`) signals read-only
    # intent at the constructor boundary — the adapter never mutates
    # what the caller passed in. Default is a frozen empty mapping
    # via `MappingProxyType`; constructed-with-dict callers stay
    # compatible because `dict` IS a `Mapping`. Cardinal #6 spirit:
    # `dict[str, Any]` crossing a public constructor reads as a
    # write surface, which this isn't.
    list_kwargs: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    sdk_version: str | None = None
    from_start_time: datetime | None = None
    to_start_time: datetime | None = None
    max_observations: int = 50_000
    legacy: bool = False
    max_observation_bytes: int = DEFAULT_MAX_SOURCE_BYTES

    def iter_traces(self) -> Iterator[RawTrace]:
        api = self.api
        if not isinstance(api, (_ObservationsAPI, _LegacyAPI)) and callable(api):
            api = api()
        if not self.legacy and isinstance(api, _ObservationsAPI):
            yield from self._iter_observations(api.observations)
        elif isinstance(api, _LegacyAPI) and isinstance(api.trace, _TraceClientLike):
            yield from self._iter_legacy(api.trace)
        elif self.legacy:
            raise TraceSourceError(TraceSourceError.Reason.LEGACY_UNAVAILABLE)
        else:
            raise TraceSourceError(TraceSourceError.Reason.INVALID_RESPONSE)

    def _iter_legacy(self, client: _TraceClientLike) -> Iterator[RawTrace]:
        emitted = 0
        page = 1
        budget = SpanBudget(self.max_observations, self.max_observation_bytes)
        while True:
            remaining_seconds()
            response = client.list(
                page=page,
                limit=self.page_limit,
                **self.list_kwargs,
            )
            page_data = list(response.data)
            for trace in page_data:
                if self.max_traces is not None and emitted >= self.max_traces:
                    return
                budget.add(trace)
                yield self._project(trace)
                emitted += 1
            if len(page_data) < self.page_limit:
                return
            page += 1

    def _iter_observations(self, client: _ObservationsClient) -> Iterator[RawTrace]:
        from langfuse.api.core.api_error import ApiError

        if not 1 <= self.page_limit <= 1_000 or self.max_observations < 1:
            raise ValueError("Set page_limit between 1 and 1,000 and max_observations above zero.")
        if self.max_traces is not None and self.max_traces <= 0:
            return
        params = dict(self.list_kwargs)
        old_start = params.pop("from_timestamp", None)
        old_end = params.pop("to_timestamp", None)
        if params.keys() - _TRACE_FILTERS:
            raise ValueError("Use trace-wide Langfuse filters to preserve child observations.")
        end = self.to_start_time or old_end or datetime.now(UTC)
        if not isinstance(end, datetime) or end.utcoffset() is None:
            raise TraceSourceError(TraceSourceError.Reason.INVALID_WINDOW)
        start = self.from_start_time or old_start or end - timedelta(days=1)
        if not isinstance(start, datetime) or start.utcoffset() is None or start >= end:
            raise TraceSourceError(TraceSourceError.Reason.INVALID_WINDOW)

        by_trace: defaultdict[str, list[ObservationV2]] = defaultdict(list)
        cursor = None
        seen_cursors: set[str] = set()
        remaining = self.max_observations
        budget = SpanBudget(self.max_observations, self.max_observation_bytes)
        while True:
            remaining_seconds()
            limit = min(remaining, self.page_limit)
            try:
                response = client.get_many(
                    from_start_time=start,
                    to_start_time=end,
                    fields=_OBSERVATION_FIELDS,
                    limit=limit,
                    cursor=cursor,
                    request_options={"max_retries": 0},
                    **params,
                )
            except (ApiError, HTTPError, TimeoutError, JSONDecodeError, ValidationError) as exc:
                raise _observation_request_error(exc) from None
            if len(response.data) > limit:
                raise TraceSourceError(TraceSourceError.Reason.PAGINATION)
            for observation in response.data:
                budget.add(observation)
                if not observation.trace_id:
                    raise TraceSourceError(TraceSourceError.Reason.INVALID_RESPONSE)
                by_trace[observation.trace_id].append(observation)
            remaining -= len(response.data)
            cursor = response.meta.cursor
            if cursor is None:
                break
            if not cursor or cursor in seen_cursors or not response.data:
                raise TraceSourceError(TraceSourceError.Reason.PAGINATION)
            if remaining == 0:
                raise TraceSourceError(TraceSourceError.Reason.OBSERVATION_LIMIT)
            seen_cursors.add(cursor)

        for index, trace_id in enumerate(tuple(by_trace)):
            if self.max_traces is not None and index >= self.max_traces:
                break
            observations = by_trace.pop(trace_id)
            yield self._project_observations(trace_id, observations, end.timestamp())

    def _project_observations(
        self, trace_id: str, spans: list[ObservationV2], window_end: float
    ) -> RawTrace:
        roots = [
            span
            for span in spans
            if span.is_root_observation is True
            or (span.is_root_observation is None and not span.parent_observation_id)
        ]
        root = roots[0] if len(roots) == 1 else None
        context = root or spans[0]
        parents = {span.id: span.parent_observation_id for span in spans}
        reason = None
        if root is None:
            reason = TraceSkipReason.ROOT_AMBIGUOUS if roots else TraceSkipReason.ROOT_MISSING
        elif "" in parents or len(parents) != len(spans) or not spans_reach_root(parents, root.id):
            reason = TraceSkipReason.SPAN_TREE_INVALID
        elif any(
            (ended := datetime_order(span.end_time)) is not None and ended > window_end
            for span in spans
        ):
            reason = TraceSkipReason.WINDOW_INCOMPLETE

        user_message = Sensitive("", "user_content")
        original_response = Sensitive("", "user_content")
        replay_context = None
        tool_spans: list[ToolSpan] = []
        recording_error = None
        metadata: dict[str, Any] = {}
        if root is not None and reason is None:
            raw_input, raw_output = _decode_io(root.input), _decode_io(root.output)
            if raw_input in (None, "") or raw_output in (None, ""):
                reason = TraceSkipReason.ROOT_CONTENT_MISSING
            else:
                try:
                    root_metadata = wrap_pii_attributes(root.metadata or {})
                    input_text, output_text = _stringify(raw_input), _stringify(raw_output)
                except (TypeError, ValueError, RecursionError):
                    reason = TraceSkipReason.SPAN_CONTENT_INVALID
                else:
                    metadata = root_metadata
                    user_message = Sensitive(input_text, "user_content")
                    original_response = Sensitive(output_text, "user_content")
                    replay_context = structured_input(raw_input)
                    tool_spans, recording_error = self._project_tools(
                        [span for span in spans if span is not root], from_observations=True
                    )

        tags = tuple(context.tags or ())
        metadata["tags"] = list(tags)
        source = _ObservationTrace(
            id=trace_id,
            input=user_message,
            output=original_response,
            metadata=MappingProxyType(metadata),
            tags=tags,
            user_id=Sensitive(context.user_id, "user_content") if context.user_id else None,
            session_id=Sensitive(context.session_id, "user_content")
            if context.session_id
            else None,
            name=context.trace_name,
        )
        return RawTrace(
            trace_id=trace_id,
            cohort=self.cohort_classifier(source),
            user_message=user_message,
            original_response=original_response,
            cluster_key=context.session_id,
            tool_spans=tool_spans,
            tool_recording_error=recording_error,
            skip_reason=reason,
            replay_context=replay_context,
            metadata=metadata,
        )

    def adapter_metadata(self) -> AdapterMetadata:
        from whatifd_langfuse import __version__ as package_version

        return AdapterMetadata(
            adapter_id=ADAPTER_ID,
            package_version=package_version,
            sdk_version=self.sdk_version or _resolve_sdk_version(),
        )

    def cluster_key_support(self) -> ClusterKeySupport:
        return ClusterKeySupport(available_keys=("session_id",))

    def _tool_spans(self, trace: _TraceLike) -> tuple[list[ToolSpan], ToolRecordingFailure | None]:
        observations = getattr(trace, "observations", None)
        if observations is None or observations == []:
            return [], None
        if not isinstance(observations, list):
            return [], ToolRecordingFailure("invalid_observation_list")
        references = {item for item in observations if isinstance(item, str)}
        if references:
            fetch = getattr(getattr(self.api, "trace", None), "get", None)
            if not callable(fetch):
                return [], ToolRecordingFailure("observation_detail_unavailable")
            from langfuse.api.core.api_error import ApiError

            try:
                details = fetch(trace_id=trace.id)
            except (ApiError, HTTPError, TimeoutError, JSONDecodeError, ValidationError) as exc:
                status = None
                if isinstance(exc, ApiError):
                    status = exc.status_code
                elif isinstance(exc, HTTPStatusError):
                    status = exc.response.status_code
                return [], ToolRecordingFailure(
                    "observation_fetch_failed", type(exc).__name__, status
                )
            observations = getattr(details, "observations", None)
            if not isinstance(observations, list) or not references.issubset(
                item_id
                for item in observations
                if isinstance(item_id := getattr(item, "id", None), str)
            ):
                return [], ToolRecordingFailure("observations_incomplete")
        return self._project_tools(observations)

    @staticmethod
    def _project_tools(
        observations: list[Any], *, from_observations: bool = False
    ) -> tuple[list[ToolSpan], ToolRecordingFailure | None]:
        tools = [item for item in observations if str(getattr(item, "type", "")).upper() == "TOOL"]
        if len(tools) > 1:
            times = [datetime_order(getattr(item, "start_time", None)) for item in tools]
            if None in times or len(set(times)) != len(times):
                return [], ToolRecordingFailure("observation_order_unavailable")
        tool_spans = []
        for item in ordered_spans(
            tools, lambda item: datetime_order(getattr(item, "start_time", None))
        ):
            arguments = getattr(item, "input", MISSING)
            result = getattr(item, "output", MISSING)
            if from_observations:
                # v2 omits or nulls uncaptured I/O. A recorded JSON null is the string "null".
                arguments = MISSING if arguments is None else _decode_io(arguments)
                result = MISSING if result is None else _decode_io(result)
            tool_spans.append(
                recorded_tool_span(
                    name=getattr(item, "name", None),
                    invocation_id=getattr(item, "id", None),
                    arguments=arguments,
                    result=result,
                )
            )
        return tool_spans, None

    def _project(self, trace: _TraceLike) -> RawTrace:
        # Sensitive-wrap boundary (cardinal #5): `input` and `output`
        # ARE user content and get wrapped. `metadata` is NOT
        # wrapped because Langfuse's `metadata` field carries
        # tooling state (path, latency_ms, status_code, sdk version,
        # resource attributes) — not user content. The `RawTrace`
        # protocol matches this contract: `user_message` and
        # `original_response` are typed `Sensitive[str]`; `metadata`
        # is `Mapping[str, Any]` precisely because it's tooling
        # state, not Sensitive payload.
        #
        # **If your Langfuse setup puts user content in metadata**
        # (e.g., embedding `user_id` or partial transcripts there),
        # subclass `LangfuseTraceSource` and override `_project` to
        # filter or wrap the relevant keys. Surfacing user content
        # through unwrapped metadata is a deployment misconfiguration
        # this adapter does not catch — it follows the documented
        # Langfuse semantics.
        metadata = dict(trace.metadata or {})
        tags = getattr(trace, "tags", None)
        if isinstance(tags, (list, tuple)):
            metadata["tags"] = [tag for tag in tags if isinstance(tag, str)]
        tool_spans, recording_error = self._tool_spans(trace)
        session_id = getattr(trace, "session_id", None)
        return RawTrace(
            trace_id=trace.id,
            cohort=self.cohort_classifier(trace),
            user_message=Sensitive(_stringify(trace.input), classification="user_content"),
            original_response=Sensitive(_stringify(trace.output), classification="user_content"),
            cluster_key=session_id if isinstance(session_id, str) else None,
            tool_spans=tool_spans,
            tool_recording_error=recording_error,
            replay_context=structured_input(trace.input),
            # Wrap PII-bearing attributes at the boundary (cardinal #5,
            # issue #87). Langfuse trace.metadata routinely surfaces
            # `user_id` / `userId` / `session_id` / `sessionId`;
            # `wrap_pii_attributes` walks the dict, wraps registered
            # keys as `Sensitive[str]`, and passes everything else
            # through. The model_validator on `RawTrace.metadata`
            # would surface the same violation, but doing the wrap
            # here produces the right shape directly.
            metadata=wrap_pii_attributes(metadata),
        )


def _observation_request_error(exc: Exception) -> TraceSourceError:
    from langfuse.api.core.api_error import ApiError

    status = None
    if isinstance(exc, ApiError):
        status = exc.status_code
    elif isinstance(exc, HTTPStatusError):
        status = exc.response.status_code
    if status in (401, 403):
        reason = TraceSourceError.Reason.AUTHENTICATION
    elif status == 429:
        reason = TraceSourceError.Reason.RATE_LIMITED
    elif isinstance(exc, (JSONDecodeError, ValidationError)):
        reason = TraceSourceError.Reason.INVALID_RESPONSE
    else:
        reason = TraceSourceError.Reason.REQUEST_FAILED
    return TraceSourceError(reason, http_status=status)


def _resolve_sdk_version() -> str | None:
    """Read `langfuse.__version__` lazily so importing this module
    doesn't drag the Langfuse SDK in until it's actually needed
    (e.g., a test that constructs `LangfuseTraceSource` with a
    mock client never imports langfuse). Returns None if the SDK
    isn't installed — the resulting `AdapterMetadata.sdk_version`
    is None, which the manifest accepts."""
    try:
        import langfuse

        version = getattr(langfuse, "__version__", None)
        if version is None:
            _log.debug(
                "langfuse SDK imported but exposes no __version__ attribute; "
                "AdapterMetadata.sdk_version will be None"
            )
        return version
    except ImportError:
        _log.debug(
            "langfuse SDK not installed; AdapterMetadata.sdk_version "
            "will be None. Install via `pip install whatifd-langfuse` "
            "(which pulls langfuse as a hard dep) or directly with "
            "`pip install langfuse`."
        )
        return None
