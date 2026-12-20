"""Offline wire contract for the installed Langfuse SDK's Observations v2 client."""

from __future__ import annotations

import base64
import os
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
from langfuse.api import LangfuseAPI
from whatifd.adapters.protocols import TraceSkipReason, TraceSourceError
from whatifd.config import SourceConfig
from whatifd.types.sensitive import Sensitive

from whatifd_langfuse import LangfuseTraceSource

_START = datetime.fromisoformat("2026-12-18T00:00:00+00:00")
_END = datetime.fromisoformat("2026-12-19T00:00:00+00:00")
_OBSERVATIONS = "/api/public/v2/observations"


def _span(span_id: str, **fields: object) -> dict[str, object]:
    return {
        "id": span_id,
        "traceId": "trace-fixture",
        "projectId": "project-fixture",
        "startTime": "2026-12-18T12:00:00Z",
        "type": "CHAIN",
        "input": '{"messages":["question"]}',
        "output": '"answer"',
        "tags": ["failure", "fixture"],
        "sessionId": "fixture-session",
        **fields,
    }


def _page(*spans: dict[str, object], cursor: str | None = None) -> httpx.Response:
    return httpx.Response(200, json={"data": list(spans), "meta": {"cursor": cursor}})


@pytest.fixture
def connection() -> Iterator[tuple[httpx.Client, list[httpx.Response], list[httpx.Request]]]:
    responses: list[httpx.Response] = []
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.method == "GET"
        assert request.url.path == _OBSERVATIONS
        expected = base64.b64encode(b"pk-fixture:sk-fixture").decode("ascii")
        assert request.headers["Authorization"] == f"Basic {expected}"
        return responses.pop(0)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        yield client, responses, requests


@pytest.fixture
def wire(connection) -> tuple[LangfuseAPI, list[httpx.Response], list[httpx.Request]]:
    client, responses, requests = connection
    api = LangfuseAPI(
        base_url="https://langfuse.invalid",
        username="pk-fixture",
        password="sk-fixture",
        httpx_client=client,
    )
    return api, responses, requests


@pytest.fixture
def source(
    wire: tuple[LangfuseAPI, list[httpx.Response], list[httpx.Request]],
) -> LangfuseTraceSource:
    api, _, _ = wire
    return LangfuseTraceSource(
        api=api,
        cohort_classifier=lambda trace: (
            "failure" if "failure" in (trace.tags or []) else "baseline"
        ),
        page_limit=3,
        from_start_time=_START,
        to_start_time=_END,
    )


def test_cursor_assembles_interleaved_trace_and_tool_rows(wire, source) -> None:
    _, responses, requests = wire
    responses.extend(
        [
            _page(
                _span(
                    "tool-2",
                    type="TOOL",
                    name="search",
                    parentObservationId="nested",
                    startTime="2026-12-18T12:02:00Z",
                    input='{"query":"test"}',
                    output='{"count":2}',
                ),
                cursor="first-cursor",
            ),
            _page(
                _span("other", traceId="other-trace"),
                _span("nested", type="AGENT", parentObservationId="root"),
                cursor="second-cursor",
            ),
            _page(
                _span("root", isRootObservation=True, parentObservationId="external"),
                _span(
                    "tool-1",
                    type="TOOL",
                    name="search",
                    parentObservationId="root",
                    startTime="2026-12-18T12:01:00Z",
                    input='{"query":"test"}',
                    output="null",
                ),
            ),
        ]
    )

    first, second = list(source.iter_traces())
    assert first.trace_id == "trace-fixture"
    assert second.trace_id == "other-trace"
    assert first.skip_reason is None
    assert first.cohort == "failure"
    assert first.cluster_key == "fixture-session"
    assert first.metadata["tags"] == ["failure", "fixture"]
    assert first.user_message.unwrap(reason="test root input") == '{"messages":["question"]}'
    assert first.original_response.unwrap(reason="test root output") == "answer"
    assert first.replay_context is not None
    assert [span.tool_call_id for span in first.tool_spans] == ["tool-1", "tool-2"]
    assert all(span.recording_error is None for span in first.tool_spans)
    assert all(span.output_format == "json" for span in first.tool_spans)
    tool = first.tool_spans[1]
    assert tool.args == {"query": "test"}
    assert tool.output is not None and tool.output.unwrap(reason="test result") == '{"count":2}'
    assert [request.url.params.get("cursor") for request in requests] == [
        None,
        "first-cursor",
        "second-cursor",
    ]
    for request in requests:
        params = request.url.params
        assert datetime.fromisoformat(params["fromStartTime"]) == _START
        assert datetime.fromisoformat(params["toStartTime"]) == _END
        assert set(params["fields"].split(",")) == {
            "core",
            "basic",
            "io",
            "metadata",
            "trace_context",
        }
        assert "parseIoAsJson" not in params


@pytest.mark.parametrize(
    ("statuses", "reason"),
    [
        (401, TraceSourceError.Reason.AUTHENTICATION),
        (403, TraceSourceError.Reason.AUTHENTICATION),
        (429, TraceSourceError.Reason.RATE_LIMITED),
        (503, TraceSourceError.Reason.REQUEST_FAILED),
    ],
)
def test_failed_second_page_does_not_expose_payload_or_emit_partial_traces(
    wire, source, statuses, reason
) -> None:
    _, responses, requests = wire
    responses.extend(
        [
            _page(_span("root"), cursor="next"),
            httpx.Response(statuses, json={"message": "PRIVATE_FIXTURE_RESPONSE"}),
        ]
    )
    with pytest.raises(TraceSourceError) as caught:
        next(source.iter_traces())
    assert caught.value.reason is reason
    assert caught.value.http_status == statuses
    assert "PRIVATE_FIXTURE_RESPONSE" not in str(caught.value)
    assert len(requests) == 2


@pytest.mark.parametrize(
    ("rows", "reason"),
    [
        ([_span("child", parentObservationId="missing")], TraceSkipReason.ROOT_MISSING),
        ([_span("first"), _span("second")], TraceSkipReason.ROOT_AMBIGUOUS),
        (
            [_span("root"), _span("child", parentObservationId="missing")],
            TraceSkipReason.SPAN_TREE_INVALID,
        ),
        ([_span("root", input=None)], TraceSkipReason.ROOT_CONTENT_MISSING),
        ([_span("root", endTime="2026-12-19T12:00:00Z")], TraceSkipReason.WINDOW_INCOMPLETE),
    ],
)
def test_incomplete_trace_is_emitted_as_unusable(wire, source, rows, reason) -> None:
    wire[1].append(_page(*rows))
    [trace] = list(source.iter_traces())
    assert trace.trace_id == "trace-fixture"
    assert trace.skip_reason == reason
    assert trace.tool_spans == []


def test_uncaptured_tool_result_is_not_a_recorded_null(wire, source) -> None:
    wire[1].append(
        _page(
            _span("root"),
            _span(
                "tool",
                type="TOOL",
                name="search",
                parentObservationId="root",
                input="{}",
                output=None,
            ),
        )
    )
    [trace] = list(source.iter_traces())
    [tool] = trace.tool_spans
    assert tool.recording_error == "output_missing"


def test_repeated_cursor_rejects_the_snapshot(wire, source) -> None:
    wire[1].extend([_page(_span("root"), cursor="repeat"), _page(_span("other"), cursor="repeat")])
    with pytest.raises(TraceSourceError) as caught:
        next(source.iter_traces())
    assert caught.value.reason is TraceSourceError.Reason.PAGINATION


def test_observation_budget_never_emits_a_partial_trace(wire, source) -> None:
    wire[1].append(_page(_span("root"), cursor="more"))
    with pytest.raises(TraceSourceError) as caught:
        next(replace(source, max_observations=1, max_traces=1).iter_traces())
    assert caught.value.reason is TraceSourceError.Reason.OBSERVATION_LIMIT
    assert wire[2][0].url.params["limit"] == "1"


def test_standard_factory_constructs_the_installed_sdk_and_uses_observations_v2(
    monkeypatch, connection
) -> None:
    from langfuse import Langfuse
    from whatifd.adapters import build_trace_source

    transport, responses, requests = connection
    responses.append(_page(_span("root")))

    def build_sdk(**kwargs):
        return Langfuse(**kwargs, tracing_enabled=False, httpx_client=transport)

    monkeypatch.setattr("langfuse.Langfuse", build_sdk)
    monkeypatch.setenv("LANGFUSE_HOST", "https://langfuse.invalid")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-fixture")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-fixture")
    cfg = SourceConfig.model_validate(
        {"adapter": "langfuse", "langfuse_from": _START, "langfuse_to": _END}
    )
    [trace] = list(build_trace_source(cfg).iter_traces())
    assert trace.cohort == "failure"
    assert datetime.fromisoformat(requests[0].url.params["fromStartTime"]) == _START


def test_classifier_sees_only_wrapped_io_and_no_raw_observations(wire, source) -> None:
    wire[1].append(
        _page(_span("root", userId="user-fixture", metadata={"user_id": "user-fixture"}))
    )

    def classify(trace):
        assert isinstance(trace.input, Sensitive)
        assert isinstance(trace.output, Sensitive)
        assert isinstance(trace.user_id, Sensitive)
        assert isinstance(trace.session_id, Sensitive)
        assert isinstance(trace.metadata["user_id"], Sensitive)
        assert not hasattr(trace, "observations")
        return "baseline"

    [trace] = list(replace(source, cohort_classifier=classify).iter_traces())
    assert trace.skip_reason is None
    assert trace.replay_context is not None


def test_missing_legacy_sdk_surface_has_a_typed_diagnostic() -> None:
    api = SimpleNamespace(trace=SimpleNamespace(delete=lambda: None))
    source = LangfuseTraceSource(api=api, cohort_classifier=lambda _: "baseline", legacy=True)
    with pytest.raises(TraceSourceError) as caught:
        next(source.iter_traces())
    assert caught.value.reason is TraceSourceError.Reason.LEGACY_UNAVAILABLE


def test_dedicated_langfuse_read_only_smoke() -> None:
    names = ("HOST", "PUBLIC_KEY", "SECRET_KEY", "TRACE_ID", "FROM", "TO")
    settings = {name: os.environ.get(f"WHATIFD_TEST_LANGFUSE_{name}", "") for name in names}
    if not all(settings.values()):
        pytest.skip("Needs a dedicated Langfuse test project and known fixture trace/window.")
    with httpx.Client() as client:
        api = LangfuseAPI(
            base_url=settings["HOST"],
            username=settings["PUBLIC_KEY"],
            password=settings["SECRET_KEY"],
            httpx_client=client,
        )
        source = LangfuseTraceSource(
            api=api,
            cohort_classifier=lambda _: "baseline",
            list_kwargs={"trace_id": settings["TRACE_ID"]},
            from_start_time=datetime.fromisoformat(settings["FROM"]),
            to_start_time=datetime.fromisoformat(settings["TO"]),
        )
        [trace] = list(source.iter_traces())
        assert trace.trace_id == settings["TRACE_ID"]
        assert trace.skip_reason is None, trace.skip_reason
