# whatifd-fork action

Composite GitHub Action wrapping `whatifd fork --config <path>`. Phase I of
the v0.2 roadmap.

The CLI is already CI-ready (config-file driven, structured exit codes,
deterministic artifacts under `./reports/`); this Action saves the
boilerplate of capturing the artifacts, posting the verdict to the PR, and
mapping the exit code to a status annotation.

## Usage

For Action `v0.3.2rc1`, install the matching Python security release and any
required adapters. whatifd 0.3.2rc1 requires Python 3.11.5 or later. The Action
uses the installed CLI.

```yaml
# .github/workflows/whatifd-pr-check.yml
name: whatifd PR verdict

on:
  pull_request:
    branches: [main]

permissions:
  contents: read
  pull-requests: write   # required for the PR comment

jobs:
  whatifd:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4

      - name: Set up uv
        uses: astral-sh/setup-uv@v7
        with:
          python-version: "3.12"

      - name: Install whatifd
        run: uv pip install --system whatifd==0.3.2rc1 whatifd-langfuse==0.3.2rc1 whatifd-inspect-ai==0.3.2rc1

      - name: Run whatifd fork
        uses: ./.github/actions/whatifd-fork
        with:
          config: whatifd.config.yaml
          # Optional inputs (defaults shown):
          # profile: ""
          # comment-on-pr: "true" # opt in to a fixed verdict summary
          # fail-on-dont-ship: "true"
          # github-token: ${{ github.token }}
        env:
          # Adapter credentials per cfg.source / cfg.scorer.
          LANGFUSE_HOST: ${{ secrets.LANGFUSE_HOST }}
          LANGFUSE_PUBLIC_KEY: ${{ secrets.LANGFUSE_PUBLIC_KEY }}
          LANGFUSE_SECRET_KEY: ${{ secrets.LANGFUSE_SECRET_KEY }}
          ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}
```

## Inputs

| Input | Default | Description |
|---|---|---|
| `config` | `whatifd.config.yaml` | Path to the whatifd config file. |
| `profile` | `""` | Reporting profile override (must match `cfg.reporting.profile`; `forensic` requires the acknowledgment block per cardinal #7). |
| `comment-on-pr` | `"false"` | Opt in to a fixed verdict summary on trusted `pull_request` workflows. |
| `github-token` | `${{ github.token }}` | Token used by `gh pr comment`. Override with a PAT to author from a bot account. |
| `fail-on-dont-ship` | `"true"` | Fail the workflow when the verdict is Don't Ship (1) or Inconclusive / setup failure (2). Set to `"false"` to expose the verdict as an output and let downstream steps decide. |

## Outputs

| Output | Description |
|---|---|
| `verdict` | `ship` / `dont_ship` / `inconclusive`. Mirrors the CLI exit code. |
| `exit-code` | Raw exit code: `0` / `1` / `2`. |
| `report-json` | Path to the emitted `ReportV01` JSON file. |
| `report-md` | Path to the emitted Markdown verdict file. |
| `bundle-dir` | Directory containing the validated reports and integrity manifest. |

## Permissions

When `comment-on-pr: true` the action posts the verdict summary via
`gh pr comment`. The workflow that uses this action must grant
`pull-requests: write` on the `permissions:` block, otherwise the comment
step fails with a 403.

## Cardinal alignment

- **#1 (failure-as-data):** the action surfaces every outcome as a
  GitHub annotation (`::notice` / `::warning` / `::error`) carrying the
  verdict string. No stack traces leak through the workflow log unless the
  CLI itself crashes (which would be a real bug, not a verdict).
- **#2 (trust floor):** floor-failure Inconclusives produce exit 2,
  which the action maps to `verdict=inconclusive`. The same workflow
  behavior fires whether the floor failed or the policy fired — both are
  "not Ship and not a clean reject" from the CI gate's perspective.
- **#7 (two-affirmation):** when `profile: forensic` is set on the
  action, the CLI's two-affirmation check still fires against the
  config's `forensic_acknowledgment` block. The action does NOT bypass
  cardinal #7.

## Security: pinning third-party actions

The whatifd repo's pinning convention — and the rationale — lives
in [`CONTRIBUTING.md` § "Third-party action pinning convention"](../../../CONTRIBUTING.md#third-party-action-pinning-convention).
Read that section for the canonical guidance; this README and the
example workflow's inline comment both defer to it.

**Short version for operators copying the example into production:**
the whatifd repo uses `@v7` tag pins. For security-hardened
production forks, follow GitHub's recommendation and switch each
`uses: ...@v7` to `uses: ...@<sha>  # v7.x.y` before checking in.

## How path discovery + comment dedup work

- **Report paths** come from `whatifd fork --print-paths` (#93): the CLI emits
  a JSON object `{bundle_dir, report_json, report_md, verdict}` on stdout.
  The action verifies the bundle with `whatifd verify-bundle` before exposing
  paths or reporting a verdict. A missing or invalid bundle yields
  Inconclusive with empty report outputs.
- **Comment dedup** uses a hidden HTML marker `<!-- whatifd-fork -->` (#94):
  the action lists the PR's comments via `gh api`, finds the one whose body
  contains the marker, and PATCHes it in place (else creates a fresh one).
  This is exact and **locale-independent**, and is also **author-independent** —
  unlike the old `--edit-last` heuristic, swapping the `github-token` between
  runs no longer produces a two-comment stack, because the marker (not the
  comment author) identifies the prior comment.

## What this Action does NOT do

- **Upload `./reports/` as a workflow artifact.** The action emits
  the reports and `bundle-dir` as outputs. To download the reports and
  manifest together, add an upload step scoped to the current bundle.
  This example uses `id: whatifd` on the evaluation step.
  ```yaml
  - uses: actions/upload-artifact@v4
    if: ${{ always() && steps.whatifd.outputs.bundle-dir != '' }}
    with:
      name: whatifd-report
      path: ${{ steps.whatifd.outputs.bundle-dir }}
  ```
  Upload forensic bundles only to authorized destinations.
- Manage adapter credentials. Set `LANGFUSE_*` / `ANTHROPIC_API_KEY` in
  the workflow's `env:` from your repo secrets.
- Install whatifd. Use a separate `pip install` step (see usage example);
  the action assumes `whatifd` is on `$PATH`.
- Render or annotate diff against a previous report. Use `whatifd diff`
  in a downstream step if you want a regression-vs-baseline view.

## Status

| Surface | v0.2 |
|---|---|
| Composite action wrapping `whatifd fork` | ✅ |
| PR comment with rendered verdict (marker-based rolling-update) | ✅ |
| Marker-based PR-comment dedup (locale- & author-independent) | ✅ — #94 (`<!-- whatifd-fork -->` + `gh api` search) |
| Report-path discovery via `whatifd fork --print-paths` | ✅ — #93 (no glob+mtime scan) |
| Status annotation (notice / error) | ✅ |
| Exit-code mapping → `verdict` output | ✅ |
| Linux runners (`ubuntu-latest`) | ✅ |
| macOS runners (`macos-latest`) | ✅ |
| Windows runners (`windows-latest`) | ⚠️ — works because every step declares `shell: bash` (Git Bash is preinstalled). PowerShell-only runners are unsupported. |
| Requires `jq` + `gh` on the runner | ✅ on GitHub-hosted runners (preinstalled); self-hosted runners must provide both. |
| Marketplace publication (separate repo) | ❌ — integrations-plan P3 |
| `whatifd diff` regression workflow | ❌ — later |
