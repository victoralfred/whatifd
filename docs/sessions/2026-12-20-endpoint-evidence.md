---
session_id: 2026-12-20-endpoint-evidence
started_at: 2026-12-20T06:18:07Z
---

## Session start

**User request** Fix audit findings W03 and W04, add regression tests, and open a Verified SSH-signed PR.

**Design references** whatifd-design, doctrine, enforcement, contracts, practices, statistical defaults, and the cascade catalog entries on endpoints, verdict composition, and CI width.

**Cardinal rules** Selected outcomes must reconcile with replay and score failures. Confidence bounds must target the rates used to gate Ship. Keep the trust floor first and disclose missingness and statistical assumptions.

**Phase position** Correctness fixes in decision, statistics, and CLI pipeline integration. Tests start with the audit reproductions and exercise the public pipeline.

## Session end

**Implementation** Ship requires one-sided exact binomial rate bounds with a shared 5% error budget. The default severe baseline endpoint caps losses of at least 0.50 at a 5% rate. The configured width applies to the reported descriptive median CI. The pipeline accounts for selected outcomes by stage, keeps missing scores in the endpoint denominator, and assigns missing outcomes adversely. The missingness ceiling is 10% per endpoint cohort.

**Verification** Four audit tests reproduced false Ship verdicts on the starting revision. The final suite passed 1,503 tests with four skips. Binomial unit tests independently sum the tail probabilities. Ruff, mypy, and builds of all five workspace packages passed.

**Cascade** Recorded the endpoint and missing-outcome policy in the design catalog and documented the best-case sample requirements in the getting-started guide.

**Decisions and limits** The binomial model assumes representative independent pairs. W05 tracks identity and cluster dependence. Reports publish decision evidence through existing finding details and the existing methodology fields.
