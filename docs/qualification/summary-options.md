# Scheduled capture and a confirmed summary: a comparison

**Checked on 2026-12-30, offline. Only B ran, as a simulation in memory with invented text. A is
described from `DESIGN.md` and did not run. Nothing here enables a client or a delivery.**

- **A, scheduled capture:** what Loom does today for Claude Code.
- **B, confirmed summary:** an assistant prepares a summary in its own session, and a person approves
  that exact text. Loom does not have this. `tools/confirmation.py` simulates the decision only.

The scope is in the [change brief](../../changes/2026-12-30-summary-confirmation.md).

## Run B again

```bash
PYTHONPATH="$PWD/client:$PWD" python -m pytest tools/qualification/test_confirmation.py
```

It needs no account, network or client. The regression suite does not collect these tests.

## Comparison

"Not defined" means that the exercise has no answer, and that a proposal needs one.

| | A: scheduled capture (described) | B: confirmed summary (simulated) |
|---|---|---|
| Input | the new turns of a session, from the transcript file | a finished summary with its source, project and destination |
| Consent | before capture: the project is registered, and, in `opt_in` mode, enabled on this machine (D9). It covers later sessions | the same kind of permission must exist, **and** one yes for each text |
| Timing | after a session ends, and a pass every 15 min. The sweep takes a session with no writes for 30 min | when the person answers. With no answer, nothing is approved |
| Checkpoint | a pointer for each transcript. It moves after a settled result (§4.2) | none. B does not read or move the pointer of A. How to prevent an entry from each path for the same work is not defined |
| Review | no person reads the summary before the upload. A summary with a detected secret goes to quarantine, and a person can upload it after a review | the person sees the exact text, its context and its digest. An edit needs a new scan and a new review |
| Recovery | the marker stays and a later pass tries again. After 3 failed attempts of the summarizer it goes to `failed/` | none. A failure or a restart loses the review, and the person starts again |
| Transcript exposure | Loom reads the file. The summarizer gets the redacted extract. The server gets it too, if the project keeps extracts (D22) | the exercise gets no transcript. In a real B, the assistant already has the session in its context: this check says nothing about that |
| What blocks a release | Claude Code: in use. Codex and `agy`: R1, R2 and R3 of the [portable client brief](../../changes/2026-12-29-portable-client.md) are not complete | a trusted confirmation, a delivery, and the owner's decision |

**B is not a fallback for A.** If A is blocked for a client, that client stays blocked. A yes in B
does not replace a proof that A needs, and it gives no consent for A.

## What B showed

Each row is a test in `tools/qualification/test_confirmation.py`.

| When | Then | Test |
|---|---|---|
| a person answers `yes` to the open preview | one result in memory, marked `manual-confirmation-simulated`. The same answer again is refused | `test_manual_once` |
| the answer is absent, or is not exactly `yes` | cancelled | `test_anything_but_an_explicit_yes_cancels` |
| the text changes, also if the change is undone | the old answer is refused | `test_edit_invalidates_confirmation` |
| the permission is absent, unknown, unreadable, revoked, or for another revision, source, project or destination | no preview. If it occurs during the review, no approval | `test_confirmation_denied` |
| the scan finds something, raises, or gives no clear `True` | no preview | `test_confirmation_denied_by_the_scan` |
| the person cancels, also while a check runs | nothing is approved | `test_cancel_leaves_nothing_to_approve`, `test_a_cancel_during_an_external_check_wins` |
| the text has a character that a screen can hide | refused before the scan | `test_text_that_a_screen_cannot_show_exactly_is_refused` |

Two choices of the exercise are strict on purpose:

- **Each answer closes the review**, also an old answer that arrives late. The person starts again.
- **Hidden characters are refused, not replaced.** So the approved text is the text on the screen. This
  also refuses tabs, no-break spaces and some emoji. A real B needs a decision on them.

## What a yes proves here

**It proves that a program passed the value `yes` for the open preview, in the same process.** It
does not prove:

- **who answered.** Any code in the process can make the same answer, and an assistant could answer
  its own question. The digest identifies the text and its context. It is not a signature.
- **that a person read the text**, or noticed an error in it. That needs a study with people.
- **that the text is synthetic.** The type `SyntheticSummary` is a declaration by the caller.
- **that the text has no secret.** The scan is a function that the test injects, not gitleaks.
- **that the permission did not change between two checks.** The exercise compares revisions. If a
  permission is revoked and given again with the same revision, it sees no change.
- **anything about two threads.** One thread uses an exercise.

So this is evidence for the rules of the decision, not for identity or security.

## Decision for the owner

Offer B, or keep it offline? The default is to keep it offline. Before a contract proposal, B needs:

1. a confirmation that the assistant cannot give for the person;
2. a delivery, with an identity and a provenance for the entry that the API accepts;
3. a rule for work that A also captures.

To remove the exercise, delete `tools/confirmation.py`, its test file and this page.
