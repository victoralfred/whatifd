# whatifd-inspect-ai

Inspect AI `Scorer` adapter for [whatifd](https://github.com/victoralfred/whatifd). Phase 4B.2 of the v0.1 plan.

## Install

```bash
pip install whatifd-inspect-ai
```

Pulls `whatifd` and `inspect-ai>=0.3.216,<0.4` (industry-standard library pinning: lower bound + minor-version cap, since Inspect AI is pre-1.0 and ships breaking changes within minor bumps).

## Usage

When using this adapter with `whatifd fork`, return a `Score` whose `value` is the candidate-minus-original delta on a common `[0, 1]` rubric. Return a finite `int` or `float` in `[-1, 1]`. Booleans and numeric strings count as invalid scores. Use both outputs to compute the delta.

In the CLI config, set `scorer.metric_id` to a public identifier such as `order_exact_match` to label the methodology and endpoints. The default `paired_delta` makes no claim about what the callback measures. `rubric_id` identifies the rubric separately.

```python
from inspect_ai.scorer import Score, Target
from inspect_ai.solver import TaskState
from whatifd_inspect_ai import InspectAIScorer
from whatifd.contract import ScoreCase


def score_fn(case: ScoreCase) -> Score:
    """Wire the user's Inspect AI scorer into the (ScoreCase) -> Score
    callable shape this adapter expects. Typical pattern: build a
    TaskState from the case, run the Inspect AI scorer, return Score."""
    state = TaskState(
        model="anthropic/claude-opus-4-7",
        sample_id=case.trace_id,
        epoch=0,
        input=case.input.user_message,
        messages=[],
        output=...,  # ModelOutput from case.replayed_output.text
    )
    target = Target(case.original_output.text)
    return my_paired_inspect_scorer(state, target)  # Score(value=candidate_score - original_score)


scorer = InspectAIScorer(
    score_fn=score_fn,
    judge_provider="anthropic",
    judge_model_id="claude-opus-4-7",
    rubric_id="faithfulness-v1",
    rubric_text="Compare faithfulness on the same 0–1 scale; return candidate minus original.",
    scoring_parameters={"temperature": 0.0, "max_tokens": 256},
)

# Plug into the whatifd pipeline alongside a TraceSource.
```

## Cardinal alignment

- **#5 Sensitive at the boundary:** `JudgeResult.rationale` is wrapped at `_project_score`. Inspect AI's `Score.explanation` carries free text from the judge model; it MUST be wrapped before any whatifd-core code sees it.
- **#1 failures-as-data:** when the wrapped `score_fn` returns `None` or raises, the adapter surfaces a `JudgeResult(score=None)` with structured rationale. The pipeline converts that into a `FailureRecord`. A non-numeric `Score.value` (e.g., a categorical label) projects to `score=None` instead of crashing on `float()`.
- **#10 statistical claims:** the adapter is metric-agnostic — that's the user's responsibility when defining the Inspect AI scorer. Methodology (judge model, rubric hash, scoring parameters) flows through `cache_key_components`.

## Why no recorded-smoke test in this package

Unlike Langfuse (which has a hosted ingestion API replayed via `pytest-recording` cassettes), Inspect AI is a **local evaluation framework** — its scorers run in-process against a model provider (Anthropic / OpenAI / etc.). There is no "Inspect AI host" to record HTTP cassettes against. The real-network surface is the **model provider behind Inspect**, which Phase 9B's real-adapter smoke covers via the integration suite. This package ships **mocked-only conformance**; cardinal #5 still applies (Sensitive[str] at the boundary), and the conformance harness pins it.

## Contributor setup

This package lives in the parent whatifd monorepo as a uv workspace member. From the repo root:

```bash
uv sync --all-extras --dev --group workspace
```

The `--group workspace` flag pulls the in-tree `whatifd-inspect-ai` editable install via PEP 735 dependency groups (uv-native). Without it, `uv sync --all-extras --dev` installs the rest of the dev environment but leaves this package out, and `pytest packages/whatifd-inspect-ai/tests/` fails with `ModuleNotFoundError: whatifd_inspect_ai`.

**Plain `pip install ".[dev]"` will NOT work** for the workspace package — pip ignores PEP 735 groups (deliberate; the workspace dep can't be resolved from PyPI because it isn't published yet). Use `uv` for development setup; pip-only consumers install the published `whatifd-inspect-ai` from PyPI once it lands.

## Stability

Pre-1.0; the adapter follows whatifd's v0.1 stability contract. The Inspect AI minor-version cap (`<0.4`) reserves the next minor for a coordinated migration if Inspect AI changes the `Scorer` / `Score` shape.
