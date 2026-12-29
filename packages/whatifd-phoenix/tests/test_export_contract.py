"""Synthetic Phoenix SDK export fixtures, with no external service traffic."""

from __future__ import annotations

import httpx
import pytest
from whatifd.adapters.protocols import RawTrace, TraceSkipReason
from whatifd.types.sensitive import Sensitive

from whatifd_phoenix import PhoenixTraceSource

_FRAME_ROOT = {
    "context.trace_id": "trace-fixture",
    "context.span_id": "root-fixture",
    "span_kind": "AGENT",
    "attributes.input.value": '{"messages":["question"]}',
    "attributes.input.mime_type": "application/json",
    "attributes.output.value": "answer",
    "attributes.session.id": "fixture-session",
}
_FRAME_TOOL = {
    "context.trace_id": "trace-fixture",
    "context.span_id": "tool-fixture",
    "span_kind": "TOOL",
    "parent_id": "root-fixture",
    "attributes.tool.name": "lookup",
    "attributes.tool_call.function.arguments": '{"id":7}',
    "attributes.output.value": '["recorded"]',
    "attributes.output.mime_type": "application/json",
    "attributes.tag.failed": True,
}


def _nested(row: dict[str, object]) -> dict[str, object]:
    attributes = {key[11:]: value for key, value in row.items() if key.startswith("attributes.")}
    return {
        "name": "fixture span",
        "context": {"trace_id": row["context.trace_id"], "span_id": row["context.span_id"]},
        "span_kind": row["span_kind"],
        "start_time": "2026-12-18T12:00:00Z",
        "end_time": "2026-12-18T12:00:01Z",
        "status_code": "OK",
        "parent_id": row.get("parent_id"),
        "attributes": attributes,
    }


def _check_trace(trace: RawTrace) -> None:
    assert trace.skip_reason is None
    assert trace.trace_id == "trace-fixture"
    assert trace.metadata["context.span_id"] == "root-fixture"
    assert trace.cohort == "failure"
    assert trace.cluster_key == "fixture-session"
    assert isinstance(trace.metadata["session.id"], Sensitive)
    assert trace.user_message.unwrap(reason="test exported input") == '{"messages":["question"]}'
    assert trace.original_response.unwrap(reason="test exported output") == "answer"
    assert trace.replay_context is not None
    assert '"messages"' in trace.replay_context.unwrap(reason="test structured export")
    [tool] = trace.tool_spans
    assert tool.tool_call_id == "tool-fixture"
    assert tool.attributes["parent_id"] == "root-fixture"
    assert tool.args == {"id": 7}
    assert tool.output_format == "json"
    assert (
        tool.output is not None
        and tool.output.unwrap(reason="test exported tool output") == '["recorded"]'
    )
    for fields in (trace.metadata, tool.attributes):
        assert all(".value" not in key and "function.arguments" not in key for key in fields)


def _classify(spans: list[dict[str, object]]) -> str:
    return "failure" if any(span.get("attributes.tag.failed") for span in spans) else "baseline"


@pytest.mark.parametrize("nested", [False, True])
def test_export_preserves_wrapped_io_and_span_links(nested: bool) -> None:
    records = [_FRAME_TOOL, {**_FRAME_ROOT, "parent_id": float("nan")}]
    if nested:
        records = [_nested(_FRAME_TOOL), _nested(_FRAME_ROOT)]
    source = PhoenixTraceSource(spans_provider=lambda: records, cohort_classifier=_classify)
    [trace] = list(source.iter_traces())
    _check_trace(trace)


@pytest.mark.parametrize(
    ("rows", "reason"),
    [
        ([_FRAME_TOOL], TraceSkipReason.ROOT_MISSING),
        ([_FRAME_ROOT, {**_FRAME_TOOL, "parent_id": None}], TraceSkipReason.ROOT_AMBIGUOUS),
        (
            [_FRAME_ROOT, {**_FRAME_TOOL, "parent_id": "orphan-parent"}],
            TraceSkipReason.SPAN_TREE_INVALID,
        ),
        (
            [_FRAME_ROOT, {**_FRAME_TOOL, "parent_id": "tool-fixture"}],
            TraceSkipReason.SPAN_TREE_INVALID,
        ),
        ([_FRAME_ROOT, _FRAME_TOOL, _FRAME_TOOL], TraceSkipReason.SPAN_TREE_INVALID),
        (
            [{**_FRAME_ROOT, "attributes.output.value": float("nan")}],
            TraceSkipReason.ROOT_CONTENT_MISSING,
        ),
        ([{**_FRAME_ROOT, "attributes.input.value": None}], TraceSkipReason.ROOT_CONTENT_MISSING),
        ([{**_FRAME_ROOT, "output.value": "conflicting alias"}], TraceSkipReason.SPAN_INVALID),
    ],
)
def test_malformed_export_leaves_an_explicit_unusable_trace(rows, reason) -> None:
    source = PhoenixTraceSource(spans_provider=lambda: rows, cohort_classifier=_classify)
    [trace] = list(source.iter_traces())
    assert trace.skip_reason == reason
    assert trace.user_message.unwrap(reason="test malformed export") == ""
    assert trace.tool_spans == []


def test_unencodable_span_content_has_a_distinct_failure_and_keeps_cohort() -> None:
    broken_tool = {
        **_FRAME_TOOL,
        "attributes.output.value": object(),
        "attributes.fixture_payload": "PRIVATE_WRONG_SHAPE_PAYLOAD",
    }

    def classify(spans: list[dict[str, object]]) -> str:
        [tool] = [span for span in spans if span.get("context.span_id") == "tool-fixture"]
        assert set(tool) == {
            "context.trace_id",
            "context.span_id",
            "parent_id",
            "openinference.span.kind",
            "attributes.tag.failed",
        }
        return _classify(spans)

    source = PhoenixTraceSource(
        spans_provider=lambda: [_FRAME_ROOT, broken_tool], cohort_classifier=classify
    )
    [trace] = list(source.iter_traces())
    assert trace.skip_reason == TraceSkipReason.SPAN_CONTENT_INVALID
    assert trace.cohort == "failure"
    assert trace.cluster_key == "fixture-session"
    assert trace.tool_spans == []


def test_unencodable_root_preserves_grouping_without_exposing_session_to_classifier() -> None:
    def classify(spans: list[dict[str, object]]) -> str:
        [root] = spans
        assert isinstance(root["session.id"], Sensitive)
        assert "input.value" not in root
        assert "attributes.fixture_payload" not in root
        return "baseline"

    broken = {**_FRAME_ROOT, "attributes.output.value": object(), "attributes.fixture_payload": "x"}
    source = PhoenixTraceSource(spans_provider=lambda: [broken], cohort_classifier=classify)
    [trace] = list(source.iter_traces())
    assert trace.skip_reason == TraceSkipReason.SPAN_CONTENT_INVALID
    assert trace.cluster_key == "fixture-session"


def test_phoenix_client_default_dataframe_export() -> None:
    phoenix = pytest.importorskip("phoenix.client")
    pd = pytest.importorskip("pandas")
    # Phoenix's multipart table response encodes column names with a leading
    # prefix. The SDK removes it and keeps context.span_id as the index.
    frame = pd.DataFrame([_FRAME_TOOL, _FRAME_ROOT]).set_index("context.span_id")
    encoded = (
        frame.add_prefix("column_").rename_axis("index_context.span_id").to_json(orient="table")
    )

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/v1/spans"
        return httpx.Response(
            200,
            headers={"Content-Type": "multipart/mixed; boundary=phoenix-fixture"},
            text=f"--phoenix-fixture\r\nContent-Type: application/json\r\n\r\n{encoded}\r\n--phoenix-fixture--\r\n",
        )

    with httpx.Client(
        base_url="https://phoenix.invalid", transport=httpx.MockTransport(handle)
    ) as transport:
        client = phoenix.Client(base_url="https://phoenix.invalid", http_client=transport)

        def provider():
            spans = client.spans.get_spans_dataframe(project_identifier="fixture")
            assert spans.index.name == "context.span_id"
            return spans.reset_index().to_dict(orient="records")

        source = PhoenixTraceSource(spans_provider=provider, cohort_classifier=_classify)
        [trace] = list(source.iter_traces())
    _check_trace(trace)


@pytest.mark.parametrize("reason", ["SPAN_LIMIT", "PAYLOAD_LIMIT"])
def test_export_aborts_before_projection_on_resource_limit(reason: str) -> None:
    from whatifd.adapters.protocols import TraceSourceError

    requested = []

    def records():
        for row in (_FRAME_ROOT, _FRAME_TOOL, _FRAME_ROOT):
            requested.append(row)
            yield row

    source = PhoenixTraceSource(
        spans_provider=records,
        cohort_classifier=lambda _: pytest.fail("classified an incomplete snapshot"),
        max_source_spans=1 if reason == "SPAN_LIMIT" else 50,
        max_source_bytes=64 if reason == "PAYLOAD_LIMIT" else 4096,
    )
    with pytest.raises(TraceSourceError) as error:
        next(source.iter_traces())
    assert error.value.reason.name == reason
    assert len(requested) == (2 if reason == "SPAN_LIMIT" else 1)


@pytest.mark.parametrize(
    "value, expected", [(True, True), (" TRUE ", True), (False, False), ("false", False)]
)
def test_failure_flag_aliases_agree_before_comparing_values(value, expected):
    row = {**_nested(_FRAME_ROOT), "tag.failed": expected, "attributes.tag.failed": value}
    row["attributes"]["tag.failed"] = value

    def classify(spans):
        [root] = spans
        assert root["attributes.tag.failed"] is root["tag.failed"] is expected
        return _classify(spans)

    [trace] = PhoenixTraceSource(lambda: [row], classify).iter_traces()
    assert trace.skip_reason is None
    assert trace.cohort == ("failure" if expected else "baseline")


@pytest.mark.parametrize("value", [None, float("nan")])
def test_failure_flag_dataframe_placeholders_are_absent(value):
    row = {**_FRAME_ROOT, "attributes.tag.failed": value}
    [trace] = PhoenixTraceSource(lambda: [row], _classify).iter_traces()
    assert trace.cohort == "baseline"
    assert "attributes.tag.failed" not in trace.metadata


@pytest.mark.parametrize(
    "other",
    [
        {"tag.failed": False},
        {"attributes.tag.failed": "false"},
        {"tag.failed": "unknown"},
        {"attributes.tag.failed": 1},
    ],
)
def test_failure_flag_conflict_cannot_be_filtered_out(other):
    from whatifd.adapters.protocols import TraceSourceError

    row = _nested(_FRAME_TOOL)
    row.update(other)
    source = PhoenixTraceSource(lambda: [row, _FRAME_ROOT], _classify)
    with pytest.raises(TraceSourceError) as error:
        next(source.iter_traces())
    assert error.value.reason == TraceSourceError.Reason.PHOENIX_FAILURE_FLAG


def test_unusable_span_keeps_normalized_failure_flag():
    row = {**_FRAME_ROOT, "attributes.tag.failed": "true", "attributes.output.value": object()}
    [trace] = PhoenixTraceSource(lambda: [row], _classify).iter_traces()
    assert trace.cohort == "failure"
    assert trace.skip_reason == TraceSkipReason.SPAN_CONTENT_INVALID


@pytest.mark.parametrize(
    "attributes",
    [
        {"tags": ["retail"]},
        {"attributes.tags": ("retail",)},
        {"attributes": {"tags": ["retail"]}},
        {"tags": ["retail"], "attributes.tags": ["retail", "retail"]},
    ],
)
def test_root_tag_aliases_reach_selection_metadata(attributes):
    root = {**_FRAME_ROOT, **attributes}
    child = {**_FRAME_TOOL, "attributes.tags": ["child-only"]}
    [trace] = PhoenixTraceSource(lambda: [child, root], _classify).iter_traces()
    assert trace.metadata["tags"] == ["retail"]
    assert trace.skip_reason is None


@pytest.mark.parametrize("placeholder", [float("nan"), None])
def test_placeholder_tags_are_absent(placeholder):
    root = {**_FRAME_ROOT, "attributes.tags": placeholder}
    [trace] = PhoenixTraceSource(lambda: [root], _classify).iter_traces()
    assert "tags" not in trace.metadata


@pytest.mark.parametrize("value", [object(), None])
def test_unusable_root_retains_tags(value):
    root = {**_FRAME_ROOT, "attributes.tags": ["retail"], "attributes.output.value": value}
    [trace] = PhoenixTraceSource(lambda: [root], _classify).iter_traces()
    assert trace.skip_reason is not None
    assert trace.metadata == {"tags": ["retail"]}


@pytest.mark.parametrize("tags", ["retail", ["retail", 7], ["  "], {"retail": True}])
def test_malformed_tags_cannot_match_or_silently_exclude_rows(tags):
    from whatifd.adapters.protocols import TraceSourceError

    root = _nested({**_FRAME_ROOT, "attributes.tags": tags})
    with pytest.raises(TraceSourceError) as error:
        next(PhoenixTraceSource(lambda: [root], _classify).iter_traces())
    assert error.value.reason == TraceSourceError.Reason.PHOENIX_TAGS
