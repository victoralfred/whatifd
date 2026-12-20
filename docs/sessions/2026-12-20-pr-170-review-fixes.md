---
session_id: 2026-12-20-pr-170-review-fixes
---

## Session start

**User request** Fix tool ordering and the two confirmed doctrine review findings on PR #170. Add regression tests and push Verified SSH-signed commits.

**Design references** whatifd-design, runner and adapter contracts, and the W05/W06 cascade entry.

**Verification plan** Reproduce tool ordering with an untimed non-tool sibling. Validate the public context contract and follow Langfuse fetch errors from the SDK boundary to the replay failure record.

## Session end

**Implementation** Phoenix and Datadog order tool invocations independently of other spans. The runner contract validates context as finite JSON. Langfuse records the type and any HTTP status of expected observation-fetch errors through a typed adapter failure. Response bodies and headers are excluded from those diagnostics.

**Verification** Reproduced the ordering bug in both provider fixtures and all six assertions for the context and Langfuse defects. The updated workspace passed 1,534 tests with four skips. Ruff and mypy passed for the core and all four adapters.
