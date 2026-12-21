# MCP server: Claude PR checker

Purpose: run an automated PR review against the whatifd project's cardinal
rules using the Anthropic SDK. The MCP server invokes
`./.mcp/run_pr_check_claude.sh <pr-number>` and interprets its exit code.

## Environment variables

Required:
- `ANTHROPIC_API_KEY` — Anthropic API key. (`CLAUDE_API_KEY` is honored as a
  legacy fallback by the wrapper script.)
- `GH_TOKEN` — GitHub token with PR read access; `gh` CLI must be configured.

Optional:
- `ANTHROPIC_MODEL` — model ID. Default: `claude-haiku-4-5` (fast, cheap; sufficient
  for first-pass review). Override to `claude-sonnet-4-6` or `claude-opus-4-7` for
  deeper review on high-stakes PRs. (`CLAUDE_MODEL` honored as legacy fallback.)
- `PR_REVIEW_OUTPUT` — path to write structured verdict JSON for downstream tooling.

## Exit codes (matching whatifd's verdict semantics)

- `0` — Ship: no blocking issues; PR aligns with cardinal rules.
- `1` — Don't Ship: at least one cardinal-rule violation, missing tests for a
  behavioral change, or sensitive data leaked into the diff.
- `2` — Inconclusive: setup/credentials/network/parse failure, or genuinely
  ambiguous PR that needs human judgment.

The exit-code semantics deliberately match `whatifd fork`'s own exit codes —
the PR checker is a doctrine-aligned tool reviewing a doctrine-aligned project.

## GitHub review status

The workflow checks that the result artifact agrees with the checker exit.
It publishes the verdict and reasons on the reviewed PR revision.

| Checker result | Advisory `whatifd/doctrine` status | Required check |
| --- | --- | --- |
| 0 with Ship evidence | Success with Ship | Pass |
| 1 with Don't Ship evidence | Failure with the reasons | Pass with a warning |
| 2 with Inconclusive evidence | Success with the Inconclusive reason and a request for human review | Pass with a warning |
| Missing, invalid, or inconsistent evidence | Error with an operational diagnostic | Fail |

Require the `claude doctrine review` completion check if desired. Keep
the `whatifd/doctrine` recommendation advisory. Human reviewers decide
whether to act on a Claude finding. The `whatifd fork` experiment action
has its own configurable verdict policy.

## Implementation notes

- The actual review logic lives in `tools/pr_checker.py`. It uses the
  `anthropic` Python SDK (already in `pyproject.toml` as the `anthropic`
  optional extra).
- The wrapper script `./.mcp/run_pr_check_claude.sh` fetches both PR metadata
  (`gh pr view --json title,body,...`) AND the diff (`gh pr diff`), and
  passes both to `tools/pr_checker.py`.
- Both the wrapper and GitHub workflow fetch the pinned PR commit without
  checking it out. Claude can search tracked source and read bounded excerpts
  from the PR head and base, including definitions and tests outside the diff.
- A Claude blocker needs a reference to an actual head excerpt. If no blocker
  has one, the verdict is Inconclusive. Direct checker invocations can enable
  source lookup with `--head-revision` and `--base-revision`.
- The system prompt in `tools/pr_checker.py` explicitly enumerates the ten
  cardinal rules from `.claude/skills/whatifd-design/SKILL.md`. When a cardinal
  rule changes, update the prompt in lockstep.
- The reviewer is advisory; it does not replace human review. It's a first-pass
  filter that catches obvious doctrine violations before maintainers look.
