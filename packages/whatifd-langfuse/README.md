# whatifd-langfuse

Langfuse `TraceSource` adapter for [whatifd](https://github.com/victoralfred/whatifd). Phase 4B.1 of the v0.1 plan.

## Install

```bash
pip install whatifd-langfuse
```

Supports Python SDK `langfuse>=4.18,<6` and the [Observations v2 API](https://langfuse.com/docs/api-and-data-platform/features/public-api#observations-api-v2) on Langfuse Cloud and compatible self-hosted servers.

## Usage

```python
import os
from datetime import datetime
from langfuse.api import LangfuseAPI
from whatifd_langfuse import LangfuseTraceSource

api = LangfuseAPI(
    base_url=os.environ["LANGFUSE_HOST"],
    username=os.environ["LANGFUSE_PUBLIC_KEY"],
    password=os.environ["LANGFUSE_SECRET_KEY"],
)

source = LangfuseTraceSource(
    api=api,
    cohort_classifier=lambda trace: "failure" if "failure" in (trace.tags or []) else "baseline",
    from_start_time=datetime.fromisoformat("2026-12-18T00:00:00+00:00"),
    to_start_time=datetime.fromisoformat("2026-12-19T00:00:00+00:00"),
    page_limit=50,
    max_traces=200,
)

for raw in source.iter_traces():
    print(raw.trace_id, raw.cohort)
```

The default window is the 24 hours before the run. `whatifd fork` accepts timezone-aware `source.langfuse_from` and `source.langfuse_to` to make the window explicit. The start is inclusive and the end is exclusive.

The adapter follows the cursor through the window before yielding any traces. That lets it collect child observations even when they arrive on later pages. It reads at most 50,000 observations by default and rejects a snapshot that exceeds the cap. `max_traces` limits the number of assembled traces emitted. Use a narrower window to reduce fetch volume. Programmatic `list_kwargs` supports `trace_id`, `user_id`, `session_id`, `environment`, and `expand_metadata`. Trace-wide filters retain child observations.

The root's input, output, and provider user and session identifiers are wrapped as `Sensitive[str]` in the Observations v2 classifier view. Trace tags drive cohort assignment and `sessionId` supplies the cluster key. Langfuse can explicitly mark an observation as the logical root even when its physical parent lives outside the export. Every other observation in the trace must connect to that root. A missing or ambiguous root, missing root input/output, or trace extending past the query window marks the trace unusable. Failed snapshot reads produce Inconclusive reports with a safe provider diagnostic and guidance before replay starts.

For older self-hosted servers that still expose the legacy trace endpoints, Python callers can set `legacy=True` with SDK v4. The CLI and current SDK clients use Observations v2 by default.

## Testing

`tests/test_observations_v2.py` exercises the installed Langfuse SDK with synthetic HTTP responses. The legacy cassette in `tests/test_recorded_smoke.py` covers the older endpoint separately.

For the opt-in read-only smoke test, set `WHATIFD_TEST_LANGFUSE_HOST`, `WHATIFD_TEST_LANGFUSE_PUBLIC_KEY`, `WHATIFD_TEST_LANGFUSE_SECRET_KEY`, `WHATIFD_TEST_LANGFUSE_TRACE_ID`, `WHATIFD_TEST_LANGFUSE_FROM`, and `WHATIFD_TEST_LANGFUSE_TO` for a known fixture trace in a dedicated project. Then run `uv run pytest packages/whatifd-langfuse/tests/test_observations_v2.py -k dedicated`.

## Contributor setup

This package lives in the parent whatifd monorepo as a uv workspace member. From the repo root:

```bash
uv sync --all-extras --dev --group workspace
```

The `--group workspace` flag pulls the in-tree `whatifd-langfuse` editable install via PEP 735 dependency groups (uv-native). Without it, `uv sync --all-extras --dev` installs the rest of the dev environment but leaves this package out, and `pytest packages/whatifd-langfuse/tests/` fails with `ModuleNotFoundError: whatifd_langfuse`.

**Plain `pip install ".[dev]"` will NOT work** for the workspace package — pip ignores PEP 735 groups (that's deliberate; the workspace dep can't be resolved from PyPI because it isn't published yet). Use `uv` for development setup; pip-only consumers install the published `whatifd-langfuse` from PyPI once it lands.

## Stability

The adapter follows whatifd's pre-1.0 stability contract.
