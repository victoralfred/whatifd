# Getting started

A worked, end-to-end example that runs the whatifd pipeline and produces a `Ship` / `Don't Ship` / `Inconclusive` verdict report. Read top-to-bottom.

> **What works today (v0.3):** both the programmatic API (`whatifd.pipeline.run_pipeline`) and the **`whatifd fork` CLI** drive the full pipeline end-to-end — config load → cardinal-#7 two-affirmation → source/runner/scorer → verdict → JSON + Markdown report artifacts. The runner can be a Python callable (`python:<module>:<attr>`) or **any language** via the [`exec:` lane](./runner-contract-exec.md). The integration-test suite (`tests/integration/test_real_adapters.py`) is the load-bearing reference for the programmatic pattern below.

## Install

```bash
# From PyPI:
uv pip install whatifd whatifd-langfuse whatifd-inspect-ai

# From source (uv workspace):
git clone https://github.com/victoralfred/whatifd
cd whatifd
uv sync --locked --all-packages --all-extras --group workspace
```

## Verify an offline install

Use the [three offline CLI cases](../README.md#offline-quickstart) to see
Ship, Don't Ship, and Inconclusive in a build that includes `whatifd demo`.
The Inconclusive case supplies too few baseline pairs. The Don't Ship case
regresses the recorded answers. All three use a built-in runner and synthetic
inputs, and produce report bundles labeled as an offline demo.

The project is alpha. Use `fork` with a representative source, a compatible
runner, and a validated scorer for review evidence. A plain `source.adapter:
stub` in a fork config emits an empty snapshot for a wiring smoke test.
Experimental report comparisons and isolated OCI PR evaluation require
their documented opt-in and trusted evaluation setup.

## The shape

A whatifd run has six inputs:

1. **A `TraceSource`** — your tracer's adapter. v0.1 ships `whatifd-langfuse`. The synthetic `whatifd.adapters.stub.StubTraceSource` is in-tree for tests and out-of-tree adapter authors.
2. **A `delta_fn(RawTrace) -> float`** — the per-trace effect size. In v0.1 you build this from a `Scorer` (see [Wiring a real scorer](#wiring-a-real-scorer) below).
3. **A `TrustFloor`** — the cardinal-#2 floor. Defaults are reasonable for v0.1.
4. **A `DecisionPolicy`** — the above-floor policy thresholds.
5. **A `RunManifest`** — runtime metadata (timestamps, env fingerprint, whatifd version).
6. **A `MethodologyDisclosure` + `CacheSummary`** — required-presence fields per cardinal #10.

You hand all six to `run_pipeline`; you get a `ReportV01` back with `verdict_state ∈ {"ship", "dont_ship", "inconclusive"}`.

## Selecting CLI cohorts

```yaml
selection:
  failure_cohort: { limit: 20, filter: "tag:incident-2026-04" }
  baseline_cohort: { limit: 20 }
  seed: 42
  max_source_traces: 10000
  require_cluster_key: false
```

`fork` selects only the configured cohorts before replaying or scoring. Omit `failure_cohort` for `regression_check`. Options apply to the snapshot emitted by your trace source.

- `filter` optionally matches an exact, case-sensitive label in `RawTrace.metadata["tags"]`. Traces without a matching tag are excluded. Other expression formats are rejected at config load. Tag labels and cohort assignment are separate. A filter cannot reassign a trace to another cohort.
- The failure cohort takes the first matching units in source order. The baseline uses seeded reservoir sampling across the complete source snapshot. It chooses the same sample given the same input order and seed. Both cohorts replay in source order, up to their respective limits. Set a limit large enough to meet the trust floor if you intend to get a verdict.
- Within one source snapshot, repeated copies of the same stable trace ID count once. Conflicting replay inputs, outputs, tool records, or cohort and cluster assignments for the same ID stop the run before replay. When session IDs are present, count each eligible session once per cohort. Cohort limits operate on sessions in order of first appearance. Within each retained session, choose the eligible trace with the lowest SHA-256 rank of the canonical JSON pair `[selection.seed, trace_id]`. Later turns can replace a representative without consuming a second slot or changing reservoir draws. Reordering turns within a session preserves the representative. Changing the order in which sessions first appear can change which sessions fit a limit.
- Rates and intervals describe sampled turns in independent sessions. For last-turn or whole-session decisions, construct that outcome upstream. Choose the seed before inspecting results. Programmatic runs without selection use `runtime.selection_seed` for the within-session choice.
- Set `require_cluster_key: true` when the experiment requires grouping. Traces with and without cluster identities in the same eligible snapshot make the run Inconclusive. With the default `false` and no cluster identities at all, the report states its independent-trace assumption.
- `max_source_traces` defaults to 10,000 emitted traces. A run reads at most one extra trace to detect that the source exceeded the budget. It returns an Inconclusive report before replay if the snapshot is too large. Configure the query, time window, and any request or span limits at the source, particularly for providers that assemble spans before yielding a trace.
- Read **Cohort selection** separately for each cohort. `tag_filter_applied` indicates whether a filter was configured. Of the `distinct_traces` in that cohort after deduplication, `filtered_out` were excluded by the tag filter. The remaining `matched` traces provide `eligible_units` after session grouping. Only then does the cap apply. The label stays private. A filtered baseline can be paired with an unfiltered failure cohort, so check both scopes before interpreting a subgroup result.
- The Markdown and JSON report matched and selected counts, the selection method and the cap. `runtime.selection_seed` records the seed. Each JSON selection finding includes a SHA-256 digest of the canonical JSON array of selected IDs in replay order, so a reviewer with the source snapshot can verify membership without putting the ID list in the report.

Programmatic callers can supply `selection=SelectionConfig(...)`. With `selection` omitted, the incoming iterator supplies the eligible cohorts. Identity and cluster checks still apply.

### Source tag mappings

| Source | Where `tag:retail` looks |
| --- | --- |
| Phoenix | Root span `tags`, the `attributes.tags` column, or `tags` inside the root's `attributes` mapping |
| Datadog | Root span `tags` list |
| Langfuse | Trace tags projected into `metadata["tags"]` |
| Programmatic | A list or tuple of strings in `RawTrace.metadata["tags"]` |

For Phoenix, use a list or tuple of nonempty strings without surrounding whitespace. Order and duplicates do not matter. Child tags do not select a trace. A tagged root with missing replay content still counts toward missing outcomes. Malformed or conflicting tags stop the snapshot. See the [Phoenix mapping](../packages/whatifd-phoenix/README.md#selection-tags).

### Name the paired metric

Set `scorer.metric_id` to a public identifier such as `order_exact_match` when the callback compares candidate and original order answers against the expected answer. Use an ASCII letter followed by up to 63 letters, digits, underscores or hyphens. The identifier appears in the methodology, decision policy and endpoint labels, including the severe regression check. A metric change makes runs incompatible for experimental comparison.

When replay succeeds but scores are missing, check **Observation accounting** in the Markdown report. It groups rejected scores across cohorts and suggests fixes. Use the JSON failure records for individual reasons. Correct the scorer before collecting additional traces.

If omitted, the CLI reports `paired_delta`. The label describes the score you declare and does not validate the callback. Keep secrets, customer details and rubric text out of the identifier. The CLI scorer cache remains off, including when `scorer.cache_mode` requests caching.

## Running a PR evaluation

Keep the evaluation harness, provider configuration, and publication workflow on a protected base branch. Build the candidate image in a separate credential-free job or release process. The isolated example accepts a reviewed PR revision and an immutable worker image. Select the image that was built for that revision when dispatching the workflow. The evaluation job connects to trace and score providers. A separate job verifies the current PR head and publishes only the verdict.

Fork reports are written as owner-only files. Trace failures use run-local references, safe diagnostic labels, and per-run sensitive-access records. Keep full JSON and Markdown within the evaluation job.

Restrict the `whatifd-review` and `whatifd-doctrine` GitHub environments to protected base branches. Store the provider secrets in `whatifd-review` and the Claude reviewer key as `ANTHROPIC_API_KEY` in `whatifd-doctrine`. If upgrading from a repository with an existing `ANTHROPIC_API_KEY`, move it to the protected environment and remove the repository-level copy to keep it out of candidate workflows. The protected-base doctrine workflow publishes `whatifd/doctrine` and the
review rationale on the exact candidate SHA. Treat that status as advisory.
The `claude doctrine review` check verifies that a usable verdict was
published. Missing or invalid results fail that check, while a valid Don't
Ship recommendation is visible in the advisory status and comment. Require
human review and deterministic checks for merge decisions. Configure trusted
required workflows or equivalent repository rules where contributors can
change workflows.

## Execution deadlines

`timeouts: {}` uses the defaults below. Set only the fields you need to change.

```yaml
timeouts:
  ingest_seconds: 120
  replay_seconds: 60
  score_seconds: 30
  run_seconds: 3600
```

Ingest covers collection and selection of the snapshot. Replay and score
apply per trace. The run deadline caps those budgets and covers setup through
verdict calculation. An incomplete ingest or expired run budget produces
Inconclusive. Each process replay gets a fresh session after a timeout.
The CLI allows bounded cleanup time for runner processes and containers.

Trusted Python runners, trace sources, and scorers should set their own I/O
timeouts and use `whatifd.deadlines.remaining_seconds()` to honor the active
stage budget. The helper returns the remaining seconds, returns `None`
outside a bounded call, and raises `DeadlineExceededError` on expiry. A
trusted callback that ignores its deadline can continue until it returns.
whatifd stops scheduling work in that run and discards late results. Use the
`exec:` or `oci:` runner for supervised replay teardown.

## Evidence required for Ship

The decision uses one-sided [exact binomial bounds](https://www.itl.nist.gov/div898/software/dataplot/refman2/auxillar/exacbino.htm) with a 5% family-wise error budget split across declared endpoints. The upper bound on the baseline regression rate must meet `decision.max_baseline_regression_ratio`. For failure-rescue runs, the lower bound on the improvement rate must meet `decision.min_failure_improvement_ratio`. A separate baseline endpoint caps severe regressions at 5%, where a severe regression is a paired delta of −0.50 or lower. These rates assume representative, independent paired traces.

An otherwise passing run becomes Inconclusive when its endpoint bounds miss policy. With the default tolerances and zero baseline losses or missing scores, the severe endpoint needs at least 72 baseline pairs for `regression_check` or 80 for `failure_rescue`. Those are best-case minimums. Set the baseline selection cap accordingly. The bootstrapped median interval is descriptive. Its endpoints and the median retain enough decimal places to recover the computed values. A failure-cohort median must strictly exceed `decision.practical_delta_epsilon`. For example, 0.0504 clears 0.05. If you set `decision.max_ci_width`, the difference between the retained bounds may equal the cap. A width of 0.0104 exceeds a cap of 0.0101.

Each selected trace contributes to the denominator. A missing baseline outcome is treated as a loss in both baseline bounds, and a missing failure-cohort outcome contributes no improvement. More than 10% missing or unclassified outcomes in an endpoint cohort makes the run Inconclusive. Reports give the worst-case rates, replay and score counts, and links to the failures responsible for missing observations.

## Minimal example (programmatic, works today)

This script runs the pipeline end-to-end against the in-tree synthetic stub adapter, with a deterministic `delta_fn`. It produces a Ship verdict on this fixture and writes the JSON report.

```python
from collections.abc import Callable
from types import MappingProxyType

from whatifd.adapters.protocols import RawTrace
from whatifd.adapters.stub import StubTraceSource, StubTraceSpec
from whatifd.cache.summary import CachePolicySnapshot, CacheSummary
from whatifd.pipeline import run_pipeline
from whatifd.serialization import encode_report_v01
from whatifd.statistical import (
    BOOTSTRAP_CI_LEVEL_DECIMAL,
    BOOTSTRAP_RESAMPLES,
    BOOTSTRAP_SEED,
)
from whatifd.types.manifest import EnvironmentFingerprint, RunManifest
from whatifd.types.policy import DecisionPolicy, TrustFloor
from whatifd.types.statistical import (
    BootstrapMethodDisclosure,
    EffectSizeDisclosure,
    JudgeMethodDisclosure,
    MethodologyDisclosure,
    MultiplicityDisclosure,
)


def build_source() -> StubTraceSource:
    failures = [
        StubTraceSpec(
            trace_id=f"f-{i:02d}",
            user_message=f"failure prompt {i}",
            original_response=f"failure response {i}",
            cohort="failure",
        )
        for i in range(20)
    ]
    baselines = [
        StubTraceSpec(
            trace_id=f"b-{i:02d}",
            user_message=f"baseline prompt {i}",
            original_response=f"baseline response {i}",
            cohort="baseline",
        )
        for i in range(80)
    ]
    return StubTraceSource(specs=[*failures, *baselines])


def delta_fn(rt: RawTrace) -> float:
    """Per-trace effect size. In a real run this would invoke your
    Runner + Scorer; here it's deterministic so the example is
    reproducible without an LLM provider."""
    if rt.cohort == "failure":
        idx = int(rt.trace_id.split("-")[1])
        return 0.20 if idx < 18 else 0.0
    return 0.01


floor = TrustFloor()
policy = DecisionPolicy()
runtime = RunManifest(
    experiment_id="getting-started",
    started_at="2026-05-08T00:00:00Z",
    finished_at="2026-05-08T00:00:01Z",
    duration_ms=1000,
    whatif_version="0.1.0",
    config_hash="0" * 64,
    selection_seed=42,
    source="stub",
    target="stub",
    trust_floor=floor,
    decision_policy=policy,
    environment=EnvironmentFingerprint(python="3.13.0", platform="linux", whatif_version="0.1.0"),
)
methodology = MethodologyDisclosure(
    unit_of_analysis="paired_trace_delta",
    primary_metric="faithfulness",
    primary_endpoints=("failure.faithfulness", "baseline.faithfulness"),
    cohorts=("failure", "baseline"),
    bootstrap=BootstrapMethodDisclosure(
        method="paired_percentile_bootstrap",
        # Cardinal #10: the disclosure echoes what the pipeline
        # actually ran. Import the constants instead of duplicating
        # literals so a future change to BOOTSTRAP_SEED /
        # BOOTSTRAP_RESAMPLES / BOOTSTRAP_CI_LEVEL_DECIMAL updates
        # the disclosure automatically.
        resamples=BOOTSTRAP_RESAMPLES,
        seed=BOOTSTRAP_SEED,
        sample_unit="paired_trace_delta",
        ci_level=BOOTSTRAP_CI_LEVEL_DECIMAL,
        cluster_key=None,
        assumptions=("i.i.d. resampling across paired traces (no cluster boundaries respected)",),
        unavailable_reason=None,
    ),
    multiplicity=MultiplicityDisclosure(
        primary_endpoint_count=2,
        correction="none",
        reason="single primary metric per cohort",
    ),
    judge=JudgeMethodDisclosure(
        scorer="stub",
        scorer_version="0.1.0",
        judge_provider="stub",
        judge_model="stub-judge",
        judge_model_version=None,
        rendered_prompt_hash="0" * 16,
        rubric_hash="0" * 16,
        scorer_cache_enabled=False,
        scorer_cache_mode="off",
        scorer_cache_hits=0,
        scorer_cache_misses=0,
        reproducibility_addressed=True,
        reliability_measured=False,
        validity_measured=False,
        calibration_measured=False,
        bias_audit_measured=False,
    ),
    effect_size=EffectSizeDisclosure(
        practical_delta="0.050",
        practical_delta_source="policy",
        judge_noise_floor=None,
    ),
    per_trace_inference="descriptive_only",
    causal_claim_scope="associated_under_cached_tool_replay",
)
cache_summary = CacheSummary(
    schema_version="v1",
    key_version="v1",
    mode="off",
    storage_profile="normalized_result_only",
    storage_path=".whatifd/cache",
    hits=0,
    misses=0,
    writes=0,
    stale_hits=0,
    corrupted_entries=0,
    policy=CachePolicySnapshot(
        mode="off",
        warn_after_days=30,
        block_after_days=90,
        storage_profile="normalized_result_only",
    ),
    policy_violations=(),
    oldest_hit_age_days=None,
    models_distribution=MappingProxyType({}),
)

report = run_pipeline(
    build_source(),
    delta_fn=delta_fn,
    floor=floor,
    policy=policy,
    runtime=runtime,
    methodology=methodology,
    cache_summary=cache_summary,
)
print(f"verdict: {report.verdict_state}")
# → verdict: ship

with open("report.json", "wb") as fh:
    fh.write(encode_report_v01(report))
```

## Wiring a real scorer

In `fork`, return zero when the two response texts are identical and neither output carries tools or other evidence. A nonzero value in this case becomes `scorer_invalid_output` with reason `identical_output_delta`. The replay still counts, and the score is missing. This check also applies to small nonzero values below the practical effect threshold. Tool spans, replay metadata and extension fields can distinguish otherwise equal answers. Test your scorer with ties, known losses and reversed pairs. A numeric range check cannot validate a judge's rubric. Programmatic `delta_fn` callers must enforce their own comparisons.

Replace the deterministic `delta_fn` above with a closure over a real `Scorer`. Pattern from `tests/integration/test_real_adapters.py`:

For `fork` and for `run_pipeline`, the decision layer expects a finite paired delta in `[-1, 1]`: candidate score minus original score on the same `[0, 1]` scale. A custom scorer should compare the two outputs under the same rubric or subtract their normalized scores. A standalone candidate score has different semantics. A scorer adapter must return the input `ScoreCase.trace_id` in its
`JudgeResult`. Invalid scores and results for a different trace become
`scorer_invalid_output` records. Only accepted scores contribute to the
judge identity reported for the decision.

```python
from whatifd.contract import ReplayOutput, ScoreCase, TraceInput, TraceOutput
from whatifd_inspect_ai import InspectAIScorer

scorer = InspectAIScorer(
    score_fn=my_inspect_scorer,  # see whatifd-inspect-ai README
    judge_provider="anthropic",
    judge_model_id="claude-opus-4-7",
    rubric_id="faithfulness-v1",
    rubric_text="Compare faithfulness on the same 0–1 scale; return candidate minus original.",
)


def delta_fn(rt: RawTrace) -> float:
    case = ScoreCase(
        trace_id=rt.trace_id,
        cohort=rt.cohort,
        input=TraceInput(user_message=rt.user_message.unwrap(reason="feed scorer")),
        original_output=TraceOutput(text=rt.original_response.unwrap(reason="feed scorer")),
        replayed_output=ReplayOutput(text=run_my_replay(rt)),
    )
    result = scorer.score(case)
    if result.score is None:
        # Cardinal #1: structural failure surfaces as a typed
        # FailureRecord in the report instead of crashing the run.
        raise RuntimeError("scorer returned None; see JudgeResult.rationale")
    return result.score
```

The same pattern works with `whatifd_langfuse.LangfuseTraceSource` instead of the stub: hand it a Langfuse `api` client (see [whatifd-langfuse README](../packages/whatifd-langfuse/README.md)).

## Report bundles and offline verification

Each `whatifd fork` run publishes a unique directory containing `report.json`,
`report.md`, and `manifest.json`. The default parent is `reports/`. If you
set an explicit output path, the bundle is created under that path's parent
and the requested report is copied to the exact path. When both paths are
given, the JSON path sets the bundle parent. Use the complete bundle to keep
the Markdown manifest link intact.

`--print-paths` includes the validated `bundle_dir` and the selected report
paths. `whatifd verify-bundle <bundle-directory>` checks the report schema and
the manifest's file digests. The digests detect file changes. Treat the
unsigned manifest as trusted only when it comes from your evaluation job.

To retain per-trace decision inputs, set the forensic reporting profile and
acknowledgment in the config, then pass `--profile forensic`. Keep that
bundle private. Verification reconstructs the cohort counts, threshold
tests, and verdict from run-local observations without calling the source,
runner, or scorer. The evidence contains numeric paired deltas and failure
codes. Source records, prompts, judge rationales, and raw trace IDs stay
out of the bundle. This verifies the decision given the recorded outcomes.
Provider completeness, original payloads, and full executable environments
require separate provenance.

The report records the model identity returned by the scorer, the
configured rubric fingerprint when available, and the effective cache
mode. Persistent scorer caching is currently off in `fork`. Explicit
requests for another cache mode appear in the report's limitations.

## Resource budgets

The built-in span adapters bound ingestion before grouping. The default
limits are `source.max_spans: 50000` and `source.max_span_bytes: 67108864`.
Datadog also limits each HTTP response page to 8 MiB before decoding.
Set a narrow provider query window. Phoenix callbacks and other SDK-backed
sources still own the memory they allocate before yielding a record.

Selection streams records into cohort samples and accepts up to
`selection.max_source_traces: 10000`,
`selection.max_source_bytes: 67108864` across the snapshot, and
`selection.max_trace_bytes: 2097152` per record. The per-record byte
budget also applies after a replay or score callback returns. These byte
budgets account for payload and per-node overhead. They are separate from
process memory and should be set with headroom for the provider SDK and
Python runtime. An exhausted budget returns Inconclusive.

Replay and scoring are serial by default. With a thread-safe `python:`
runner and scorer, set `execution.workers` between 1 and 16. Set
`execution.replays_per_second` and `execution.scores_per_second` to match
each provider's request budget, accounting for how many provider calls each
callback makes. Rates apply to callback admissions across one run. Process
runners use one worker. A terminal failure stops admissions while active
callbacks remain subject to their own deadlines. A Python callback that
ignores cancellation can still run until it returns.

`execution.max_failure_records` caps trace failures retained for a complete
verdict. The default is 10,000. Exceeding it publishes one run-level
failure with no partial cohort decision. The bundle manifest records
per-stage starts, completions, peak concurrency, cumulative elapsed
microseconds, and counted source payloads. The persistent scorer-cache
storage API supports local filesystems and rejects recognized shared mounts.

## Comparing reports

`whatifd diff PREVIOUS.json CURRENT.json` shows structural changes between
schema-valid v0.1 or v0.2 reports. `whatifd report-migrate REPORT.json`
validates the input and writes a validated v0.2 report. Both commands bound
individual input files to 64 MiB and exit 2 on invalid input.

For repeat experiments, set `WHATIFD_COMPARISON_KEY` to the same private
32-byte hex-encoded key in both trusted evaluation jobs. Then run
`whatifd diff --experiment PREVIOUS_BUNDLE CURRENT_BUNDLE`. It verifies bundle
integrity, the ordered source snapshot and selection settings, and compatible
scorer build, judge identity, policy, trust floor, and methodology. Each
bundle needs a complete run and an identified judge. Live judge comparisons
also require a pinned model version. Keep keys scoped to one project and use
a stable, complete source export. The fingerprint covers the recorded replay
inputs and the scorer entry point and configuration. Pin transitive code,
provider behavior, and judge request inputs separately for reproducibility.

## Reading the verdict

`report.verdict_state` is a closed string literal:

| Verdict | Exit code | Meaning |
|---|---|---|
| `"ship"` | 0 | Floor passed; no above-floor `blocks_ship` finding. |
| `"dont_ship"` | 1 | Floor passed; at least one above-floor guard blocks. |
| `"inconclusive"` | 2 | Floor failed (cardinal #2 — overrides policy) OR setup failure. |

Render the full report:

```python
from whatifd.render.markdown import render_full_report

print(render_full_report(report))
```

The five-section structure (header → cohort table → findings → cache + methodology → run manifest) is what the seven committed walkthroughs in `docs/walkthroughs/` show.

## What's next

- **[Runner contract](./runner-contract.md)** — the protocol your replay code implements
- **[`exec:` runner lane](./runner-contract-exec.md)** — implement the runner in any language over stdio; validate it with `whatifd exec-check "exec:<argv>"`
- **[Concepts](./concepts.md)** — the doctrine: defensible verdicts, non-claims, trust floor vs decision policy
- **[Walkthroughs](./walkthroughs/)** — seven rendered examples (Ship, Don't Ship, Inconclusive)
- **[`examples/minimal_agent/`](../examples/minimal_agent/)** (Python) and **[`examples/exec_agent_node/`](../examples/exec_agent_node/)** (Node, via `exec:`) — copy-paste reference runners

## Stub adapters: what they do (and don't)

Two CLI-friendly placeholders ship with whatifd core for credentialless smokes:

- **`source.adapter: "stub"`** — `whatifd.adapters.factory.build_trace_source` returns `StubTraceSource(specs=[])`. **Empty by design** — the factory's job is dispatch, not fixture provisioning. Tests/users that need traces construct `StubTraceSource(specs=[...])` directly. A `whatifd fork` smoke run with the empty stub source produces a Floor-failure Inconclusive verdict (cardinal #2: no data → not Ship), not a crash.
- **`scorer.adapter: "stub"`** lets you exercise replay without a judge. Every completed replay remains in the denominator and records `scorer_invalid_output`. With no valid scores, `whatifd fork` returns Inconclusive (exit 2), even with a populated source. A CI gate requiring Ship stays closed.

For release decisions, configure `scorer.adapter: inspect_ai` and return a numeric candidate-minus-original delta for each pair. To explore example verdicts offline, run `whatifd demo ship`. Programmatic tests can provide explicit fixture values with `StubScorer(score_fn=...)`.

## Known limitations (v0.3.0)

- *(Resolved)* The `whatifd fork` CLI is fully wired end-to-end as of v0.3.0 — config → verdict → report artifacts. The programmatic API above remains useful for embedding the pipeline directly.
- ~~CI bounds are empirical 5th/95th percentiles, not stratified bootstrap.~~ **Resolved in v0.2 (Phase E.2):** CI bounds use real paired-percentile bootstrap (`bootstrap.method = "paired_percentile_bootstrap"`, `resamples = 2000`). Cluster-paired bootstrap is the v0.3 surface.
- Cache `verify` does structural checks but not cryptographic content-hash. Deferred to v0.2.

See [`phases.md` § "Implementation gaps"](../.claude/skills/whatifd-design/references/phases.md) for the full list and closure paths.
