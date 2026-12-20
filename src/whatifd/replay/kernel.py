"""Run synchronous replay and classify expected failures.

Trusted Python callbacks get a cooperative deadline. Supervised runners apply
the deadline to their protocol before returning, including child teardown.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from whatifd.deadlines import Deadline, DeadlineExceededError, call_with_deadline
from whatifd.replay.result import ReplayFailure, ReplayResult, ReplaySuccess
from whatifd.replay.tool_cache import CacheMissError, StrictToolCache, ToolTranscriptError

if TYPE_CHECKING:
    from whatifd.contract import ReplayConfig, Runner, ToolCache, TraceInput


def replay_one_trace(
    *,
    trace_id: str,
    cohort: str,
    trace_input: TraceInput,
    config: ReplayConfig,
    tool_cache: ToolCache,
    runner: Runner,
    timeout_seconds: float,
    deadline: Deadline | None = None,
    stop_on_timeout: bool = False,
) -> ReplayResult:
    """Return a structured replay result for the given trace.

    The CLI aborts the run if a trusted callback times out because that
    callback may still be unwinding. A supervised runner can safely recover
    on the next trace after its failed session has been reaped.
    """
    from whatifd.exec_runner import ExecRunner, RunnerCleanupError
    from whatifd.isolated_runner import IsolatedRunner

    budget = deadline or Deadline.after("replay", timeout_seconds)
    supervised = isinstance(runner, (ExecRunner, IsolatedRunner))
    try:
        if isinstance(runner, (ExecRunner, IsolatedRunner)):
            output = runner(trace_input, config, tool_cache, deadline=budget)
        else:
            output = call_with_deadline(lambda: runner(trace_input, config, tool_cache), budget)
        budget.remaining()
        if isinstance(tool_cache, StrictToolCache):
            tool_cache.require_complete()
    except DeadlineExceededError as exc:
        if stop_on_timeout and (not supervised or exc.stage == "run"):
            raise
        return _timeout_failure(
            trace_id=trace_id,
            cohort=cohort,
            timeout_seconds=exc.seconds,
        )
    except RunnerCleanupError:
        raise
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
        # Any other exception escaping the runner is classified as
        # `runner_exception` per the registry. The exception type
        # and message land in `details`; the registry spec for
        # `runner_exception` lists them as required_details.
        return _exception_failure(trace_id=trace_id, cohort=cohort, exc=exc)
    else:
        return ReplaySuccess(trace_id=trace_id, cohort=cohort, output=output)


def _timeout_failure(*, trace_id: str, cohort: str, timeout_seconds: float) -> ReplayFailure:
    return ReplayFailure(
        trace_id=trace_id,
        cohort=cohort,
        code="runner_timeout",
        message="Replay exceeded the configured timeout.",
        details={"timeout_seconds": float(timeout_seconds)},
    )


def _exception_failure(*, trace_id: str, cohort: str, exc: Exception) -> ReplayFailure:
    # Truncate the exception message at a reasonable bound — a
    # runner that raises with a 1MB message would otherwise bloat
    # the report. 2048 chars is enough for a typical traceback's
    # last line plus context.
    raw_message = str(exc)
    truncated = raw_message if len(raw_message) <= 2048 else raw_message[:2048] + "...(truncated)"
    return ReplayFailure(
        trace_id=trace_id,
        cohort=cohort,
        code="runner_exception",
        message=f"runner raised {type(exc).__name__} on trace {trace_id!r}: {truncated}",
        # `runner_exception` registry spec: required_details=
        # ("exception_type", "message").
        details={
            "exception_type": type(exc).__name__,
            "message": truncated,
        },
    )


# Public surface: the kernel function. Internal helpers stay private
# (leading underscore) so they don't accumulate as accidental API.
__all__ = ["replay_one_trace"]
