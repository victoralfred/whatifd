"""Per-trace `delta_fn` closure threading runner + scorer.

Phase 10.3 of the v0.1 implementation plan. The CLI's
`_run_fork_pipeline` (Phase 10.4) needs a `Callable[[RawTrace],
float]` to hand to `whatifd.pipeline.run_pipeline`. That closure
must:

1. Run the user-supplied runner against the trace input — sync
   via `whatifd.replay.kernel.replay_one_trace`, async via
   `whatifd.replay.kernel_async.replay_one_trace_async`. The
   `LoadedRunner.kind` from Phase 10.2 picks the kernel.
2. Project the resulting `ReplayOutput` into a `ScoreCase` along
   with the original trace artifacts.
3. Call `Scorer.score(case)` and return `JudgeResult.score`.

## Failure mapping (cardinal #1)

A kernel `ReplayFailure` carries its code and details to the pipeline
through `_ReplayStageError`. After a successful replay, missing scorer
output raises `_ScorerStructuralError` and scorer exceptions raise
`_ScorerUnavailableError`. The pipeline can account for successful
replay independently of the score result.

## Why a module, not a method

The closure carries state — the runner, the scorer, the change
config, the timeout — but it must be a plain function callable to
fit `run_pipeline`'s `delta_fn` parameter shape. A factory
function (`build_delta_fn(...)`) returning a closure keeps the
state-binding explicit and testable in isolation, separate from
the CLI dispatcher in Phase 10.4.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, cast

from whatifd.adapters.protocols import JudgeResult
from whatifd.adapters.tool_recording import decode_recorded_json
from whatifd.contract import (
    AsyncRunner,
    ReplayConfig,
    ReplayOutput,
    Runner,
    ScoreCase,
    TraceInput,
    TraceOutput,
)
from whatifd.exec_runner import ExecRunnerError
from whatifd.isolated_runner import IsolatedRunner
from whatifd.replay.kernel import replay_one_trace
from whatifd.replay.kernel_async import replay_one_trace_async
from whatifd.replay.result import ReplayFailure, ReplaySuccess
from whatifd.replay.tool_cache import ToolTranscriptError, build_tool_cache

if TYPE_CHECKING:
    from collections.abc import Callable

    from whatifd.adapters.protocols import RawTrace, Scorer
    from whatifd.config import ChangeConfig
    from whatifd.runner_loader import LoadedRunner


# Typed-error classes moved to `whatifd.replay.closure_errors` so
# `whatifd.pipeline` (core layer) can isinstance-narrow against them
# WITHOUT importing CLI-layer code (which would invert module
# hierarchy). Re-exported here for backward-compat with anything
# that imported them from this module historically; the canonical
# home is now `whatifd.replay.closure_errors`.
from whatifd.replay.closure_errors import (
    _ReplayStageError,
    _ScorerStructuralError,
    _ScorerUnavailableError,
)


def build_delta_fn(
    *,
    loaded_runner: LoadedRunner,
    scorer: Scorer,
    change: ChangeConfig,
    replay_timeout_seconds: float,
) -> Callable[[RawTrace], float]:
    """Build a per-trace `delta_fn` for `run_pipeline`.

    The returned closure does replay → score per trace. Sync vs
    async runner is selected by `loaded_runner.kind`; the async
    branch wraps the kernel call in `asyncio.run` (one event loop
    per trace, acceptable for v0.1 — the pipeline is I/O-bound and
    fork concurrency is bounded by `run_pipeline`'s sequential
    iteration anyway).
    """
    replay_config = ReplayConfig(
        system_prompt=change.system_prompt,
        model=change.model,
    )
    runner = loaded_runner.callable_
    is_async = loaded_runner.kind == "async"

    def _delta_fn(rt: RawTrace) -> float:
        # Cardinal #5 unwrap at the boundary. The Sensitive[str]
        # protections are for serialization-redaction; the runner's
        # contract takes plain str, so we unwrap with an explicit
        # audit reason naming this call site.
        user_message = rt.user_message.unwrap(
            reason="cli_pipeline.delta_fn: feed runner trace_input"
        )
        original_response = rt.original_response.unwrap(
            reason="cli_pipeline.delta_fn: build ScoreCase.original_output"
        )

        try:
            decoded_context = (
                decode_recorded_json(
                    rt.replay_context.unwrap(reason="cli_pipeline: restore recorded input context")
                )
                if rt.replay_context is not None
                else None
            )
            context = decoded_context if isinstance(decoded_context, dict) else None
            if rt.replay_context is not None and context is None:
                raise ValueError("Expected recorded context object.")
            trace_input = TraceInput(
                user_message=user_message, trace_id=rt.trace_id, context=context
            )
        except (ValueError, RecursionError):
            raise _ReplayStageError(
                replay_code="tool_recording_incomplete",
                message="The source recorded invalid replay context.",
                details={"reason": "invalid_replay_context"},
            ) from None
        # Populate the strict `use-original` tool cache from the trace's
        # recorded tool spans (#108, 108b-2). A runner that calls
        # `tool_cache.lookup(name, args)` gets the original output back when
        # its replay args match the recorded ones — destructive side effects
        # don't re-fire. A genuine miss (the runner calls a tool/args the
        # original turn didn't) still raises `CacheMissError` →
        # `ReplayFailure(tool_cache_miss)`, the correct cardinal-#1 surface.
        # Empty when the trace has no tool spans (e.g., the adapter emits
        # none, or a prompt-only agent), which preserves the prior behavior.
        try:
            if rt.tool_recording_error is not None:
                raise ToolTranscriptError(
                    "tool_recording_incomplete",
                    "The source could not supply a required transcript.",
                    **rt.tool_recording_error.details(),
                )
            tool_cache = build_tool_cache(rt.tool_spans, trace_id=rt.trace_id)
        except ToolTranscriptError as exc:
            raise _ReplayStageError(
                replay_code=exc.code, message=str(exc), details=exc.details
            ) from exc

        if is_async:
            # `asyncio.run` creates a fresh event loop and
            # therefore can't be called from inside a running loop.
            # The CLI dispatcher is sync; this is fine for v0.1.
            #
            # TODO(Phase 11): one event loop per async-runner trace
            # defeats httpx.AsyncClient connection reuse for users
            # whose runners construct a client per call. The fix is
            # a shared loop optionally injected into `build_delta_fn`;
            # cascade-catalog entry "Phase 11: shared asyncio loop
            # for async-runner trace stream". v0.1 acceptable
            # because (a) the workload is I/O-bound by judge latency
            # not connection setup, and (b) sync runners get reuse
            # via httpx.Client normally — async-runner users with
            # connection-reuse needs can use the sync API.
            #
            # The Phase 10.2 loader already validated this is an
            # AsyncRunner (via `inspect.iscoroutinefunction` +
            # `isinstance` belt-and-suspenders). The cast tells
            # mypy what we already proved at load time, without
            # widening LoadedRunner.callable_'s type.
            replay_result = asyncio.run(
                replay_one_trace_async(
                    trace_id=rt.trace_id,
                    cohort=rt.cohort,
                    trace_input=trace_input,
                    config=replay_config,
                    tool_cache=tool_cache,
                    runner=cast(AsyncRunner, runner),
                    timeout_seconds=replay_timeout_seconds,
                )
            )
        else:
            replay_result = replay_one_trace(
                trace_id=rt.trace_id,
                cohort=rt.cohort,
                trace_input=trace_input,
                config=replay_config,
                tool_cache=tool_cache,
                runner=cast(Runner, runner),
                timeout_seconds=replay_timeout_seconds,
            )

        if isinstance(replay_result, ReplayFailure):
            if isinstance(runner, IsolatedRunner):
                try:
                    runner.close()
                except ExecRunnerError:
                    raise _ReplayStageError(
                        replay_code="runner_exception",
                        message="The isolated runner failed to stop.",
                        details={"exception_type": "ExecRunnerError", "message": "Cleanup failed."},
                    ) from None
            raise _ReplayStageError(
                replay_code=replay_result.code,
                message=f"replay failed [{replay_result.code}]: {replay_result.message}",
                details=replay_result.details,
            )
        # The kernel's contract is `ReplaySuccess | ReplayFailure`.
        # `if not isinstance(...): raise` rather than `assert` because
        # `python -O` strips asserts; cardinal #1 mandates structured
        # failure under all run modes including optimized production
        # deployments. A future kernel widening (e.g., a third
        # variant) would land here as a typed `_ReplayStageError`,
        # not an AttributeError on `.output`.
        if not isinstance(replay_result, ReplaySuccess):
            raise _ReplayStageError(
                replay_code="runner_exception",
                details={"exception_type": "TypeError", "message": "Unexpected replay result type"},
                message=(
                    f"replay kernel returned unexpected type "
                    f"{type(replay_result).__name__!r}; sealed-union "
                    "violation."
                ),
            )
        replayed_output: ReplayOutput = replay_result.output

        # Thread the original trace's tool spans into the ScoreCase so the
        # scorer can read the reference (the tool results the agent actually
        # observed) via `case.original_output.tool_spans` — issue #108 / 108b.
        # Previously dropped, which forced faithfulness-style scorers to
        # re-fetch the reference out of band (see the live-Langfuse session).
        # The replayed side's tool_spans already arrive on `replayed_output`
        # from the runner. Tool-span content is `Sensitive[str]` and never
        # reaches the wire report (ReportV01 carries no tool spans).
        case = ScoreCase(
            trace_id=rt.trace_id,
            cohort=rt.cohort,  # type: ignore[arg-type]
            input=trace_input,
            original_output=TraceOutput(text=original_response, tool_spans=list(rt.tool_spans)),
            replayed_output=replayed_output,
        )
        try:
            judge = scorer.score(case)
        except Exception as exc:
            raise _ScorerUnavailableError(exc) from exc
        if not isinstance(judge, JudgeResult):
            raise _ScorerStructuralError(message="Scorer did not return a JudgeResult.")
        if judge.score is None:
            # Cardinal #1: structural scorer failure. The rationale
            # is Sensitive[str]; surface its classification only
            # (not the unwrapped text) in the exception message so
            # the pipeline's `make_failure_record` doesn't bake
            # rationale text into a FailureRecord.message field.
            raise _ScorerStructuralError(
                rationale_classification=judge.rationale.classification,
                message=(
                    "scorer returned JudgeResult(score=None); see rationale "
                    f"(classification={judge.rationale.classification!r})"
                ),
            )
        return judge.score

    # Document the closure's runner-shape on the returned callable
    # so a future debugger / tracer that inspects the function can
    # see whether async or sync runner is active without needing
    # to query the LoadedRunner directly.
    _delta_fn.__doc__ = (
        f"delta_fn closure (runner={loaded_runner.reference}, kind={loaded_runner.kind})"
    )
    return _delta_fn


__all__ = ["build_delta_fn"]
