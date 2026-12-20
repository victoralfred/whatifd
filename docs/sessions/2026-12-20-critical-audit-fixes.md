---
session_id: 2026-12-20-critical-audit-fixes
started_at: 2026-12-20T00:59:03Z
---

## Session start

**User request** Fix audit findings W01 and W02, add regression tests, and open an SSH-signed PR.

**Design references** `whatifd-design/SKILL.md`, `doctrine.md`, `enforcement.md`, `contracts.md`, `statistical-defaults.md`, and the cascade catalog entries covering classification, scoring and report determinism.

**Cardinal rules** Invalid score data must produce typed failures (#1), cannot inflate the evidence floor (#2), and cannot appear as usable numeric evidence (#3). Selection must be repeatable for the same source input (#4) and describe the actual sampled cohort (#10). Selection disclosure uses existing report structures (#6).

**Clarifying questions** None.

**Phase position** Correctness fixes in Phase 10 integration and the Phase E scoring input boundary. The audit established reproductions on `d5c4ee8`. The regression gate is the public CLI and library on credential-free fixtures.

## Session end

**Implementation** The CLI applies cohort caps and exact tag filters to the source snapshot before replay. Baseline sampling uses the manifest seed. Reports disclose match and selection counts, a selected-ID digest, and any scan-budget failure. The pipeline records non-finite, out-of-range, and missing paired scores as typed failures. Decimal formatting, parsing, and schema validation reject non-finite representations.

**Verification** The original revision failed the regression tests for ignored caps and invalid scores. The updated workspace passed 1,488 tests, with four skips. Ruff and mypy passed across the workspace.

**Cascade** Recorded the selection, scoring, and report contract decisions in the design catalog. The getting-started guide documents how to configure selection and how to return paired deltas.

**Decisions and limits** Source adapters own time windows and transport bounds. The selection budget applies to emitted traces. Scorers supply normalized paired deltas, and their rubric determines how those deltas are computed.
