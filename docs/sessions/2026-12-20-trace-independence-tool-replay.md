---
session_id: 2026-12-20-trace-independence-tool-replay
---

## Session start

**User request** Fix audit findings W05 and W06, add regression tests, and open a PR with a Verified SSH signature.

**Design references** whatifd-design, contracts, enforcement, and statistical defaults. Review the selection and exec-runner cascades before changing those boundaries.

**Verification plan** Demonstrate false Ship from repeated identity and repeated sessions, then exercise ordered tool lookups, completeness checks, and adapter projection offline.

## Session end

**Implementation** Deduplicate snapshot identities before limits, stop on conflicts or required missing cluster identities, and select one representative per cohort and cluster. Replay tool calls in recorded order. Preserve tool identifiers, JSON arguments and results, and available structured runner input. Surface missing input, changed lookups, and unconsumed calls as replay failures.

**Verification** Three original regressions failed on the starting revision and passed after the fixes. All 1,527 tests passed with four skips. Ruff, mypy, and builds of all five workspace packages passed. Offline Phoenix, Datadog, and Langfuse fixtures exercise matching calls, missing arguments, unconsumed calls, and a runner that catches a rejected lookup.

**Cascade** Recorded the changed evidence unit and replay contract in the design catalog, and documented provider-specific recording coverage. The representative design assumes independent groups. Runner context and broker guarantees extend only to recorded inputs and calls routed through the cache.
