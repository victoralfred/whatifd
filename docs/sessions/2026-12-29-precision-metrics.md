---
session_id: 2026-12-29-precision-metrics
started_at: 2026-12-29T03:20:18+01:00
---

## Session start

**Request** Correct W25 and W26, add regression tests, rerun the synthetic cases and open a signed PR.

**References** The whatifd-design skill, doctrine, statistical defaults, practices, contracts and cascade catalog.

**Rules** Apply rules 1, 3, 5, 6 and 10. Preserve policy precision, defend the selection denominator and report the declared metric.

**Questions** None.

**Gates** Decision boundaries, adapter conformance, CLI and evidence round trips, and controlled simulations.

## Session end

**Artifacts** W25 updates statistical decimal serialization, pipeline aggregation, both median guards and the interval-width decision. W26 updates Phoenix normalization, source diagnostics and selection, scorer configuration, policy endpoints, CLI methodology and forensic verification. The getting-started guide, Inspect AI and Phoenix READMEs and changelog describe the contracts.

**Tests** The fork, endpoint evidence and bootstrap tests cover precision and verification at adjacent thresholds. Phoenix export and provider verdict tests cover aliases, missing outcomes and malformed tags. Configuration, demo, CLI and bundle tests cover identifiers, incompatible metrics and historical labels.

**Cascade catalog** Resolved W25 and W26. The report schema and statistical thresholds are unchanged.

**Doctrine** Rounding can reverse a gate in either direction. A tagged root with missing content stays in the denominator. Without a unique root, a filter cannot establish membership, while unfiltered selection can still count the unusable trace. A callback name cannot establish its metric.

**Verification** The suite passed 1,791 tests with five skips. The same 125 synthetic cases changed only the two precision verdicts and the Phoenix tag verdict. Target differences fell from seven to four. All 124 published bundles verified. The historical forensic fixture also verified, and four supplemental runs carried the explicit order_exact_match metric.

**Remaining work** The original targets still differ for the stub, biased judge, noisy judge and late-session cases. The stub correctly abstains without evidence. The simulation used synthetic exports and local transports.
