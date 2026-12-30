# Scheduled capture and a confirmed summary

Change: changes/2026-12-30-summary-confirmation.md · Status: shipped 2026-12-30 (offline study only) · Issue: none

## Why
Portable capture processes new turns after consent. The client qualification
records still block automatic capture on two clients. An assistant could
instead prepare a summary in its own session. We need to test the decision
to accept it independently from the decision to transmit it.

## What changes
Compare A, scheduled capture, with B, a synthetic in-memory confirmation
exercise under tools. A keeps the existing Claude Code schedule. A new
client still needs R1, R2 and R3 in the portable client brief. Missing proof
blocks that source. B cannot run as a fallback or write a checkpoint.

## Flow
1. The harness supplies a synthetic summary, source, project and current
   permission revision. There is no transcript input.
2. With matching permission and a passing simulated scan, show the exact
   text and destination for review. A person may edit, cancel or approve.
   Editing requires a fresh scan and review.
3. Consume one affirmative decision for that exact preview and current
   context. Return only an in-memory simulation result with distinct manual
   provenance. Cancellation, stale inputs or failure leave nothing approved.

## Examples
- WHEN a preview changes from “use blue” to “use green” THEN the old
  confirmation fails even after undo. Test: test_edit_invalidates_confirmation.
- WHEN permission is revoked, the destination changes, or the scan fails or
  raises THEN no approval. Test: test_confirmation_denied.
- WHEN a valid approval is consumed twice THEN only the first succeeds.
  WHEN no explicit yes is given THEN cancel. Test: test_manual_once.

## Design
An isolated Python exercise, no imports from the scheduler. Bind exact
UTF-8 text, source, destination and permission revision to a preview
with a digest and a fresh revision. Keep active state in memory only.
A digest identifies the version. It cannot authenticate a person.
An automatic fallback would bypass consent. Reading transcript files
would duplicate the unqualified reader.

## Appetite
One local iteration. Removing the exercise rolls it back.

## Out of scope / no-gos
No native adapters, real data, real accounts, persistence, delivery, CLI,
shared contracts, production safety claims or modification of A.

## Rabbit holes
This test cannot assess how well a person notices an inaccurate summary.
A user study would need its own decision.

## Open decisions
| Decision | Owner | Default | Deadline |
|---|---|---|---|
| Offer B and define trusted confirmation and delivery | Product owner | Keep offline | Before a contract proposal |

## Test seams
Python harness with synthetic strings and injected external decisions only.

## Tasks
- [x] Compare scheduled capture with an in-memory decision.
- [x] Verify denial, revision binding, cancellation and one-time use.

## Progress
2026-12-30 · [Comparison](../docs/qualification/summary-options.md) completed.
The exercise is independent of every production path.

## Surprises
Revocation followed by a grant must change the permission revision.
The exercise cannot observe a change between checks if the revision is reused.

## Decision log
2026-12-30 · Owner authorized comparison. Coordinator chose a disposable
exercise that cannot send anything.

## Deliverables
Only B runs. Implement tools/confirmation.py with the tests in
tools/qualification/test_confirmation.py. Document A as a descriptive
baseline in docs/qualification/summary-options.md. Compare inputs, consent,
timing, checkpoints, review, recovery, release blockers and exposure of
transcripts. Treat project and destination as distinct fields. No live
tests. Unknown, changed or absent permission is denial.
