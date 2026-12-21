"""Thin HTTP client for the Datadog LLM Observability Export API.

R-1 (2026-06-04) established that the official `datadog-api-client` SDK does
not expose the spans-read path, so this module is a minimal `httpx` wrapper
over the documented endpoints:

- `GET  /api/v2/llm-obs/v1/spans/events`          (list)
- `POST /api/v2/llm-obs/v1/spans/events/search`   (filtered)

https://docs.datadoghq.com/llm_observability/investigate/export_api/

`httpx` is imported lazily (the `[live]` extra) so importing
`whatifd_datadog` core stays dependency-light and offline-testable.

## Cardinal alignment
- **#1 failure-as-data:** the Export API defaults to the **last 15 minutes**
  if no window is given. `make_spans_provider` REQUIRES an explicit
  `from_ts`, raising `ValueError` rather than silently returning a
  near-empty cohort. Missing `httpx` raises a clear `RuntimeError` with an
  install hint, never a bare `ImportError` deep in a generator.
- **#9 orchestration, not compute:** streaming pagination via a generator;
  no buffering of the full result set.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from math import isfinite

from whatifd.adapters.protocols import TraceSourceError
from whatifd.deadlines import remaining_seconds
from whatifd.resources import DEFAULT_MAX_SOURCE_BYTES

_LIST_PATH = "/api/v2/llm-obs/v1/spans/events"
# The Export API caps `page[limit]` at 5000; default to a conservative page.
_DEFAULT_PAGE_LIMIT = 1000
_MAX_PAGE_LIMIT = 5000
_DEFAULT_MAX_PAGES = 100


def _decode_page(body: object, *, limit: int) -> tuple[list[dict[str, object]], str | None]:
    if not isinstance(body, dict):
        raise TraceSourceError(TraceSourceError.Reason.INVALID_RESPONSE)
    meta = body.get("meta", {})
    if not isinstance(meta, dict):
        raise TraceSourceError(TraceSourceError.Reason.INVALID_RESPONSE)
    status = meta.get("status", "done")
    if status == "timeout":
        raise TraceSourceError(TraceSourceError.Reason.REQUEST_TIMEOUT)
    data = body.get("data")
    if status != "done" or body.get("errors") or not isinstance(data, list) or len(data) > limit:
        raise TraceSourceError(TraceSourceError.Reason.INVALID_RESPONSE)
    events: list[dict[str, object]] = []
    for event in data:
        if not isinstance(event, dict):
            raise TraceSourceError(TraceSourceError.Reason.INVALID_RESPONSE)
        attributes = event.get("attributes")
        if not isinstance(attributes, dict) or not isinstance(attributes.get("trace_id"), str):
            raise TraceSourceError(TraceSourceError.Reason.INVALID_RESPONSE)
        if not attributes["trace_id"].strip():
            raise TraceSourceError(TraceSourceError.Reason.INVALID_RESPONSE)
        events.append(event)

    page = meta.get("page")
    if page is not None and not isinstance(page, dict):
        raise TraceSourceError(TraceSourceError.Reason.PAGINATION)
    cursor = page.get("after") if page is not None else None
    if cursor is not None and (
        not isinstance(cursor, str) or not cursor.strip() or len(cursor) > 8192 or not events
    ):
        raise TraceSourceError(TraceSourceError.Reason.PAGINATION)
    links = body.get("links")
    if links is not None and (
        not isinstance(links, dict) or (links.get("next") and cursor is None)
    ):
        raise TraceSourceError(TraceSourceError.Reason.PAGINATION)
    return events, cursor


def _http_error(status: int) -> TraceSourceError:
    if status in {401, 403}:
        reason = TraceSourceError.Reason.AUTHENTICATION
    elif status == 429:
        reason = TraceSourceError.Reason.RATE_LIMITED
    else:
        reason = TraceSourceError.Reason.REQUEST_FAILED
    return TraceSourceError(reason, http_status=status)


@dataclass(frozen=True, slots=True)
class DatadogExportClient:
    """Minimal client for the LLM-Obs Export API.

    Auth uses BOTH the API key and the Application key (the Export API
    requires the application key, not just the API key). `site` selects the
    Datadog region (`datadoghq.com`, `datadoghq.eu`, `us3.datadoghq.com`,
    ...); the base URL is `https://api.{site}`.
    """

    api_key: str
    app_key: str
    site: str = "datadoghq.com"
    timeout_seconds: float = 30.0
    max_pages: int = _DEFAULT_MAX_PAGES
    max_page_bytes: int = 8 * 1024 * 1024
    max_export_bytes: int = DEFAULT_MAX_SOURCE_BYTES

    @property
    def base_url(self) -> str:
        return f"https://api.{self.site}"

    def _headers(self) -> dict[str, str]:
        return {
            "DD-API-KEY": self.api_key,
            "DD-APPLICATION-KEY": self.app_key,
            "Accept": "application/json",
            "Accept-Encoding": "identity",
        }

    def iter_span_pages(
        self,
        *,
        from_ts: str,
        to_ts: str = "now",
        ml_app: str | None = None,
        query: str | None = None,
        page_limit: int = _DEFAULT_PAGE_LIMIT,
    ) -> Iterator[list[dict[str, object]]]:
        """Yield successive pages of raw span-event objects (JSON:API `data`).

        Each yielded item is one page: a list of `{id, type, attributes}`
        objects. Exhaust the iterator to confirm snapshot completeness.
        Invalid responses and interrupted exports raise `TraceSourceError`.
        """
        try:
            import httpx  # type: ignore[import-not-found,unused-ignore]
        except ImportError:  # pragma: no cover - exercised only without [live]
            raise TraceSourceError(TraceSourceError.Reason.DATADOG_CLIENT_SETUP) from None

        if page_limit < 1 or self.max_pages < 1:
            raise TraceSourceError(TraceSourceError.Reason.PAGINATION)
        if self.max_page_bytes < 1 or self.max_export_bytes < 1:
            raise TraceSourceError(TraceSourceError.Reason.PAYLOAD_LIMIT)
        if not isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise TraceSourceError(TraceSourceError.Reason.REQUEST_TIMEOUT)
        limit = min(page_limit, _MAX_PAGE_LIMIT)
        params: dict[str, str | int] = {
            "filter[from]": from_ts,
            "filter[to]": to_ts,
            "page[limit]": limit,
        }
        if ml_app is not None:
            params["filter[ml_app]"] = ml_app
        if query is not None:
            params["filter[query]"] = query

        with httpx.Client(
            base_url=self.base_url, headers=self._headers(), timeout=self.timeout_seconds
        ) as http:
            cursor: str | None = None
            seen_cursors: set[str] = set()
            bytes_left = self.max_export_bytes
            for page_number in range(1, self.max_pages + 1):
                page_params = dict(params)
                if cursor is not None:
                    page_params["page[cursor]"] = cursor
                remaining = remaining_seconds()
                timeout = (
                    self.timeout_seconds
                    if remaining is None
                    else min(remaining, self.timeout_seconds)
                )
                try:
                    with http.stream(
                        "GET", _LIST_PATH, params=page_params, timeout=timeout
                    ) as resp:
                        resp.raise_for_status()
                        if resp.headers.get("content-encoding", "identity") != "identity":
                            raise TraceSourceError(TraceSourceError.Reason.INVALID_RESPONSE)
                        limit_bytes = min(bytes_left, self.max_page_bytes)
                        raw = bytearray()
                        for chunk in resp.iter_bytes(chunk_size=65536):
                            remaining_seconds()
                            if len(raw) + len(chunk) > limit_bytes:
                                raise TraceSourceError(TraceSourceError.Reason.PAYLOAD_LIMIT)
                            raw.extend(chunk)
                        bytes_left -= len(raw)
                    body: object = json.loads(raw)
                except TraceSourceError:
                    raise
                except httpx.HTTPStatusError as exc:
                    raise _http_error(exc.response.status_code) from None
                except httpx.TimeoutException:
                    raise TraceSourceError(TraceSourceError.Reason.REQUEST_TIMEOUT) from None
                except httpx.RequestError:
                    raise TraceSourceError(TraceSourceError.Reason.REQUEST_FAILED) from None
                except (ValueError, RecursionError):
                    raise TraceSourceError(TraceSourceError.Reason.INVALID_RESPONSE) from None
                data, cursor = _decode_page(body, limit=limit)
                if cursor is None:
                    yield data
                    return
                if cursor in seen_cursors:
                    raise TraceSourceError(TraceSourceError.Reason.PAGINATION)
                if page_number == self.max_pages:
                    raise TraceSourceError(TraceSourceError.Reason.PAGE_LIMIT)
                seen_cursors.add(cursor)
                yield data


def _normalize_event(event: dict[str, object]) -> dict[str, object]:
    """Flatten one JSON:API span event (`{id, type, attributes}`) into the
    flat span dict `DatadogTraceSource` consumes. The `attributes` object
    holds the span fields (`trace_id`, `parent_id`, `span_kind`, `input`,
    `output`, ...); `span_id` is the top-level `id`."""
    attributes = event.get("attributes")
    attrs: dict[str, object] = dict(attributes) if isinstance(attributes, dict) else {}
    span_id = event.get("id")
    if "span_id" not in attrs and span_id:
        attrs["span_id"] = span_id
    return attrs


def make_spans_provider(
    client: DatadogExportClient,
    *,
    from_ts: str,
    to_ts: str = "now",
    ml_app: str | None = None,
    query: str | None = None,
    page_limit: int = _DEFAULT_PAGE_LIMIT,
) -> Callable[[], Iterator[dict[str, object]]]:
    """Build a zero-arg `spans_provider` for `DatadogTraceSource`.

    REQUIRES an explicit `from_ts` (e.g. `"now-24h"` or an ISO/epoch
    timestamp). The Export API defaults to the last 15 minutes when no
    window is set, which would silently return a near-empty cohort — a
    cardinal-#1 failure mode. An empty `from_ts` raises `ValueError`.
    """
    if not from_ts:
        raise ValueError(
            "make_spans_provider requires an explicit `from_ts` (e.g. 'now-24h'). "
            "The Datadog Export API defaults to the last 15 minutes, which would "
            "silently yield a near-empty cohort."
        )

    def _provider() -> Iterator[dict[str, object]]:
        for page in client.iter_span_pages(
            from_ts=from_ts,
            to_ts=to_ts,
            ml_app=ml_app,
            query=query,
            page_limit=page_limit,
        ):
            for event in page:
                yield _normalize_event(event)

    return _provider


__all__ = [
    "DatadogExportClient",
    "make_spans_provider",
]
