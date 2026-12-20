"""Normalize provider tool I/O into the in-process replay contract."""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Literal, TypeVar, cast

from pydantic import JsonValue

from whatifd.contract import ToolSpan
from whatifd.serialization.canonical import canonical_json_bytes
from whatifd.types.sensitive import Sensitive

MISSING = object()
CAPTURED_IO = "_whatifd_replay_io"
_Span = TypeVar("_Span")


def captured_io(span: dict[str, object], input_key: str, output_key: str) -> Sensitive[object]:
    return Sensitive((span.get(input_key, MISSING), span.get(output_key, MISSING)), "user_content")


def read_captured_io(span: dict[str, object]) -> tuple[object, object]:
    captured = span.get(CAPTURED_IO)
    if isinstance(captured, Sensitive):
        pair = captured.unwrap(reason="adapter: normalize the recorded replay input and output")
        if isinstance(pair, tuple) and len(pair) == 2:
            return pair[0], pair[1]
    return MISSING, MISSING


def _validate_json(value: object) -> None:
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float) and math.isfinite(value):
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _validate_json(item)
        return
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        for item in value.values():
            _validate_json(item)
        return
    raise ValueError("Expected a finite JSON value.")


def decode_recorded_json(text: str) -> JsonValue:
    value: object = json.loads(text)
    _validate_json(value)
    return cast(JsonValue, value)


def structured_input(
    payload: object,
    *,
    encoded_json: bool = False,
) -> Sensitive[str] | None:
    """Keep structured provider input available separately from display text."""
    try:
        if encoded_json and isinstance(payload, str):
            payload = decode_recorded_json(payload)
        if isinstance(payload, (dict, list, tuple)):
            _validate_json(payload)
            return Sensitive(
                canonical_json_bytes({"recorded_input": payload}).decode("ascii"),
                "user_content",
            )
    except (ValueError, RecursionError):
        # Preserve evidence that structured context existed but was
        # malformed, so replay can fail without exposing input content.
        return Sensitive("null", "user_content")
    return None


def datetime_order(value: object) -> float | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.timestamp()
    return None


def ordered_spans(
    spans: Sequence[_Span],
    order: Callable[[_Span], float | int | None],
    *,
    include: Callable[[_Span], bool] | None = None,
) -> list[_Span]:
    """Sort eligible spans in their original slots when all eligible times are known."""
    result = list(spans)
    slots: list[int] = []
    timed: list[tuple[int | float, _Span]] = []
    for index, span in enumerate(spans):
        if include is not None and not include(span):
            continue
        position = order(span)
        if position is None:
            return result
        slots.append(index)
        timed.append((position, span))
    for index, (_, span) in zip(slots, sorted(timed, key=lambda item: item[0]), strict=True):
        result[index] = span
    return result


def recorded_tool_span(
    *,
    name: object,
    invocation_id: object,
    arguments: object,
    result: object,
    result_is_json: bool = False,
    input_text: Sensitive[str] | None = None,
    attributes: dict[str, object] | None = None,
    kind: str = "tool",
) -> ToolSpan:
    """Preserve native JSON results and report unusable tool input as data."""
    args = None
    output = None
    error = None
    output_format: Literal["text", "json"] = "text"
    if not isinstance(name, str) or not name.strip():
        error = "tool_name_missing"
        name = "tool"
    elif arguments is MISSING:
        error = "arguments_missing"
    else:
        try:
            decoded = decode_recorded_json(arguments) if isinstance(arguments, str) else arguments
            _validate_json(decoded)
            if not isinstance(decoded, dict):
                raise ValueError("Recorded arguments must be a JSON object.")
            args = decoded
        except (ValueError, RecursionError):
            error = "invalid_arguments"
    if result is MISSING:
        error = error or "output_missing"
    else:
        try:
            if isinstance(result, str) and not result_is_json:
                output = Sensitive(result, "user_content")
            else:
                decoded_result = decode_recorded_json(result) if isinstance(result, str) else result
                _validate_json(decoded_result)
                output = Sensitive(
                    canonical_json_bytes(decoded_result).decode("ascii"), "user_content"
                )
                output_format = "json"
        except (ValueError, RecursionError):
            error = error or "invalid_result"
    return ToolSpan(
        name=name,
        kind=kind,
        tool_call_id=invocation_id if isinstance(invocation_id, str) else None,
        input=input_text,
        output=output,
        output_format=output_format,
        args=args,
        recording_error=error,
        attributes=attributes or {},
    )
