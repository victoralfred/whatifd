"""Run async replay with cooperative cancellation and typed failures."""

from __future__ import annotations

from typing import TYPE_CHECKING

from whatifd.deadlines import Deadline, DeadlineExceededError, await_with_deadline, bind_deadline
from whatifd.replay.result import ReplayFailure, ReplayResult, ReplaySuccess
from whatifd.replay.tool_cache import CacheMissError, StrictToolCache, ToolTranscriptError

if TYPE_CHECKING:
    from whatifd.contract import AsyncRunner, ReplayConfig, ToolCache, TraceInput


async def replay_one_trace_async(
    *,
    trace_id: str,
    cohort: str,
    trace_input: TraceInput,
    config: ReplayConfig,
    tool_cache: ToolCache,
    runner: AsyncRunner,
    timeout_seconds: float,
    deadline: Deadline | None = None,
) -> ReplayResult:
    """Replay on the caller's event loop and propagate external cancellation."""
    budget = deadline or Deadline.after("replay", timeout_seconds)
    try:
        with bind_deadline(budget):
            output = await await_with_deadline(runner(trace_input, config, tool_cache))
        if isinstance(tool_cache, StrictToolCache):
            tool_cache.require_complete()
    except DeadlineExceededError as exc:
        return ReplayFailure(
            trace_id=trace_id,
            cohort=cohort,
            code="runner_timeout",
            message="Async replay exceeded the configured timeout.",
            details={"timeout_seconds": float(exc.seconds)},
        )
    except CacheMissError as exc:
        return ReplayFailure(
            trace_id=trace_id,
            cohort=cohort,
            code="tool_cache_miss",
            message=str(exc),
            details=exc.details_for_failure(),
        )
    except ToolTranscriptError as exc:
        return ReplayFailure(
            trace_id=trace_id,
            cohort=cohort,
            code=exc.code,
            message=str(exc),
            details=exc.details,
        )
    except Exception as exc:
        # Mirrors the sync kernel's exception_failure builder.
        # Inlined here rather than importing the sync helper to
        # avoid coupling the async path to the sync module's
        # private API surface; the truncation logic is identical.
        raw_message = str(exc)
        truncated = (
            raw_message if len(raw_message) <= 2048 else raw_message[:2048] + "...(truncated)"
        )
        return ReplayFailure(
            trace_id=trace_id,
            cohort=cohort,
            code="runner_exception",
            message=(
                f"async runner raised {type(exc).__name__} on trace {trace_id!r}: {truncated}"
            ),
            details={
                "exception_type": type(exc).__name__,
                "message": truncated,
            },
        )
    else:
        return ReplaySuccess(trace_id=trace_id, cohort=cohort, output=output)


__all__ = ["replay_one_trace_async"]
