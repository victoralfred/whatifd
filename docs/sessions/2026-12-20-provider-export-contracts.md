---
session_id: 2026-12-20-provider-export-contracts
started_at: 2026-12-20T12:45:07Z
---

## Session start

**User request** Fix audit findings W09 and W10, add regression tests, and open a PR with a Verified SSH signature.

**Design references** `whatifd-design`, the doctrine, adapter contracts and phases, and the Langfuse and Phoenix cascade entries.

**Verification plan** Exercise Langfuse cursor pagination through the installed SDK and validate normalized Phoenix spans through the replay boundary. Check that malformed provider data produces safe diagnostics before scoring.

## Session end

**Implementation** The Langfuse adapter uses bounded Observations v2 queries with cursor pagination. Phoenix normalizes SDK records before root and parent validation. Source failures expose stable diagnostics without provider payloads. The adapter READMEs and change log describe the new behavior.

**Verification** The workspace suite passed 1,572 tests with six skips. The isolated compatibility suite passed 25 tests using Langfuse SDK 5.3 and Phoenix client 1.31 with pandas. The Langfuse 4.18 wire tests passed in the workspace suite. Ruff and mypy passed.

**Cascade** The provider export integrity entry records the snapshot and tree requirements. Live Langfuse service verification requires the dedicated smoke fixture and credentials.

## PR review follow-up

A fresh Claude review of the original PR revision identified the SDK constructor test gap and asked for clearer trace and provider diagnostics. The original automated run retained only its verdict. This follow-up validates the real constructor through the wire fixtures, gives malformed content its own diagnostic, and registers provider snapshot failures and remedies in the report. Observations v2 classifiers now receive wrapped content without raw child rows. The trusted workflow publishes bounded verdict reasons and doctrine citations as visible comment text.

The next review asked for structured SDK setup failures, an explicit provenance boundary for comment filtering, and direct span-tree tests. The SDK now initializes during ingestion and failures use the registered snapshot finding. The comment filter is part of the trusted workflow definition and consumes only the checker's structured output. Unit tests cover connected roots, external parents, orphan chains, and cycles.

A subsequent review questioned the `base_url` keyword, skip-reason compatibility, and the job output boundary. The installed Langfuse 4.18 and 5.3 constructors both accept `base_url`. Integration tests now exercise registered reasons as enum values and plain strings, redact custom reasons, and run both workflow steps with multiline synthetic model output. Each verdict has a visible fallback reason when its structured details cannot be read.
