# whatifd

[![CI](https://github.com/victoralfred/whatifd/actions/workflows/ci.yml/badge.svg)](https://github.com/victoralfred/whatifd/actions/workflows/ci.yml)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Python 3.11.5+](https://img.shields.io/badge/python-3.11.5%2B-blue.svg)](https://www.python.org/downloads/)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)

> **whatifd's product is the verdict's defensibility.** Fork production traces, replay with a proposed change, score the diff — and ship a Ship / Don't Ship / Inconclusive verdict a reviewer can read, follow the reasoning, and either trust or know exactly which assumption to challenge.

![whatifd workflow](./what_if_archi.png)

When you change a prompt, model, or tool in an LLM system, you don't actually know whether it improves behavior — you guess, with a handful of cherry-picked traces and inconsistent evaluation. Every step in the workflow has a tool: Langfuse for traces, Inspect AI for scoring, GitHub for PRs. **The experiment doesn't.**

**whatifd** is the experiment runner. Fork production traces (failed cases plus a representative baseline), replay them with your proposed change (original tool outputs cached so side effects don't re-fire), score with the judge of your choice, and produce a Markdown + JSON verdict report you can attach to the PR. You stop shipping changes that fix one failure while silently regressing ten others. You go from *"this feels better"* to *"this improved 14/20, regressed 3 — here's exactly where, and here's the evidence I'd defend in review."*

**Stop shipping LLM changes on gut feel.**

---

![whatifd on one page](./experiment_runner_overview.png)

## Current release

**v0.3.1 is complete.** The Python packages and both CI integrations are available.

| Channel | Release | Use |
| --- | --- | --- |
| Python | [PyPI v0.3.1](https://pypi.org/project/whatifd/0.3.1/) | `pip install whatifd==0.3.1` |
| GitHub Actions | [GitHub Marketplace](https://github.com/marketplace/actions/whatifd-fork) | `victoralfred/whatifd-action@v0.3.1` |
| GitLab CI | [GitLab CI/CD Catalog](https://gitlab.com/explore/catalog/victoralfred32/whatifd-gitlab) | `$CI_SERVER_FQDN/victoralfred32/whatifd-gitlab/whatifd-fork@v0.3.1` |

Both published CI integrations passed consumer smoke tests with synthetic
traces. Ship passed the gate, Don’t Ship failed it, and each integration
posted the corresponding verdict on the pull or merge request.

See the [release notes](https://github.com/victoralfred/whatifd/releases/tag/v0.3.1)
and the [milestone roadmap](./DESIGN.md#milestones-m10-to-m12).

## Install

whatifd is alpha software. Validate your source data, scorer, and release
policy before requiring an experiment verdict in CI. The offline demo
illustrates verdict mechanics on synthetic data.

```bash
# Core + the adapters you use (each is an optional package):
uv pip install whatifd whatifd-langfuse whatifd-inspect-ai whatifd-phoenix whatifd-datadog

# From source (uv workspace) — includes every adapter:
git clone https://github.com/victoralfred/whatifd
cd whatifd
uv sync --locked --all-packages --all-extras --group workspace
```

## Quickstart (programmatic)

The library API is the load-bearing surface. The snippet below is **shape-only** — it omits `RunManifest`, `MethodologyDisclosure`, and `CacheSummary` construction plus the actual `run_pipeline(...)` call to keep the README focused. The full runnable end-to-end example lives at [`docs/getting-started.md`](./docs/getting-started.md). Minimal shape:

```python
from whatifd.adapters.stub import StubTraceSource, StubTraceSpec
from whatifd.adapters.factory import build_scorer
from whatifd.cli_pipeline import build_delta_fn
from whatifd.config import ChangeConfig, ScorerConfig
from whatifd.pipeline import run_pipeline
from whatifd.runner_loader import load_runner

# Your runner satisfies the contract Protocol — see docs/runner-contract.md
loaded_runner = load_runner("python:my_agent.replay:run")

scorer = build_scorer(ScorerConfig(adapter="stub"))  # or wire a real Inspect AI scorer

trace_source = StubTraceSource(
    specs=[
        StubTraceSpec(
            trace_id="f-1", user_message="...", original_response="...", cohort="failure"
        ),
        # ...
    ]
)

delta_fn = build_delta_fn(
    loaded_runner=loaded_runner,
    scorer=scorer,
    change=ChangeConfig(system_prompt="new prompt"),
    replay_timeout_seconds=60.0,
)

# Construct floor / policy / runtime / methodology / cache_summary,
# then call run_pipeline → ReportV01.
# Full worked example: docs/getting-started.md.
```

## Offline quickstart

Use a build from this checkout or a release that includes `whatifd demo`.
From the checkout, prefix each command with `uv run --locked`. From an
installed wheel, run the commands in an empty directory.

| Command | Verdict | Exit |
| --- | --- | --- |
| `whatifd demo ship` | Ship | 0 |
| `whatifd demo dont-ship` | Don't Ship | 1 |
| `whatifd demo inconclusive` | Inconclusive | 2 |

Each case replays synthetic traces, scores with exact matching, and emits a
verified Markdown and JSON bundle under `reports/`. Run the cases independently
if your shell stops on nonzero exits. No provider credentials are needed.
For a real experiment, use `whatifd fork --config whatifd.config.yaml` with
a configured trace source, runner, and scorer.

Real Langfuse traces require `LANGFUSE_HOST` (or `LANGFUSE_BASE_URL`) + `LANGFUSE_PUBLIC_KEY` + `LANGFUSE_SECRET_KEY` in the environment. Real Inspect AI scoring is reachable from YAML via `scorer.score_fn: python:<module>:<attr>`.

Before replay, `fork` applies each cohort’s limit and any exact `tag:<label>` filter. Set the time window at the source. See [cohort selection and score inputs](./docs/getting-started.md#selecting-cli-cohorts) for the sampling, source scan budget, and scorer contract.

## How it composes

`whatifd` doesn't replace your tracer or your eval framework — it composes them into an experiment.

- **Tracers (reads from)**: Langfuse, Arize Phoenix / OpenInference, and Datadog LLM Observability (each a small read-only adapter package). LangSmith / OpenTelemetry GenAI are candidates for future adapters.
- **Scorers (wraps)**: Inspect AI (real adapter shipped); pluggable via the scorer registry.
- **Your agent (calls back into)**: a Python callable via `python:<module>:<attr>`, **or any language** via the [`exec:` runner lane](./docs/runner-contract-exec.md) — your replay entry point as a child process speaking a small NDJSON protocol over stdio (no SDK). Both satisfy the [runner contract](./docs/runner-contract.md); validate a runner with `whatifd exec-check`.
- **Downstream of `whatifd`'s decisions**: your CI gates on the exit code — a `whatifd-fork` GitHub Action (`.github/actions/whatifd-fork/`) and a GitLab CI/CD component (`integrations/gitlab/`) surface the verified verdict in CI and can post it on the review. Also composes with SLO platforms (Nobl9, Sloth, Honeycomb) and incident tooling.

## What `whatifd` is not

- Not a tracer (use Langfuse / Phoenix / LangSmith / OpenTelemetry GenAI).
- Not an offline eval harness (use Inspect AI / Promptfoo; whatifd wraps them).
- Not an SLO platform (use Nobl9 / Sloth / Honeycomb downstream of whatifd's decisions).
- Not an agent runtime — the runner contract is the boundary.
- Not a UI or dashboard.
- Not a substitute for production monitoring; not a benchmark suite; not a load test; not a causal estimator beyond replay association; not a judge-quality validator (see [docs/concepts.md](./docs/concepts.md)).

## Documentation

- **[`docs/concepts.md`](./docs/concepts.md)** — the conceptual model: defensible verdicts, non-claims, trust floor vs decision policy, failure-as-data, evidence and audit bundle
- **[`docs/getting-started.md`](./docs/getting-started.md)** — worked end-to-end example
- **[`docs/runner-contract.md`](./docs/runner-contract.md)** — the user-facing extension point reference
- **[`docs/schema/v0.1.md`](./docs/schema/v0.1.md)** — `ReportV01` consumer compatibility guide
- **[`docs/walkthroughs/`](./docs/walkthroughs/)** — seven rendered scenarios as reference (Ship, Don't Ship, Inconclusive)
- **[`examples/minimal_agent/`](./examples/minimal_agent/)** — copy-paste reference Runner

## Design

The full design — problem framing, prior art, runner contract, report shape, eval target, milestones, risks — lives in [DESIGN.md](./DESIGN.md). The doctrine and cardinal rules are in [`.claude/skills/whatifd-design/SKILL.md`](./.claude/skills/whatifd-design/SKILL.md).

## Contributing

Alpha. Issues, design discussion, and pull requests welcome. The design doctrine and cardinal rules (in [`.claude/skills/whatifd-design/SKILL.md`](./.claude/skills/whatifd-design/SKILL.md)) are load-bearing — read them before proposing changes to the trust floor, schema, or verdict logic.

## License

Apache 2.0. See [LICENSE](./LICENSE).
