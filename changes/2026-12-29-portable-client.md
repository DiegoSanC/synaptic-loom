# Portable client: Claude Code, Codex and Antigravity CLI, alone or together

Date: 2026-12-29 · Status: agreed for the offline engine and conditional qualification

Goal: all seven install combinations capture and summarize. Each assistant uses its own executor and needs no other.
"Today" is commit `d5ba68f`. Out of scope: `loom curate` (it still calls `claude`), search, past history, prompts.

## Current gaps

| # | Gap today | Evidence |
|---|---|---|
| G1 | Three clients can look up; only Claude Code sessions are captured. No schema of Codex or Antigravity exists here, and the Claude Code schema does not describe compaction | [compatibility](../docs/CLIENT-COMPATIBILITY.md), `transcript_adapter.py`, `contract/SCHEMA.md` |
| G2 | Queue, `failed/`, stored summaries and attention use the session id alone, so two clients with one id share a marker | `sweep.py`, `undelivered.py`, `test_adapter_eligibility_sim.py` |
| G3 | The pointer does not check the text before it. After 5 lines are read, a rewrite to 2 lines moves the pointer back to 2 with no error; a rewrite to 6 gives only line 6 | `read_delta`, run on synthetic files |
| G4 | Consent has one `state` for each project, with no client. Each machine serves one Claude directory | `projects_local.py`, DESIGN §4.1 |
| G5 | The executor is always `claude`. If it is absent, or refuses for quota (only `exit=<n>`), the marker parks after 3 attempts. No daily call limit or input limit exists | `run_claude`, `_process_marker`, `_handle_pipeline_failure` |

## Proposed flow

A **source** is one client plus one profile. The person adds each one; Loom never enables one that it discovers.

1. **Find.** The sweep lists settled sessions (R2.1, 30 min). An end hook is an addition that needs evidence.
2. **Gate.** Not Loom's own session; exactly one project; registered; consent for this source (D1, D9, I1).
3. **Read.** The reader gives the finished turns after the checkpoint, or one exact error.
4. **Redact, summarize, scan, post.** DESIGN §4.2 steps 5b to 9, with the executor of this source.
5. **Settle.** The checkpoint moves only after `201`, `409`, `NO_ENTRY`, quarantine or nothing to capture (I2).

## Design sketch

```python
class Turn:        id: str; role: str; text: str; at: datetime   # id and time come from the client
class Checkpoint:  position: str; last_turn_id: str | None; prefix_sha256: str  # position: reader only
class Reader:      sessions() -> refs; read(ref, after: Checkpoint | None) -> turns, checkpoint, held
class Executor:    run(prompt, text, model) -> str               # or ExecutorError(kind, reset_at)
```

- **Reader:** one module in this repository holds all knowledge of one format (DESIGN §9). No format is guessed.
- **Executor:** the default is the client of the source, in the same profile, which Loom passes explicitly. The
  person can select another for one source, with a new consent. **Loom never changes executor or model itself.**
- **Profile id:** `loom source add` makes a random id and saves it in `source.json`. It does not come from a path,
  account or machine name, and it stays the same if the person moves the profile. Paths and labels stay local.
- **Identity:** a new source posts `session_id` = `<client>:<profile id>:<session>`, each part escaped, and adds
  `:<turn>` in `covered_from` and `covered_to`. Before the first turn, `covered_from` ends in `:start`, not null.
  So `content_hash`, with the same formula, separates clients, profiles and sessions even when turn ids repeat.
  The Claude Code profile served today keeps its values, so a repeated entry still gives `409` (I6).
- **Consent:** the project's record in `projects_local.json` gains `"sources": {"<client>:<profile id>": {"state",
  "since", "executor"}}`. The existing `state` covers only the Claude Code profile served today.
- **Local files:** that profile keeps every path: **no migration**. Each new source has
  `~/.loom/sources/<client>-<profile id>/`: queue, `failed/`, `undelivered/`, state. Its markers never go in
  `~/.loom/queue/`, where an older client could read one as a Claude Code transcript and delete it.
- **Rollback:** an older client ignores `sources/`, so the markers wait. Its `loom enable` or `loom disable` can
  erase the `sources` consents, so absent consent **keeps** a marker; only an explicit "no" drops it. The marker
  holds its `since`, and at the next consent the person includes or discards the waiting turns. The older client
  ignores a quota pause: it can park a Claude Code marker in `failed/`, as today, but not lose it.
- **Install:** the installer sets up only the selected clients. Without Claude Code it needs no `claude` and
  writes nothing in `~/.claude`. The scheduled pass and `loom doctor` use the executors of the added sources.
- **Extension boundary:** D21 extends the server only; D23 runs after an entry is stored. Readers see text
  before redaction and executors send it to a provider, so plugins can add neither.

**Release gates.** Each client passes these alone, on named versions, before `loom source add` accepts it. If a proof
fails, only that client waits and the owner gets the evidence. Claude Code needs the quota and sign-in part of R2.

| Gate | Proof required for Codex, and separately for Antigravity |
|---|---|
| R1 Reader | an approved schema with a synthetic recorded session: location, version, turn id, time, project directory, open turns, compaction, copied turns, and a local sign that the signed-in account changed |
| R2 Executor | the safeguards of `contract/FLAGS.md`: text by stdin; no tools, file reads or network for the model; no hooks, plugins or project instructions; neutral directory; its own session recognized; exact quota and sign-in failures |
| R3 Core | E1 to E12, and the matrix rows whose clients have passed R1 and R2 |

## Examples (each is a proposed test)

| # | WHEN | THEN |
|---|---|---|
| E1 | a session dies with no end event | the sweep queues it after 30 min; a second sweep adds nothing |
| E2 | the last turn is open or half written | the reader holds it; the next pass reads it once |
| E3 | the pass dies after the `201` of a first delta, before the checkpoint | the next pass posts the stored summary with the same `:start` hash, gets `409` and makes no model call |
| E4 | compaction adds a record and keeps the old turns | the record is not a turn; only new turns are captured |
| E5 | compaction or an edit changes text before the checkpoint | nothing is sent; `history_changed`; the checkpoint stays |
| E6 | a client copies old turns to a new session | the reader marks the copies and the core leaves them out |
| E7 | two clients, or two profiles of one client, have session `s1`, turn `1` and the same text | two markers, two hashes, two entries |
| E8 | only one Codex profile has consent, at 10:00 | another Codex profile gives nothing, also in `all_registered` mode; turns before 10:00 are never summarized |
| E9 | the account of a profile changes, or its executor is not the one in the consent | the source pauses until a new consent |
| E10 | a session ran with `LOOM_SUMMARIZER=1`, or in `LOOM_HOME` | it is never queued, even if `LOOM_HOME` is inside a registered repository |
| E11 | the Codex executor reports quota | no Codex call until its reset time (if unknown, until the person runs `loom source resume`) and no attempt counted; other sources continue with their own executors |
| E12 | upgrade, rollback, old `loom disable`, new upgrade | every new-source marker is still there; nothing is sent before a new consent |

### Exact errors

| Condition | Action and detail, in the log and `loom status` (never session text) | Marker |
|---|---|---|
| source not usable, or consent absent for a queued marker | `paused_source source=<key> reason=unsupported_version\|root_missing\|profile_changed\|no_consent\|executor_not_consented` | kept, no attempt |
| wrong shape, or a turn with no id or time | `kept_adapter_error` (exists today) | `failed/` after 3 attempts |
| E5, session file gone, or input over the limit | `failed_parked` + `history_changed`, `input_absent` or `input_too_large chars=<n> limit=<n>` | `failed/` at once |
| no project, or more than one | `withheld_ambiguous_project roots=<n>` | not queued |
| executor absent or not signed in | `paused_executor source=<key> reason=absent\|auth` | kept, no attempt; after `auth`, the person runs `loom source resume` |
| quota, or daily limit | `paused_quota source=<key> reset=<time\|unknown>`, or `paused_budget calls=<n> limit=<n>` | kept, no attempt |

**Cost stops.** Today the sweep alone allows 960 calls a day (10 for each 15 min pass). Each new source needs a limit
of calls for each UTC day and of input characters for each call before it is enabled. Loom counts a call **before** it
starts. No call tests whether quota is back. An unknown failure keeps its 3 attempts (P4).

## Acceptance matrix

Offline: temporary home, synthetic sessions, fake server and executables. An executable that must not run fails the
test. The target is complete when all seven rows pass with released clients; invented formats prove the **core** only.

| Install | Capture today | Target: source → executor | Must also hold |
|---|---|---|---|
| A1 Claude Code | yes | Claude Code → `claude` | same files, hashes and posted bytes as today |
| A2 Codex | none, lookup only | Codex → `codex` | no `claude` or `agy` on the machine |
| A3 Antigravity | none, lookup only | Antigravity → `agy` | no `claude` or `codex` on the machine |
| A4 Claude Code + Codex | Claude Code only | each → its own | quota of one does not stop the other |
| A5 Claude Code + Antigravity | Claude Code only | each → its own | quota of one does not stop the other |
| A6 Codex + Antigravity | none, lookup only | each → its own | no `claude`; the same ids stay separate |
| A7 all three | Claude Code only | each → its own | one is removed or paused; two continue |

## Original decision list (see decision log below)

† changes a shared contract (AGENTS.md rule 13, DESIGN §12.1) and waits for approval.

- **D-1 † Consent** for each client, profile and executor (amends D9). `loom check` answers `enabled` if any source is.
  Plain `loom enable` still means Claude Code; with no Claude Code it asks for a source. Recommended: yes.
- **D-2 † Evidence:** who records R1 and R2, on which versions, with a test account.
- **D-3 † Native executors:** approve `codex` and `agy`, each when its R2 passes (amends D5, §5, §12.1 and `FLAGS.md`).
  D23 `run_model` then uses the executor of the entry's source. Recommended: yes, one approval for each.
- **D-4 † Identity, layout and errors:** the namespace (no API change), `sources/`, and the new error rows, with the
  quota and sign-in rows also for Claude Code. Recommended: yes.
- **D-5 Limits:** the default numbers. This repository has no usage data, so this brief proposes none.
- **D-6 † G3 in Claude Code:** a prefix check adds a field to `state.json`. Recommended: a separate change.

## Decision log and implementation scope

2026-12-29 · D-1 and D-4 approved for separate source consent, identities and queues.
D-3 approved only after version-specific proof. D-2 allows a bounded synthetic
check only after isolation and protected input are proven. D-5 and D-6 remain open. Defaults are no real adapters, no implicit limits and
no change at all to the original Claude Code profile. No new CLI, installer,
scheduler or old checkpoint changes in the offline engine slice. Appetite one iteration.

## Test seams and design clarifications

Use a Python interface in loom.portable for E1–E12. Tests inject normalized sessions,
a fake external model and delivery endpoint. No installed plugin or customer setting
can select those fakes. A session supplies its id, roots, account marker, settled time,
summarizer and own-directory exclusions and ordered turns (including copied and
completed flags). Ignore non-turn records. Stop at an incomplete turn. Check the
prefix over canonical ordered normalized turns including id, role, time, text and
copied flag, never byte offsets. Hold parked sessions until explicit recovery.
No automatic checkpoint reset.

Use UTF-8 percent escaping of each identity component with no safe separators.
Use ':turn:' before an escaped turn id and reserve ':start' for the initial boundary.
Explicit test inputs supply profile ID, expected opaque account marker, since time,
executor (client, profile and model), daily call and input limits as positive integers.
Compare consent to the actual profile, account and executor on every pass including
replay. A source must never inherit consent from another. All simulated state goes
under a temporary home. Use a single writer per home. Data layouts here remain
private to the offline engine pending native evidence.

## Progress
2026-12-29 · Native R1/R2 and live A1–A7 still outstanding.

Use one resolved root with a registered canonical project supplied by the caller.
Withhold two roots even for the same project. Simulate loss of consent in E12.
Actual downgrade and real client registration remain open release checks.

## Offline implementation record

The engine binds queued and continued work to its original canonical project. WHEN
the root now resolves to a different project THEN the marker waits, even if both
projects have consent. Test: test_pending_work_does_not_follow_the_session_to_another_project.

WHEN a person refuses capture and later asks to include waiting work THEN turns
from the disabled interval stay out. Test: test_include_waiting_never_includes_turns_during_refusal.
WHEN permission changes while preparing a summary THEN discard the in-flight
result and reevaluate the time window before another attempt. Test:
test_new_consent_during_summarization_invalidates_the_old_result.

The Python engine keeps source consent in the source directory. Native formats,
executors, CLI and scheduler wiring, extract and plugin delivery, and actual downgrade
behavior remain outside this offline slice. Recovery after a lost consent file
or an uncertain delivery is documented below.

## 2026-12-29 · Native qualification and recovery

Status: agreed for independent qualification and offline recovery. One iteration.
Use synthetic profiles and the installed CLI's own schema, help or isolated local
protocol. Avoid inferred formats and personal history. For each client, test
the R1 and R2 requirements separately and report versioned evidence. WHEN even
one required capability lacks proof THEN keep all capture for that client disabled.
Test: per-client qualification tests. A partial normalized reader can be exercised
only on documented synthetic data. Connect a real reader and executor only after
R1–R3 pass. Leave Claude Code unchanged. No uploads, migrations or live fallback.

WHEN a person discarded a waiting range and later loses the consent file THEN
including pending work must still respect that cutoff. Test: test_discard_survives_loss.
WHEN a pending delivery may have reached the server and a later consent cuts
through the range THEN hold it without submitting either overlapping version.
Allow explicit reconciliation of a confirmed receipt or confirmed missing delivery.
Test: test_uncertain_overlap. A complete exclusion of the old interval still discards
it. A fully authorized retry retains the same hash. Keep decisions and state local.
Do not infer success, disclose excluded text, or broaden an earlier permission.
Rollback keeps the old client isolated. No ambiguous range is sent automatically.

## Qualification record

Both [Codex](../docs/qualification/codex.md) and [agy](../docs/qualification/agy.md)
remain disabled for capture and execution. Neither met the prerequisites for
a live check. The Codex normalizer accepts synthetic protocol objects only in
tests. No client is registered by these checks.

The offline engine keeps a revision and a time limit in `cutoffs.json`.
This file never grants access. Missing or mismatched records, including grants
from an earlier offline layout, require fresh consent. Losing `consents.json`
alone cannot undo a discard. The recovery guarantee assumes the cutoff survives.

When a new window overlaps an uncertain delivery, the engine reports
`paused_delivery`. Use `pending_delivery(key, session_id)` to obtain the hash.
Only after independently verifying receipt or absence for that exact hash,
call `resolve_delivery(key, session_id, content_hash, received=True)` for receipt
or pass `received=False` for confirmed absence. An unknown outcome must wait.
These are Python methods. There is no receipt lookup API or recovery CLI.
Refusal deletes prepared text while retaining enough metadata to check the
receipt. A later pass that excludes the entire range can clear the hold.

## Open decisions
A version with incomplete proof remains unqualified. New transcript contracts
and live activation require separate recorded evidence before release.

## Follow-up checks

The [Codex profile experiment](../docs/qualification/codex-profile.md) demonstrates
stdin and isolation in a synthetic setup with a clean profile and an altered
catalog. Real account isolation and reliable session and quota errors remain
unproven. The [agy history check](../docs/qualification/agy-history.md) stops at
authentication before receiving replay events. Neither source can be enabled.

The seven source subsets in test_simulated_sources_resume_independently_with_matching_ids
exercise the offline engine with fake readers and executors, a shared profile
name and a shared session ID. Each source processes the first 100 and only the
next 50 after resume. This covers neither installation nor native capture.
