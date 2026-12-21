"""Bound retained provider and replay payloads without exporting their content."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, fields, is_dataclass
from datetime import date, time, timedelta
from itertools import chain
from numbers import Number

from pydantic import BaseModel

from whatifd.deadlines import remaining_seconds
from whatifd.execution import active_metrics
from whatifd.types.sensitive import Sensitive

DEFAULT_MAX_SOURCE_TRACES = 10_000
DEFAULT_MAX_SOURCE_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_TRACE_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_SPANS = 50_000
DEFAULT_MAX_FAILURE_RECORDS = 10_000


class ResourceLimitError(ValueError):
    """A bounded stage exhausted a resource before it completed."""

    def __init__(self, resource: str, limit: int) -> None:
        self.resource = resource
        self.limit = limit
        super().__init__(f"The run reached its {resource} limit ({limit}).")


def payload_cost(value: object, limit: int, *, depth: int = 0) -> int:
    """Charge payload bytes and a fixed per-node overhead before encoding."""
    used = 0
    levels: list[Iterator[object]] = [iter((value,))]
    while levels:
        try:
            item = next(levels[-1])
        except StopIteration:
            levels.pop()
            continue
        used += 32
        if used > limit or depth + len(levels) > 40:
            raise ResourceLimitError("payload_bytes", limit)
        if isinstance(item, str):
            used += len(item) * (1 if item.isascii() else 4)
        elif isinstance(item, (bytes, bytearray)):
            used += len(item)
        elif isinstance(item, Sensitive):
            used += item._payload_cost(limit - used, depth + len(levels))
        elif isinstance(item, BaseModel):
            levels.append(
                iter(
                    chain.from_iterable(chain(vars(item).items(), (item.model_extra or {}).items()))
                )
            )
        elif is_dataclass(item) and not isinstance(item, type):
            levels.append(iter(tuple(getattr(item, field.name) for field in fields(item))))
        elif isinstance(item, Mapping):
            levels.append(iter(chain.from_iterable(item.items())))
        elif isinstance(item, (list, tuple, set, frozenset)):
            levels.append(iter(item))
        elif item is not None and not isinstance(item, (Number, date, time, timedelta)):
            # Provider-specific leaves may be normalized by the adapter.
            # Charge their shallow size without invoking formatting hooks.
            from sys import getsizeof

            used += getsizeof(item, 0)
        if used > limit:
            raise ResourceLimitError("payload_bytes", limit)
    return used


@dataclass(slots=True)
class SpanBudget:
    max_spans: int = DEFAULT_MAX_SPANS
    max_bytes: int = DEFAULT_MAX_SOURCE_BYTES
    spans: int = 0
    bytes: int = 0

    def add(self, span: object) -> None:
        from whatifd.adapters.protocols import TraceSourceError

        remaining_seconds()
        if self.spans >= self.max_spans:
            raise TraceSourceError(TraceSourceError.Reason.SPAN_LIMIT)
        try:
            size = payload_cost(span, self.max_bytes - self.bytes)
        except ResourceLimitError:
            raise TraceSourceError(TraceSourceError.Reason.PAYLOAD_LIMIT) from None
        self.spans += 1
        self.bytes += size
        if (metrics := active_metrics.get()) is not None:
            metrics.add("source_spans")
            metrics.add("span_payload_bytes", size)
