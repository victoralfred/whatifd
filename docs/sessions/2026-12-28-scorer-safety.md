---
session_id: 2026-12-28-scorer-safety
started_at: 2026-12-28T23:09:50+01:00
---

## Session start

**Request** Correct W23 and W24, add regression tests, rerun the synthetic cases and open a signed PR.

**References** The whatifd-design skill, doctrine, adapter contracts, cascade catalog and testing practices.

**Rules** Apply rules 1, 3 and 10. Preserve invalid scores in the denominator and keep demonstration data out of release decisions.

**Questions** None.

**Gates** Adapter conformance, CLI and CI integration, and the synthetic verdict controls.

## Session end

**Artifacts** The Inspect AI scorer and its README and conformance tests now enforce the paired-delta contract. The stub and adapter factory supply no default delta. The pipeline identifies the stub in failure records and explains how to configure Inspect AI. The getting-started guide and changelog describe the behavior.

**Tests** The adapter factory, CLI pipeline, fork and GitHub Action tests cover the defaults, signed numeric deltas, invalid labels and release gate. Tool transcript, tag filter, experimental diff and deterministic exec tests supply their own numeric fixtures.

**Cascade catalog** Resolved W23 and W24. The score type must survive until validation, and synthetic improvements require explicit fixtures.

**Doctrine** A constant zero would still assert no regression. With no valid measurements, count completed replays, leave the judge unavailable and return Inconclusive.

**Verification** The suite passed 1,751 tests with five skips. On the 125 synthetic cases only the two targeted verdicts changed. Both returned Inconclusive with 124 completed replays and zero valid scores. All 124 published bundles verified. Offline demos retained all three verdicts.

**Remaining work** The original stub scenario expects Don’t Ship based on hidden ground truth. The stub has no evidence to support that claim. Six other differences remain in the tag, threshold, judge quality and sampling probes. The simulation uses fixtures, with no live provider calls.
