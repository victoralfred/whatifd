---
session_id: 2026-12-20-replay-isolation-artifacts
---

## Session start

**User request** Fix audit findings W07 and W08, add regression tests, and open a PR with a Verified SSH signature.

**Design references** whatifd-design, runner and public report contracts, enforcement, and the exec runner cascade entry.

**Verification plan** Exercise the isolated runner with synthetic inputs, prove that publication receives only reviewed status fields, and check error confidentiality and audit isolation in independent runs.

## Session end

**Implementation** Added an immutable-image runner with a network-disabled, unprivileged container and the existing recorded-tool broker. Review uses base-controlled code and a separate verdict publisher. Fork diagnostics are scrubbed, trace references are local to the report, and audit records stay with each run. Fork artifacts are written with owner-only permissions.

**Verification** The suite passed 1,546 tests with four existing skips, including local Docker cases for isolation and timeout cleanup. Ruff, mypy, and YAML and shell syntax checks passed.

**Cascade** Documented the trust and provenance boundaries. Hosted deployment still requires protected GitHub environments and approved candidate images. Production providers were outside the synthetic verification.
