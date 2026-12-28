---
session_id: 2026-12-28-provider-evidence
started_at: 2026-12-28T22:55:33+01:00
---

## Session start

**User request** Resolve W21 and W22, add regression tests, repeat the synthetic run and open a signed PR.

**Design references** The whatifd-design skill, doctrine, adapter contracts, cascade catalog and phases.

**Rules** Apply rules 1, 3, 5 and 10. Preserve invalid evidence, reject ambiguous assignment before selection, keep user content wrapped and check the population behind each verdict.

**Questions** None.

**Phase gates** Adapter conformance and real-adapter integration. Reproduce the two controlled verdict reversals against main before changing projection or classification.

## Session end

**Artifacts** The Datadog source, Phoenix source, core factory and source diagnostics implement the two fixes. The adapter conformance and export tests and `tests/integration/test_provider_verdict_integrity.py` cover structural roots, malformed exports, cohort flags and verdicts. Both adapter READMEs and the changelog describe the input contracts.

**Cascade catalog** Recorded the W21 root and W22 cohort requirements. No report schema or decision threshold changed.

**Doctrine** A verified bundle can still describe the wrong population. Stop before replay when the tree or classification is ambiguous. Retain the selected unit when only the root content is missing.

**Verification** The suite passed 1,737 tests with five skips. Both 20-loss controls reproduced Ship on main and returned Don’t Ship after the fixes. The same 125 synthetic cases had eight remaining differences from their targets, down from fourteen. All 124 published bundles verified.

**Remaining work** The existing scorer, precision, tag mapping and sampling probes remain outside this change. Live provider exports still need separate confirmation.
