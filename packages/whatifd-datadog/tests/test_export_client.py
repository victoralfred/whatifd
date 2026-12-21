"""Verify pagination and failure handling at the documented HTTP boundary."""

import pytest
from whatifd.adapters.protocols import TraceSourceError

from whatifd_datadog import DatadogTraceSource
from whatifd_datadog.client import DatadogExportClient, make_spans_provider

httpx = pytest.importorskip("httpx")


def _event(identifier: str) -> dict:
    return {
        "id": identifier,
        "type": "span",
        "attributes": {
            "trace_id": identifier,
            "input": {"value": "in"},
            "output": {"value": "out"},
        },
    }


def _mock_export(monkeypatch, responses):
    requests = []
    pages = iter(responses)

    def handle(request):
        requests.append(request)
        status, body = next(pages)
        return httpx.Response(status, json=body)

    client_class = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: client_class(transport=httpx.MockTransport(handle), **kwargs),
    )
    return requests


@pytest.mark.parametrize("terminal", [{"page": None}, {}])
def test_terminal_page_keeps_records_and_preserves_filters(monkeypatch, terminal) -> None:
    requests = _mock_export(
        monkeypatch,
        [
            (
                200,
                {"data": [_event("first")], "meta": {"page": {"after": "next"}, "status": "done"}},
            ),
            (200, {"data": [_event("last")], "meta": terminal}),
        ],
    )
    client = DatadogExportClient("fixture-key", "fixture-app", max_pages=2)
    provider = make_spans_provider(client, from_ts="now-1h", ml_app="fixture", page_limit=1)
    source = DatadogTraceSource(provider, cohort_classifier=lambda _: "baseline")

    assert [trace.trace_id for trace in source.iter_traces()] == ["first", "last"]
    first, second = requests
    assert first.url.path == "/api/v2/llm-obs/v1/spans/events"
    assert first.url.params["filter[from]"] == "now-1h"
    assert first.url.params["filter[ml_app]"] == "fixture"
    assert first.url.params["page[limit]"] == "1"
    assert "page[cursor]" not in first.url.params
    assert second.url.params["page[cursor]"] == "next"


@pytest.mark.parametrize(
    ("status", "page", "reason"),
    [
        (429, {"errors": ["private provider detail"]}, "RATE_LIMITED"),
        (503, {"errors": ["private provider detail"]}, "REQUEST_FAILED"),
        (200, {"data": [], "meta": {"status": "timeout"}}, "REQUEST_TIMEOUT"),
        (200, {"data": [], "meta": {"page": {"after": "another"}}}, "PAGINATION"),
        (200, {"data": [_event("second")], "meta": {"page": {"after": "next"}}}, "PAGINATION"),
        (200, {"data": [_event("second")], "meta": {"page": {"after": 1}}}, "PAGINATION"),
        (200, {"data": [_event("second")], "links": {"next": "continuation"}}, "PAGINATION"),
        (200, {"meta": {"page": None}}, "INVALID_RESPONSE"),
    ],
)
def test_failed_followup_page_never_emits_a_partial_trace_snapshot(
    monkeypatch, status, page, reason
) -> None:
    requests = _mock_export(
        monkeypatch,
        [(200, {"data": [_event("first")], "meta": {"page": {"after": "next"}}}), (status, page)],
    )
    client = DatadogExportClient("fixture-key", "fixture-app")
    source = DatadogTraceSource(
        make_spans_provider(client, from_ts="now-1h"), cohort_classifier=lambda _: "baseline"
    )

    with pytest.raises(TraceSourceError) as failure:
        next(source.iter_traces())
    assert failure.value.reason.name == reason
    assert failure.value.http_status == (status if status >= 400 else None)
    assert "private provider detail" not in str(failure.value)
    assert len(requests) == 2


def test_export_fails_at_page_budget_if_cursor_remains(monkeypatch) -> None:
    requests = _mock_export(
        monkeypatch, [(200, {"data": [_event("first")], "meta": {"page": {"after": "next"}}})]
    )
    client = DatadogExportClient("fixture-key", "fixture-app", max_pages=1)

    with pytest.raises(TraceSourceError) as failure:
        list(client.iter_span_pages(from_ts="now-1h"))
    assert failure.value.reason is TraceSourceError.Reason.PAGE_LIMIT
    assert len(requests) == 1


def test_page_byte_budget_is_checked_before_json_parsing(monkeypatch) -> None:
    http_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: http_client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, content=b"x" * 512)),
            **kwargs,
        ),
    )
    client = DatadogExportClient("fixture-key", "fixture-app", max_page_bytes=128)
    with pytest.raises(TraceSourceError) as error:
        next(client.iter_span_pages(from_ts="now-1h"))
    assert error.value.reason is TraceSourceError.Reason.PAYLOAD_LIMIT
