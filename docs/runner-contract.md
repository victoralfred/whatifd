# Runner contract

The `Runner` protocol is whatifd's only user-facing extension point in v0.1. You implement it; whatifd calls it once per selected trace during replay.

The canonical Pydantic models live in [`src/whatifd/contract/__init__.py`](../src/whatifd/contract/__init__.py) — that file is the source of truth. This page is the consumer-facing reference.

## The protocol

```python
from typing import Awaitable, Protocol, runtime_checkable
from whatifd.contract import ReplayConfig, ReplayOutput, ToolCache, TraceInput


@runtime_checkable
class Runner(Protocol):
    """Sync runner."""

    def __call__(
        self,
        trace_input: TraceInput,
        config: ReplayConfig,
        tool_cache: ToolCache,
    ) -> ReplayOutput: ...


@runtime_checkable
class AsyncRunner(Protocol):
    """Async runner. Sync and async are NOT interchangeable."""

    def __call__(
        self,
        trace_input: TraceInput,
        config: ReplayConfig,
        tool_cache: ToolCache,
    ) -> Awaitable[ReplayOutput]: ...
```

## Inputs

### `TraceInput`

The original input recovered from the production trace.

| Field | Type | Notes |
|---|---|---|
| `user_message` | `str` | Plain text. Whatif unwraps `Sensitive[str]` from the adapter side before handing it to your runner. |
| `trace_id` | `str \| None` | Stable trace identity from the provider. |
| `context` | `dict[str, JsonValue] \| None` | When available, `recorded_input` contains the captured structured input. Context accepts finite JSON values. The runner decides which parts of it to use. |
| `metadata` | `dict[str, Any]` | Free-form trace metadata pulled from the source tracer. `extra="allow"` — extra fields preserved. |

### `ReplayConfig`

The proposed change to apply during replay. Only set fields differ from the original config; everything else falls back to your `build_agent()` defaults.

| Field | Type | v0.1 status |
|---|---|---|
| `system_prompt` | `str \| None` | **Supported.** Apply to your prompt assembly. |
| `model` | `str \| None` | v0.2+. Field exists; v0.1 ignores at the contract level (your runner may still consume it). |
| `overrides` | `dict[str, Any]` | v0.3+. Free-form per-tool/parameter overrides. |

`extra="forbid"` — typos fail loud.

### `ToolCache`

During replay, use the cache as the tool implementation. Each lookup consumes the next recorded invocation with the same tool name and JSON arguments.

```python
cached = tool_cache.lookup("search_docs", {"q": query})
```

Two calls with identical arguments consume two responses in recorded order. A mismatch or extra lookup fails the trace, even if the runner catches the exception. Missing provider arguments or results and unconsumed required calls also fail replay. The built-in cache broker only serves recorded results. The runner process retains its normal permissions.

| Source | Replay fixture |
|---|---|
| Phoenix | OpenInference tool spans with JSON object arguments and text or declared JSON results. Recorded start times order the calls when present. Otherwise the span provider supplies the order. |
| Datadog | Exported tool spans with JSON object arguments. The export can supply text or normalized structured results. Start timestamps order the calls when present. Otherwise the normalized span provider supplies the order. |
| Langfuse | Typed tool observations when supplied with the trace or loaded from its observation references. Tool observation detail fetches use the source API. Multiple observations require distinct recorded start times. |
| Text-only trace | Replay receives the captured message. Structured conversation and tool state require corresponding fields in the source recording. |

Structured output retains its JSON shape, including a recorded null. Reports disclose how many selected traces contain a tool transcript or structured input.

## Output

### `ReplayOutput`

The agent's final response.

| Field | Type | Notes |
|---|---|---|
| `text` | `str` | The final response. Plain text; whatifd rewraps as `Sensitive` for the report. |
| `tool_spans` | `list[dict[str, Any]]` | Per-tool spans recorded during replay. Optional but useful for "Replay validity" auditing. |
| `metadata` | `dict[str, Any]` | Free-form. `extra="allow"`. |

## Sync vs async

Sync and async runners are **not interchangeable**. Pick one for your project:

- **Sync runner** → `whatifd.replay.kernel.replay_one_trace` runs your callable in a worker with a cooperative deadline.
- **Async runner** → `whatifd.replay.kernel_async.replay_one_trace_async` awaits your callable and sends cancellation at the deadline. Close resources in your cancellation path.

Use `whatifd.deadlines.remaining_seconds()` to set I/O timeouts and stop
starting new work when the replay deadline expires. A timed-out callback
may keep running until it cooperates. The CLI ends the run as Inconclusive
and discards late results. Use a supervised `exec:` or `oci:` runner when
replay requires process teardown.

Detection happens at runner-target import time when the CLI loads `python:<module>:<attr>`. If you return a coroutine from a function declared as a sync `Runner`, the kernel treats it as a value (and likely fails the `isinstance(out, ReplayOutput)` check downstream). Match the protocol you declared.

## Cardinal alignment

- **#1 Failures-as-data:** if your runner can't replay, raise a typed exception (`CacheMissError`, your own `RunnerInputError`, etc.) — the kernel catches it and emits a structured `ReplayFailure`. **Do not** swallow exceptions yourself; the kernel needs the type to classify the failure.
- **#5 Sensitive at boundary:** the `TraceInput.user_message` you receive is plain `str` (whatifd unwraps from the adapter's `Sensitive[str]` before handing it to you). Your `ReplayOutput.text` is also plain `str` (whatifd rewraps for the report). Don't try to wrap on either side; the boundary discipline is whatifd's responsibility, not yours.
- **#7 Two-affirmation:** if your runner produces forensic content (raw user data in `metadata`, full trace context, etc.), the CLI's two-affirmation gate (`reporting.profile=forensic` + `--profile forensic`) is what authorizes the unredacted bundle. Your runner doesn't make that decision; it always emits the same shape.

## Reference Runner

[`examples/minimal_agent/replay.py`](../examples/minimal_agent/replay.py) — copy-paste starting point. The body is a deterministic stub so the example is testable without an LLM provider; replace it with your real replay logic.

## Wire-up patterns

### Programmatic (works today)

```python
from examples.minimal_agent.replay import run as my_runner
# … construct TraceSource, delta_fn that invokes my_runner + scorer,
# floor, policy, runtime, methodology, cache_summary
report = run_pipeline(trace_source, delta_fn=delta_fn, ...)
```

The Phase 9B integration suite (`tests/integration/test_real_adapters.py`) is a load-bearing reference for the closure pattern.

### CLI (Phase 10)

```bash
whatifd fork --target "python:my_agent.replay:run" \
            --source langfuse \
            --change "system_prompt=prompts/v3.txt" \
            --score "inspect_ai:faithfulness"
```

The runner-target loader resolves `python:<module>:<attr>` via `importlib` (and `exec:<argv>` via a child process — see the [exec lane](./runner-contract-exec.md)). As of v0.3.0 the `_run_fork_pipeline` dispatcher in `src/whatifd/cli.py` is fully wired end-to-end (config → source/runner/scorer → verdict → report artifacts); the witness-token thread (cardinal #7) is structural.

## The `exec:` lane (non-Python runners)

`python:<module>:<attr>` is the default and fully-supported scheme. A second
scheme, **`exec:<argv>`**, lets you implement the runner contract in *any*
language by running your replay entry point as a child process that speaks a
small line-buffered NDJSON protocol over stdin/stdout — no SDK, ~50 lines in
the guest language. The full wire contract (`whatifd-exec/1`), failure
mapping, and report/manifest additions are specified in
[`docs/runner-contract-exec.md`](./runner-contract-exec.md). The spec is
accepted; the implementation lands incrementally (tracked in the design
cascade-catalog under "exec: runner lane").
