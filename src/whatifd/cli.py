"""`whatifd` CLI entry point.

Phase 8.2 of the v0.1 implementation plan. Typer-based command
surface:

  - `whatifd fork [--config PATH] [--profile {default|review|minimal|forensic}]`
    — main entrypoint. Loads config, runs two-affirmation,
    threads `TwoAffirmationProof` to the (Phase 4 / Phase 9)
    adapter pipeline. v0.1 8.2 ships the CLI SHELL — argument
    parsing, config load, two-affirmation, exit-code dispatch.
    The actual fork execution is gated on Phase 4 adapter
    integration; missing adapter → exit 2 with a clear setup
    message, NOT a silent fallback.
  - `whatifd report-migrate <report.json>` — v0.1.x no-op (no
    schema breaks within v0.1.x); real migration logic when v0.2
    ships
  - `whatifd cache rebuild|unlock|verify` — full Phase 8.3 implementations
  - `whatifd diff <prev.json> <new.json>` — full Phase 8.4 diff renderer

## Exit codes

| Code | Meaning |
|---|---|
| `0` | Ship verdict |
| `1` | Don't Ship verdict |
| `2` | Inconclusive verdict, setup failure, floor violation, OR config error |

Floor violations ALWAYS produce exit 2 regardless of policy
(cardinal #2). Setup failures (missing config, validation
errors, missing forensic affirmation) also produce exit 2
because they prevent producing a verdict at all.

## Two-affirmation invocation point

`assert_two_affirmation` is called IMMEDIATELY after
`load_config` returns and BEFORE any forensic-path code runs.
The returned `TwoAffirmationProof` is threaded to downstream
code that consumes the redaction profile (Phase 8.5+ /
Phase 4 adapter). Cascade-catalog entry "CLI must enforce
two-affirmation before forensic-path code" tracks this.

## Why a thin CLI shell now

The downstream pipeline (replay → score → decision → render)
still has open dependencies on Phase 4 (adapters) and Phase 9
(integration). Shipping the CLI shell now gets the CLI surface,
exit-code semantics, and config-load flow in place; the missing
adapter integration surfaces as a typed exit-2 setup failure,
NOT as a runtime crash that bypasses cardinal #1.
"""

from __future__ import annotations

import contextlib
from dataclasses import replace
from pathlib import Path
from typing import Annotated

import typer
from pydantic import ValidationError

from whatifd.cache import DEFAULT_CACHE_ROOT
from whatifd.cache.recovery import rebuild, unlock, verify
from whatifd.config import (
    ConfigFileError,
    ForensicAffirmationError,
    TwoAffirmationProof,
    WhatifConfig,
    assert_two_affirmation,
    format_validation_errors,
    load_config,
)
from whatifd.demo import DemoScenario
from whatifd.diff import (
    DiffError,
    compute_diff,
    load_report,
    render_diff_markdown,
)
from whatifd.statistical import (
    BOOTSTRAP_CI_LEVEL_DECIMAL,
    BOOTSTRAP_RESAMPLES,
    BOOTSTRAP_SEED,
    decision_decimal,
)

# Default config-file path. Operators override via `--config`.
_DEFAULT_CONFIG_PATH = Path("whatifd.config.yaml")

# Default cache root is imported from the package's single source
# of truth (`whatifd.cache.DEFAULT_CACHE_ROOT`) so a future change
# in the storage-layer canonical path propagates here automatically.

# Exit codes per the cardinal-#2 / phase-8 contract.
#
# Semantics:
#   0 - command succeeded. For `whatifd fork` specifically, 0
#       means a Ship verdict (the alias `EXIT_SHIP` documents
#       that meaning at the call site). For commands that do not
#       produce a verdict (`report-migrate` no-op, future
#       `cache verify` clean-pass), 0 means "command did its
#       job"; use the `EXIT_SUCCESS` alias for clarity.
#   1 - Don't Ship verdict (fork only).
#   2 - Inconclusive verdict / setup failure / floor violation.
#       Floor violations always produce 2 regardless of policy.
EXIT_SUCCESS = 0
EXIT_SHIP = 0  # alias: fork-specific semantic name for exit 0
EXIT_DONT_SHIP = 1
EXIT_INCONCLUSIVE_OR_SETUP_FAILURE = 2

app = typer.Typer(
    name="whatifd",
    help=(
        "whatifd: trust-first experiment runner for LLM behavior changes. "
        "Fork production traces, replay with a proposed change, score the "
        "diff, emit a defensible Ship / Don't Ship / Inconclusive verdict."
    ),
    no_args_is_help=True,
    add_completion=False,
)


# ---------------------------------------------------------------------------
# `whatifd fork` — main entry
# ---------------------------------------------------------------------------


@app.command()
def fork(
    config: Annotated[
        Path,
        typer.Option(
            "--config",
            "-c",
            help="Path to the whatifd config file (.yaml/.yml/.json).",
        ),
    ] = _DEFAULT_CONFIG_PATH,
    profile: Annotated[
        str | None,
        typer.Option(
            "--profile",
            "-p",
            help=(
                "Reporting profile override; must match the config's "
                "reporting.profile. `forensic` requires the "
                "forensic_acknowledgment block per cardinal #7."
            ),
        ),
    ] = None,
    output_json: Annotated[
        Path | None,
        typer.Option(
            "--output-json",
            help=(
                "Also write the verified JSON report to this exact path. "
                "Parent directories are created."
            ),
        ),
    ] = None,
    output_md: Annotated[
        Path | None,
        typer.Option(
            "--output-md",
            help=("Also write the verified Markdown report to this exact path."),
        ),
    ] = None,
    print_paths: Annotated[
        bool,
        typer.Option(
            "--print-paths",
            help=(
                "After writing, emit ONLY a JSON object "
                "{bundle_dir, report_json, report_md, verdict} to stdout (the verdict "
                "still drives the exit code). Lets CI capture the written "
                "paths + verdict without parsing the human summary."
            ),
        ),
    ] = False,
    require_isolated_runner: Annotated[
        bool,
        typer.Option(help="Require a network-disabled OCI runner loaded by immutable image ID."),
    ] = False,
) -> None:
    """Fork production traces, replay with the proposed change, emit
    a verdict. Exit code 0 = Ship, 1 = Don't Ship, 2 = Inconclusive
    or setup failure.
    """
    try:
        cfg = load_config(config)
    except ConfigFileError as exc:
        typer.echo(f"whatifd: config error: {exc}", err=True)
        raise typer.Exit(code=EXIT_INCONCLUSIVE_OR_SETUP_FAILURE) from exc
    except ValidationError as exc:
        typer.echo(format_validation_errors(exc), err=True)
        raise typer.Exit(code=EXIT_INCONCLUSIVE_OR_SETUP_FAILURE) from exc

    # TODO(cardinal #7): the cascade-catalog entry "CLI must enforce
    # two-affirmation before forensic-path code" pins this call as
    # the load-bearing site. The witness-token threading downstream
    # is Phase 4 / Phase 9 work.
    try:
        proof = assert_two_affirmation(cfg, cli_profile=profile)
    except ForensicAffirmationError as exc:
        typer.echo(f"whatifd: {exc}", err=True)
        raise typer.Exit(code=EXIT_INCONCLUSIVE_OR_SETUP_FAILURE) from exc

    # Phase 8.2 dispatches into _run_fork_pipeline, which holds
    # the typed-proof contract: callers MUST pass a
    # TwoAffirmationProof. The compiler now rejects any future
    # refactor that bypasses the witness — the threading is
    # structural, not by comment convention.
    exit_code = _run_fork_pipeline(
        cfg,
        proof,
        output_json=output_json,
        output_md=output_md,
        print_paths=print_paths,
        require_isolated_runner=require_isolated_runner,
    )
    raise typer.Exit(code=exit_code)


@app.command()
def demo(
    scenario: Annotated[DemoScenario, typer.Argument(help="Synthetic verdict to demonstrate.")],
    print_paths: Annotated[
        bool, typer.Option(help="Print the generated bundle paths as JSON.")
    ] = False,
) -> None:
    """Run an offline synthetic demo. Exit 0 for Ship, 1 for Don't Ship, or 2 for Inconclusive."""
    cfg = WhatifConfig.model_validate(
        {
            "source": {"adapter": "stub"},
            "target": {"runner": "python:whatifd.demo:replay"},
            "selection": {"baseline_cohort": {"limit": 80}},
            "change": {"system_prompt": scenario.value},
            "scorer": {"adapter": "stub", "metric_id": "exact_match"},
            "experiment_shape": "regression_check",
            "decision": {},
            "reporting": {},
            "timeouts": {},
        }
    )
    proof = assert_two_affirmation(cfg, cli_profile=None)
    typer.echo("whatifd: offline demonstration using synthetic traces and scores.", err=True)
    raise typer.Exit(
        code=_run_fork_pipeline(cfg, proof, demo_scenario=scenario, print_paths=print_paths)
    )


def _compute_config_hash(cfg: WhatifConfig) -> str:
    """Compute a deterministic sha256 over the validated config.

    The `RunManifest.config_hash` field is `x-deterministic: true`
    in the schema. Returning a real hash here means determinism
    tests (Phase 9A.3) can pin reproducibility across runs that
    share a config — and consumers reading the report can
    distinguish "same config" from "different config" without
    being misled by a placeholder zero.

    Uses the project's canonical JSON encoder so the hash matches
    `whatifd.cache.keying`'s discipline: sorted keys, no
    whitespace, deterministic float formatting.
    """
    import hashlib

    from whatifd.serialization import canonical_json_bytes

    payload = cfg.model_dump(mode="json")
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def _close_runner(runner: object) -> None:
    """Close supervised runners and surface unconfirmed teardown."""
    from whatifd.exec_runner import ExecRunner
    from whatifd.isolated_runner import IsolatedRunner

    if isinstance(runner, (ExecRunner, IsolatedRunner)):
        runner.close()
        return
    close = getattr(runner, "close", None)
    if callable(close):
        with contextlib.suppress(Exception):
            close()


def _run_fork_pipeline(
    cfg: WhatifConfig,
    proof: TwoAffirmationProof,
    *,
    output_json: Path | None = None,
    output_md: Path | None = None,
    print_paths: bool = False,
    require_isolated_runner: bool = False,
    demo_scenario: DemoScenario | None = None,
) -> int:
    """Evaluate the resolved run and publish a validated report bundle."""
    if not isinstance(proof, TwoAffirmationProof):
        raise TypeError(
            "_run_fork_pipeline must receive a TwoAffirmationProof "
            "from assert_two_affirmation; bypassing the witness "
            "violates cardinal #7."
        )
    import datetime
    import platform
    import sys
    from time import monotonic

    from whatifd import __version__ as _whatif_version
    from whatifd.adapters import AdapterFactoryError, build_scorer, build_trace_source
    from whatifd.cache.summary import CachePolicySnapshot, CacheSummary
    from whatifd.cli_pipeline import build_delta_fn
    from whatifd.deadlines import Deadline, DeadlineExceededError, call_with_deadline
    from whatifd.demo import demo_scorer, demo_source
    from whatifd.exec_runner import RunnerCleanupError
    from whatifd.execution import ExecutionControl
    from whatifd.pipeline import run_pipeline, runner_cleanup_failure_report
    from whatifd.report.bundle import BundleError, publish_bundle, validate_output_paths
    from whatifd.report.comparability import ComparisonFingerprint, comparison_key, fingerprint
    from whatifd.report.evidence import EvidenceCapture
    from whatifd.report.run_provenance import (
        JudgeObservations,
        dependency_versions,
        judge_disclosure,
        runner_build,
        scorer_build,
    )
    from whatifd.runner_loader import RunnerLoadError, load_runner
    from whatifd.serialization import canonical_json_bytes
    from whatifd.types.manifest import EnvironmentFingerprint, RunManifest
    from whatifd.types.policy import DecisionPolicy, TrustFloor, primary_endpoints_for_metric
    from whatifd.types.sensitive import UnredactedSensitiveError
    from whatifd.types.statistical import (
        BootstrapMethodDisclosure,
        EffectSizeDisclosure,
        MethodologyDisclosure,
        MultiplicityDisclosure,
    )

    started_at = datetime.datetime.now(datetime.UTC)
    started_clock = monotonic()
    try:
        key = comparison_key() if demo_scenario is None else None
    except ValueError as exc:
        typer.echo(f"whatifd: {exc}", err=True)
        return EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
    evidence = EvidenceCapture(retain_observations=proof.forensic_active, comparison_key=key)
    judge_observations = JudgeObservations()
    try:
        validate_output_paths(output_json, output_md)
    except BundleError as exc:
        typer.echo(f"whatifd: {exc}", err=True)
        return EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
    except (OSError, RuntimeError):
        typer.echo("whatifd: failed to validate report output paths.", err=True)
        return EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
    run_deadline = Deadline.after("run", cfg.timeouts.run_seconds)
    if require_isolated_runner and not cfg.target.runner.startswith("oci:"):
        typer.echo("whatifd: setup failure: target.runner must use oci: isolation.", err=True)
        return EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
    if cfg.execution.workers > 1 and not cfg.target.runner.startswith("python:"):
        typer.echo(
            "whatifd: execution.workers above one requires a thread-safe python: runner and scorer.",
            err=True,
        )
        return EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
    control = ExecutionControl(
        workers=cfg.execution.workers,
        replays_per_second=cfg.execution.replays_per_second,
        scores_per_second=cfg.execution.scores_per_second,
    )
    try:
        if demo_scenario is None:
            trace_source = call_with_deadline(lambda: build_trace_source(cfg.source), run_deadline)
            scorer = call_with_deadline(lambda: build_scorer(cfg.scorer), run_deadline)
        else:
            trace_source = demo_source(demo_scenario)
            scorer = demo_scorer()
        scorer_metadata = call_with_deadline(scorer.adapter_metadata, run_deadline)
        source_metadata = call_with_deadline(trace_source.adapter_metadata, run_deadline)
        loaded_runner = call_with_deadline(
            lambda: load_runner(cfg.target.runner, require_isolation=require_isolated_runner),
            run_deadline,
        )
        build = call_with_deadline(lambda: runner_build(loaded_runner), run_deadline)
        score_build = (
            call_with_deadline(lambda: scorer_build(scorer), run_deadline)
            if key is not None
            else None
        )
        dependencies = call_with_deadline(
            lambda: dependency_versions(source_metadata.adapter_id, scorer_metadata.adapter_id),
            run_deadline,
        )
    except DeadlineExceededError:
        typer.echo("whatifd: run deadline expired during setup.", err=True)
        return EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
    except RunnerLoadError:
        typer.echo(
            "whatifd: setup failure: check target.runner and its configured runtime.", err=True
        )
        return EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
    except AdapterFactoryError:
        typer.echo(
            "whatifd: setup failure: check adapter config, dependencies, and credentials.", err=True
        )
        return EXIT_INCONCLUSIVE_OR_SETUP_FAILURE

    delta_fn = build_delta_fn(
        loaded_runner=loaded_runner,
        scorer=scorer,
        change=cfg.change,
        replay_timeout_seconds=cfg.timeouts.replay_seconds,
        score_timeout_seconds=cfg.timeouts.score_seconds,
        run_deadline=run_deadline,
        judge_observations=judge_observations,
        execution=control,
        max_output_bytes=cfg.selection.max_trace_bytes,
    )

    # v0.1 floor + policy come from `cfg.decision`; the cli-pipeline
    # closure handles per-trace replay/score, run_pipeline owns the
    # cohort aggregation + verdict.
    floor = TrustFloor()  # v0.1: floor defaults; v0.2 may pull from cfg
    policy = DecisionPolicy(
        primary_endpoints=primary_endpoints_for_metric(cfg.scorer.metric_id),
        require_baseline=cfg.decision.require_baseline,
        max_baseline_regression_ratio=cfg.decision.max_baseline_regression_ratio,
        min_failure_improvement_ratio=cfg.decision.min_failure_improvement_ratio,
        max_ci_width=cfg.decision.max_ci_width,
        practical_delta_epsilon=cfg.decision.practical_delta_epsilon,
    )

    judge, limitations = judge_disclosure(cfg.scorer, scorer_metadata)
    if demo_scenario is not None:
        limitations += ("Offline demonstration using synthetic traces and exact-match scoring.",)
    methodology = MethodologyDisclosure(
        unit_of_analysis="paired_trace_delta",
        primary_metric=cfg.scorer.metric_id,
        primary_endpoints=(),  # The pipeline expands the active policy for this experiment shape.
        cohorts=("failure", "baseline"),
        bootstrap=BootstrapMethodDisclosure(
            method="paired_percentile_bootstrap",
            resamples=BOOTSTRAP_RESAMPLES,
            seed=BOOTSTRAP_SEED,
            sample_unit="paired_trace_delta",
            ci_level=BOOTSTRAP_CI_LEVEL_DECIMAL,
            cluster_key=None,
            assumptions=(
                "i.i.d. resampling across paired traces (no cluster boundaries respected)",
            ),
            unavailable_reason=None,
        ),
        multiplicity=MultiplicityDisclosure(
            primary_endpoint_count=2,
            correction="none",
            reason="single primary metric per cohort; no correction applied",
        ),
        judge=judge,
        limitations=limitations,
        effect_size=EffectSizeDisclosure(
            practical_delta=decision_decimal(cfg.decision.practical_delta_epsilon),
            practical_delta_source="policy",
            judge_noise_floor=None,
        ),
        per_trace_inference="descriptive_only",
        causal_claim_scope="associated_under_cached_tool_replay",
    )

    # CacheSummary: v0.1 fork CLI emits an "off" cache summary; the
    # cache subsystem is exercised programmatically by callers that
    # want it. A future Phase 10.5 may wire `cfg.scorer.cache_mode`
    # through to a real CacheSummary projection.
    cache_summary = CacheSummary(
        schema_version="v1",
        key_version="v1",
        mode="off",
        storage_profile="normalized_result_only",
        storage_path=str(DEFAULT_CACHE_ROOT),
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
        models_distribution={},
    )

    runtime = RunManifest(
        experiment_id="whatifd-fork" if demo_scenario is None else "whatifd-offline-demo",
        started_at=started_at.isoformat(),
        finished_at=started_at.isoformat(),
        duration_ms=0,
        whatif_version=_whatif_version,
        # config_hash is `x-deterministic: true` in the schema —
        # consumers expect a real hex sha256. Emitting "0"*64 (a
        # legal hex string) would silently look like a real hash.
        # Cardinal #4 (determinism opt-in) + cardinal #10
        # (truthful methodology): hash the loaded config at
        # dispatch time so the field actually means what consumers
        # expect. Lazy import of canonical_json_bytes from the
        # serialization layer keeps the import surface clean.
        config_hash=_compute_config_hash(cfg),
        selection_seed=cfg.selection.seed,
        source=source_metadata.adapter_id if demo_scenario is None else "offline-demo",
        target=build.kind,
        trust_floor=floor,
        decision_policy=policy,
        environment=EnvironmentFingerprint(
            python=platform.python_version(),
            platform=sys.platform,
            whatif_version=_whatif_version,
            dependencies=dependencies,
        ),
        experiment_shape=cfg.experiment_shape,
        redaction={
            "profile": cfg.reporting.profile,
            "per_trace_evidence": proof.forensic_active,
        },
    )

    try:
        try:
            report = run_pipeline(
                trace_source,
                delta_fn=delta_fn,
                floor=floor,
                policy=policy,
                runtime=runtime,
                methodology=methodology,
                cache_summary=cache_summary,
                selection=cfg.selection,
                ingest_timeout_seconds=cfg.timeouts.ingest_seconds,
                run_deadline=run_deadline,
                evidence=evidence,
                execution=control,
                max_failure_records=cfg.execution.max_failure_records,
            )
        finally:
            _close_runner(loaded_runner.callable_)
    except RunnerCleanupError:
        evidence.evaluation_complete = False
        report = runner_cleanup_failure_report(
            runtime=runtime, methodology=methodology, cache_summary=cache_summary
        )
    except Exception:  # boundary catch; cardinal #1
        typer.echo(
            "whatifd: pipeline error while accessing the configured source or runner.", err=True
        )
        return EXIT_INCONCLUSIVE_OR_SETUP_FAILURE

    report = replace(
        report,
        runtime=replace(
            report.runtime,
            finished_at=datetime.datetime.now(datetime.UTC).isoformat(),
            duration_ms=int((monotonic() - started_clock) * 1000),
        ),
        methodology=replace(report.methodology, judge=judge_observations.apply_to(judge)),
    )
    try:
        comparison = None
        if (
            key is not None
            and evidence.evaluation_complete
            and evidence.comparison_snapshot
            and score_build
        ):
            comparison = ComparisonFingerprint(
                snapshot=evidence.comparison_snapshot,
                selection=fingerprint(
                    key,
                    "selection",
                    [
                        "seeded-turn-v1",
                        cfg.source.model_dump(mode="json"),
                        cfg.selection.model_dump(mode="json"),
                    ],
                ),
                scorer=fingerprint(
                    key,
                    "scorer",
                    ["text-only-ties-v1", score_build, cfg.scorer.model_dump(mode="json")],
                ),
            )
        published = publish_bundle(
            report,
            runner=build,
            source_adapter_version=source_metadata.package_version,
            source_sdk_version=source_metadata.sdk_version,
            requested_scorer_cache_mode=cfg.scorer.cache_mode,
            snapshot_commitment=evidence.snapshot_commitment,
            evidence=evidence.to_file(),
            comparison=comparison,
            execution_metrics=control.metrics.snapshot(),
            output_json=output_json,
            output_md=output_md,
        )
    except BundleError as exc:
        typer.echo(f"whatifd: {exc}", err=True)
        return EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
    except UnredactedSensitiveError:
        typer.echo(
            "whatifd: report privacy validation failed. Artifacts were not written.", err=True
        )
        return EXIT_INCONCLUSIVE_OR_SETUP_FAILURE
    except (OSError, ValueError, TypeError) as exc:
        typer.echo(
            f"whatifd: failed to write report artifacts ({type(exc).__name__}). "
            "Check output paths and disk space.",
            err=True,
        )
        return EXIT_INCONCLUSIVE_OR_SETUP_FAILURE

    if print_paths:
        paths_payload = {
            "bundle_dir": str(published.directory),
            "report_json": str(published.report_json),
            "report_md": str(published.report_md),
            "verdict": report.verdict_state,
        }
        typer.echo(canonical_json_bytes(paths_payload).decode("ascii"))
    else:
        typer.echo(f"whatifd: report written to {published.report_md} (+ {published.report_json})")

    # Exit code from verdict_state.
    if report.verdict_state == "ship":
        return EXIT_SHIP
    if report.verdict_state == "dont_ship":
        return EXIT_DONT_SHIP
    return EXIT_INCONCLUSIVE_OR_SETUP_FAILURE


# ---------------------------------------------------------------------------
# Subcommands (Phase 8.3 / 8.4 / 8.5 — fully implemented)
# ---------------------------------------------------------------------------


@app.command("verify-bundle")
def verify_report_bundle(
    directory: Annotated[Path, typer.Argument(help="Local directory containing manifest.json.")],
    expected_verdict: Annotated[
        str | None, typer.Option("--expected-verdict", help="Require this report verdict.")
    ] = None,
) -> None:
    """Verify local artifact integrity and replay the decision from retained evidence."""
    from whatifd.report.bundle import BundleError, verify_bundle

    try:
        manifest = verify_bundle(directory)
        if expected_verdict is not None and manifest.verdict != expected_verdict:
            raise BundleError("The bundle verdict does not match the caller's expected verdict.")
    except BundleError as exc:
        typer.echo(f"whatifd: {exc}", err=True)
        raise typer.Exit(code=EXIT_INCONCLUSIVE_OR_SETUP_FAILURE) from None
    typer.echo(f"whatifd: verified bundle ({manifest.verdict}).")


cache_app = typer.Typer(help="Cache management subcommands.")
app.add_typer(cache_app, name="cache")


@cache_app.command("rebuild")
def cache_rebuild(
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help=(
                "Required to actually delete entries. Without this flag, "
                "the command is a no-op safety belt against typos."
            ),
        ),
    ] = False,
    cache_root: Annotated[
        Path,
        typer.Option("--cache-root", help="Cache root (default `.whatifd/cache`)."),
    ] = DEFAULT_CACHE_ROOT,
) -> None:
    """Wipe `<cache-root>/entries/`. Preserves `meta.json` and the
    lock file so the storage layer's schema-version contract stays
    intact; only cached values are removed.

    Exits 0 on a clean rebuild OR a no-op-because-no-entries-dir.
    Exits 2 when `--force` is missing (safety belt).
    """

    result = rebuild(cache_root, force=force)
    if result.error == "force_required":
        typer.echo(
            "whatifd cache rebuild: refusing to delete without --force.",
            err=True,
        )
        raise typer.Exit(code=EXIT_INCONCLUSIVE_OR_SETUP_FAILURE)
    if result.error == "entries_dir_missing":
        typer.echo(
            f"whatifd cache rebuild: no entries directory at {cache_root}/entries (already clean).",
        )
        raise typer.Exit(code=EXIT_SUCCESS)
    summary = (
        f"whatifd cache rebuild: removed {result.entries_removed} entries "
        f"across {result.bucket_dirs_removed} bucket directories under "
        f"{cache_root}/entries."
    )
    typer.echo(summary)
    # Surface anomaly counts when non-zero so the operator sees
    # the same information the result dataclass carries. A silent
    # zero leaves clean output; a positive count prints the
    # anomaly with its location so the operator can investigate.
    if result.non_bucket_skipped:
        typer.echo(
            f"  note: skipped {result.non_bucket_skipped} non-directory "
            f"path(s) directly under {cache_root}/entries (stray files; "
            "preserved for inspection).",
            err=True,
        )
    if result.non_file_skipped_in_bucket:
        typer.echo(
            f"  note: skipped {result.non_file_skipped_in_bucket} "
            f"non-file path(s) inside bucket directories (unexpected "
            "subdirs; bucket dirs preserved for inspection).",
            err=True,
        )
    raise typer.Exit(code=EXIT_SUCCESS)


@cache_app.command("unlock")
def cache_unlock(
    allow_alive: Annotated[
        bool,
        typer.Option(
            "--allow-alive",
            help=(
                "Override the live-PID safety check. Use only when "
                "you're sure the recorded process is gone."
            ),
        ),
    ] = False,
    cache_root: Annotated[
        Path,
        typer.Option("--cache-root", help="Cache root (default `.whatifd/cache`)."),
    ] = DEFAULT_CACHE_ROOT,
) -> None:
    """Remove `<cache-root>/.lock` after a PID-alive safety check.

    Default refuses to clobber a live lock; `--allow-alive`
    overrides. Exits 0 on successful unlock OR no-lock-file.
    Exits 2 when the lock holder is alive and `--allow-alive`
    was not passed.
    """

    result = unlock(cache_root, allow_alive=allow_alive)
    if result.error == "no_lock_file":
        typer.echo(
            f"whatifd cache unlock: no lock file at {cache_root}/.lock (already unlocked).",
        )
        raise typer.Exit(code=EXIT_SUCCESS)
    if result.error == "lock_holder_alive":
        typer.echo(
            "whatifd cache unlock: lock holder is still alive. Pass --allow-alive to override.",
            err=True,
        )
        raise typer.Exit(code=EXIT_INCONCLUSIVE_OR_SETUP_FAILURE)
    if result.error == "unlink_failed":
        # The closed UnlockErrorCode literal lets us match
        # exhaustively on the sentinel; `unlink_error` carries
        # the OS-level diagnostic separately.
        typer.echo(
            f"whatifd cache unlock: unlink failed: {result.unlink_error}",
            err=True,
        )
        raise typer.Exit(code=EXIT_INCONCLUSIVE_OR_SETUP_FAILURE)

    if result.pid_was_alive:
        typer.echo(
            "whatifd cache unlock: removed lock file (live-PID override via --allow-alive).",
        )
    else:
        typer.echo("whatifd cache unlock: removed stale lock file.")
    raise typer.Exit(code=EXIT_SUCCESS)


@cache_app.command("verify")
def cache_verify(
    cache_root: Annotated[
        Path,
        typer.Option("--cache-root", help="Cache root (default `.whatifd/cache`)."),
    ] = DEFAULT_CACHE_ROOT,
) -> None:
    """Verify cache-entry structural integrity.

    Walks `<cache-root>/entries/` and confirms each JSON file
    parses as a valid CacheEntry. Exits 0 if all entries valid OR
    no entries directory exists. Exits 2 if any entry is corrupted
    (operator should run `whatifd cache rebuild --force`).

    v0.1 checks structural integrity only; cryptographic
    content-hash verification is deferred to v0.2.
    """
    result = verify(cache_root)
    if result.vacuous:
        typer.echo(
            f"whatifd cache verify: no entries directory at {cache_root}/entries (vacuously clean).",
        )
        raise typer.Exit(code=EXIT_SUCCESS)
    # Print the headline (clean OR corrupted) first, then the
    # anomaly counts apply equally to both branches — operators
    # need the full picture in one invocation, not just on the
    # success path.
    if result.corrupted:
        typer.echo(
            f"whatifd cache verify: {len(result.corrupted)}/{result.total} "
            "entries are corrupted. Files:",
            err=True,
        )
        for p in result.corrupted:
            typer.echo(f"  {p}", err=True)
        typer.echo(
            "Run `whatifd cache rebuild --force` to wipe and start clean.",
            err=True,
        )
    else:
        typer.echo(f"whatifd cache verify: {result.valid}/{result.total} entries OK.")
    # Anomaly counts surface on both paths so an operator sees
    # everything in one invocation. The entries that DO parse
    # pass the structural check; these counters describe layout
    # anomalies that exist independently of corruption.
    if result.non_bucket_skipped:
        typer.echo(
            f"  note: skipped {result.non_bucket_skipped} non-directory "
            f"path(s) directly under {cache_root}/entries (stray files).",
            err=True,
        )
    if result.non_file_skipped_in_bucket:
        typer.echo(
            f"  note: skipped {result.non_file_skipped_in_bucket} "
            "non-file path(s) inside bucket directories (unexpected "
            "subdirs).",
            err=True,
        )
    raise typer.Exit(code=EXIT_INCONCLUSIVE_OR_SETUP_FAILURE if result.corrupted else EXIT_SUCCESS)


@app.command()
def diff(
    prev: Annotated[Path, typer.Argument(help="Previous report.json")],
    new: Annotated[Path, typer.Argument(help="New report.json")],
    experiment: Annotated[
        bool,
        typer.Option("--experiment", help="Compare compatible experimental bundles by directory."),
    ] = False,
) -> None:
    """Compare two whatifd reports and emit a Markdown diff to stdout.

    Exits 0 on a successful render (whether or not anything changed —
    the diff is descriptive, not a verdict). Exits 2 on file-level
    errors (missing file, parse failure, non-mapping JSON) surfaced
    as `DiffError` from `load_report`.
    """
    try:
        if experiment:
            from whatifd.diff import compute_experiment_diff

            report = compute_experiment_diff(prev, new)
        else:
            report = compute_diff(load_report(prev), load_report(new))
    except DiffError as exc:
        typer.echo(f"whatifd diff: {exc}", err=True)
        raise typer.Exit(code=EXIT_INCONCLUSIVE_OR_SETUP_FAILURE) from exc
    typer.echo(render_diff_markdown(report), nl=False)
    raise typer.Exit(code=EXIT_SUCCESS)


@app.command("report-migrate")
def report_migrate(
    report: Annotated[Path, typer.Argument(help="Report file to migrate")],
    in_place: Annotated[
        bool,
        typer.Option("--in-place", help="Overwrite the input file instead of writing alongside."),
    ] = False,
    indent: Annotated[
        bool,
        typer.Option(
            "--indent/--no-indent",
            help="Write human-readable indented JSON (default) or compact JSON.",
        ),
    ] = True,
) -> None:
    """Migrate a report to the current schema.

    v0.1 → v0.2 migration is structurally additive: v0.2 introduced
    the required top-level `experiment_shape` field. Old v0.1 reports
    are upgraded by injecting `experiment_shape: "failure_rescue"`
    (the only shape that existed in v0.1) and bumping `schema_version`
    + `schema_uri`.

    Cardinal #1 (failure-as-data): malformed input produces a
    structured stderr message + exit 2, never an unhandled exception.

    Output: writes `<report>.v0.2.json` next to the input by default,
    or overwrites the input with `--in-place`. The artifact is
    human-readable indented JSON by default (its audience is an operator
    diffing v0.1 vs v0.2); pass `--no-indent` for the compact canonical
    form. Already-current reports are reported as no-ops with exit 0.
    """
    from whatifd.report.migrate import (
        MigrationError,
        migrate_report,
    )
    from whatifd.report.models_v01 import REPORT_SCHEMA_VERSION
    from whatifd.serialization import ReportLoadError, load_report_json

    try:
        raw = load_report_json(report)
    except ReportLoadError as exc:
        typer.echo(f"whatifd report-migrate: {exc}", err=True)
        raise typer.Exit(code=EXIT_INCONCLUSIVE_OR_SETUP_FAILURE) from exc

    try:
        migrated, changed = migrate_report(raw)
    except MigrationError as exc:
        typer.echo(f"whatifd report-migrate: {exc}", err=True)
        raise typer.Exit(code=EXIT_INCONCLUSIVE_OR_SETUP_FAILURE) from exc

    if not changed:
        typer.echo(
            f"whatifd report-migrate: {report} already at v{REPORT_SCHEMA_VERSION}. No-op.",
        )
        raise typer.Exit(code=EXIT_SUCCESS)

    from whatifd.serialization import canonical_json_bytes, indented_json_bytes
    from whatifd.serialization.atomic import atomic_write

    # `parent / (stem + suffix)` rather than `with_suffix` — explicit
    # about intent: keep the original stem, append the version marker,
    # land beside the input. `with_suffix` strips only the last suffix
    # which works for `report.json` but is less obvious for multi-dot
    # filenames like `run.2026-05-10.json`.
    out_path = (
        report if in_place else report.parent / f"{report.stem}.v{REPORT_SCHEMA_VERSION}.json"
    )
    # The migrator artifact's audience is a human diffing v0.1 vs v0.2,
    # so indent by default (#79); --no-indent restores the compact
    # canonical form. Both go through the serialization boundary.
    encode = indented_json_bytes if indent else canonical_json_bytes
    try:
        atomic_write(out_path, encode(migrated) + b"\n")
    except OSError as exc:
        typer.echo(
            f"whatifd report-migrate: cannot publish the migrated report ({type(exc).__name__}).",
            err=True,
        )
        raise typer.Exit(code=EXIT_INCONCLUSIVE_OR_SETUP_FAILURE) from None
    typer.echo(f"whatifd report-migrate: wrote {out_path} (v{REPORT_SCHEMA_VERSION}).")
    raise typer.Exit(code=EXIT_SUCCESS)


def main() -> None:
    """Console-script entry point (`pyproject.toml` declares
    `whatifd = whatifd.cli:main`)."""
    app()


if __name__ == "__main__":
    main()


@app.command("exec-check")
def exec_check(
    target: Annotated[
        str,
        typer.Argument(
            help="An `exec:<argv>` runner target to validate (e.g. `exec:./replay-agent`)."
        ),
    ],
) -> None:
    """Validate that an `exec:` runner speaks the `whatifd-exec/1` protocol.

    Spawns the child and drives it through a conformance sequence — `hello`
    handshake → a probe `replay_request` (answering any `tool_lookup` from a
    seeded synthetic cache so both a hit and a miss are exercised) → clean
    `shutdown` — printing pass/fail per behavior. This checks *protocol*
    conformance (framing, handshake, a valid `ReplayOutput`, teardown), not
    the agent's answer quality. Exit 0 if the runner conforms, 2 otherwise.

    Cardinal #1: a non-conforming runner produces a structured operator-
    readable message + setup-failure exit code, never a raw traceback.
    """
    from whatifd.contract import ReplayConfig, ToolCache, TraceInput
    from whatifd.deadlines import DeadlineExceededError
    from whatifd.exec_runner import PROTOCOL, ExecRunner, ExecRunnerError
    from whatifd.runner_loader import RunnerLoadError, load_runner

    if not target.startswith("exec:"):
        typer.echo(
            f"whatifd exec-check: {target!r} is not an `exec:` target. "
            "This command validates the exec lane; use `exec:<argv>`.",
            err=True,
        )
        raise typer.Exit(code=EXIT_INCONCLUSIVE_OR_SETUP_FAILURE)

    try:
        loaded = load_runner(target)
    except RunnerLoadError as exc:
        typer.echo(f"whatifd exec-check: {exc}", err=True)
        raise typer.Exit(code=EXIT_INCONCLUSIVE_OR_SETUP_FAILURE) from exc

    runner = loaded.callable_
    if not isinstance(runner, ExecRunner):
        typer.echo(
            f"whatifd exec-check: {target!r} did not resolve to an exec runner.",
            err=True,
        )
        raise typer.Exit(code=EXIT_INCONCLUSIVE_OR_SETUP_FAILURE)

    # Seed a synthetic cache: a runner that issues the documented probe tool
    # call gets a hit; any other call is a miss. Either way the protocol
    # round-trips — exec-check verifies framing, not the agent's choices.
    probe_cache = ToolCache(cache={ToolCache._key("search", {"q": "whatifd-exec-check"}): "ok"})
    probe = TraceInput(user_message="whatifd exec-check probe", metadata={})
    cfg = ReplayConfig(system_prompt=None, model=None, overrides={})

    try:
        with runner:
            runner.start()
            typer.echo(
                f"  ok  handshake — runner {runner.runner_name or '?'} "
                f"v{runner.runner_version or '?'} ({PROTOCOL})"
            )
            out = runner(probe, cfg, probe_cache)
            typer.echo(
                f"  ok  replay — got ReplayOutput "
                f"(text {len(out.text)} chars, {len(out.tool_spans)} tool span(s))"
            )
    except (ExecRunnerError, DeadlineExceededError) as exc:
        typer.echo(f"  FAIL  {exc}", err=True)
        typer.echo("whatifd exec-check: runner does NOT conform.", err=True)
        raise typer.Exit(code=EXIT_INCONCLUSIVE_OR_SETUP_FAILURE) from exc

    typer.echo("  ok  shutdown")
    typer.echo("whatifd exec-check: runner conforms to whatifd-exec/1.")
    raise typer.Exit(code=EXIT_SUCCESS)
