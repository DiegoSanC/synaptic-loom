# Portable client: Claude Code, Codex and Antigravity CLI, alone or together

Date: 2026-12-29 · Status: **proposed design; nothing here is built or approved**

Goal: capture sessions from any of the three clients, with one approved executor. "Today" is commit `d5ba68f`.

## Current gaps

The three clients share lookup; only Claude Code has [capture](../docs/CLIENT-COMPATIBILITY.md) (DESIGN §4, §7).

| # | Gap today | Evidence |
|---|---|---|
| G1 | One format can be read. No schema of Codex or Antigravity exists here, and the Claude Code schema does not describe compaction | `transcript_adapter.py`, `contract/SCHEMA.md` |
| G2 | Queue, `failed/`, stored summaries and attention use the session id alone, so two clients with one id share a marker | `sweep.py`, `undelivered.py`, `test_adapter_eligibility_sim.py` |
| G3 | The pointer does not check the text before it. After 5 lines are read, a rewrite to 2 lines moves the pointer back to 2 with no error; a rewrite to 6 gives only line 6 | `read_delta`, run on synthetic files |
| G4 | Consent has one `state` for each project, with no client. Each machine serves one Claude directory | `projects_local.py`, DESIGN §4.1 |
| G5 | The executor is always `claude`. If it is absent, or refuses for quota (only `exit=<n>`), the marker parks after 3 attempts. No daily call limit or input limit exists | `run_claude`, `_process_marker`, `_handle_pipeline_failure` |

Out of scope: `loom curate` (it keeps its own `claude` call), search, past history and prompt changes.

## Proposed flow

A **source** is one client plus one profile directory, with a key: `claude`, `codex`, `codex-work`. The person
adds each source by name. Loom never enables a source that it discovers.

1. **Find.** The sweep lists settled sessions (R2.1, 30 min). An end hook is an addition that needs evidence.
2. **Gate.** Not Loom's own session; exactly one project; registered; consent for this source (D1, D9, I1).
3. **Read.** The reader gives the finished turns after the checkpoint, or one exact error.
4. **Redact, summarize, scan, post.** DESIGN §4.2 steps 5b to 9, unchanged, with one executor.
5. **Settle.** The checkpoint moves only after `201`, `409`, `NO_ENTRY`, quarantine or nothing to capture (I2).

## Design sketch

```python
class Turn:        id: str; role: str; text: str; at: datetime   # id and time come from the client
class Checkpoint:  position: str; last_turn_id: str | None; prefix_sha256: str  # position: reader only
class Reader:      sessions() -> refs; read(ref, after: Checkpoint | None) -> turns, checkpoint, held
class Executor:    run(prompt, text, model) -> str               # or ExecutorError(kind)
```

- **Reader:** one module in this repository holds all knowledge of one format (DESIGN §9). Tool text is cut to
  500 characters, as today. Claude Code keeps its adapter, line pointer and `state.json`.
- **Evidence gate:** a Codex or Antigravity reader does not start until the owner approves a schema file with a
  recorded synthetic session. It must show location, version, turn id, time, project directory, open turns,
  compaction, and turns copied to a new session. A missing item is a stop.
- **Identity:** a new source uses `<client>:<session>:<turn>` in `covered_from` and `covered_to`. `content_hash`
  holds no session and no client, so short turn ids could give a false `409`, which loses the entry. The formula
  and the Claude Code values do not change (I6).
- **Executor:** one for each install, named in the configuration. Only `claude -p --safe-mode --tools ""` has
  evidence (`contract/FLAGS.md`). Another needs equal proof: stdin, no tools, no reads, a neutral directory, and
  known quota and sign-in failures. **Loom never tries a second executor or model.**
- **Extension boundary:** D21 extends the server only; D23 runs after an entry is stored. Readers see text
  before redaction and executors send it to a provider, so plugins can add neither. `StoredEntry` is unchanged.
- **Local files:** Claude Code keeps every path, so **there is no migration**. A new source gets
  `~/.loom/sources/<key>/`: queue, `failed/`, `undelivered/`, state. Its markers never go in `~/.loom/queue/`,
  where an older client could read one as a Claude Code transcript and delete it.
- **Consent:** the project's record in `projects_local.json` gains `"sources": {"codex": {"state", "since",
  "executor"}}`. The existing `state` means Claude Code only.
- **Rollback:** the older client ignores `sources/` and captures Claude Code as before. Its `loom disable` also
  removes the other consents (the safe direction). Waiting markers continue after a new upgrade.

## Examples (each is a proposed test)

| # | WHEN | THEN |
|---|---|---|
| E1 | a session dies with no end event | the sweep queues it after 30 min; a second sweep adds nothing |
| E2 | the last turn is open or half written | the reader holds it; the next pass reads it once |
| E3 | the pass dies after the `201`, before the checkpoint | the next pass posts the stored summary, gets `409` and moves the checkpoint, with no model call |
| E4 | compaction adds a record and keeps the old turns | the record is not a turn; only new turns are captured |
| E5 | compaction or an edit changes text before the checkpoint | nothing is sent; `history_changed`; the checkpoint stays |
| E6 | a client copies old turns to a new session | the reader marks the copies and the core leaves them out |
| E7 | Codex and Antigravity both have session `s1` | two markers, two checkpoints, two entries; one failure does not affect the other |
| E8 | only `codex` has consent, at 10:00, in `opt_in` mode | `claude` and `codex-work` give `dropped_not_enabled`; Codex turns before 10:00 are never summarized. A new source needs consent in `all_registered` mode too |
| E9 | the executor is not the one in the consent | the source pauses until a new consent, because the text would go to another provider |
| E10 | a session ran with `LOOM_SUMMARIZER=1`, or in `LOOM_HOME` | it is never queued, even if `LOOM_HOME` is inside a registered repository |
| E11 | the executor reports quota | the pass makes no more model calls, counts no attempt and calls no other provider |

### Exact errors

Each is one log line and one `loom status` row. It holds keys and counts, never session text.

| Condition | Action and detail | Marker |
|---|---|---|
| unapproved version, absent directory, or E9 | `paused_source source=<key> reason=unsupported_version\|root_missing\|executor_not_consented` | kept, no attempt; other sources continue |
| wrong shape, or a turn with no id or time | `kept_adapter_error` (exists today) | `failed/` after 3 attempts |
| E5, or input over the limit | `failed_parked history_changed`, or `failed_parked input_too_large chars=<n> limit=<n>` | `failed/` at once |
| no project, or more than one | `withheld_ambiguous_project roots=<n>` | not queued |
| executor absent, not approved, or not signed in | `paused_executor executor=<name> reason=absent\|not_approved\|auth` | kept, no attempt |
| quota refused (recorded evidence only), or daily limit reached or not set | `paused_quota executor=<name>`, or `paused_budget calls=<n> limit=<n\|unset>` | kept, no attempt |

### Cost and quota stops

- Today 10 sweep markers for each 15 min pass allow 960 calls a day, plus hook markers.
- Proposed: a limit of calls for each UTC day, shared by all sources, and of input characters for each call.
  Loom saves the count **before** the call, so a crash cannot hide a call.
- With no limits set, new sources pause and Claude Code continues as today. After `paused_quota`, each later
  pass makes at most one trial call, which counts. Any other failure keeps its 3 attempts (P4).

## Acceptance matrix

Offline: temporary home, synthetic sessions, fake executables and server. The proposed columns have no tests yet.

| Install | Capture today | Proposed sources | Proposed executor |
|---|---|---|---|
| A1 Claude Code | yes | `claude`: same files, hashes and posted bytes | `claude` |
| A2 Codex | none, lookup only | `codex` | `paused_executor` until D-3 |
| A3 Antigravity | none, lookup only | `antigravity` | `paused_executor` until D-3 |
| A4 Claude Code + Codex | Claude Code only | two, each with its consent | `claude`, named in the Codex consent |
| A5 Claude Code + Antigravity | Claude Code only | two, each with its consent | `claude`, named in the Antigravity consent |
| A6 Codex + Antigravity | none, lookup only | two; the same id stays separate | `paused_executor` until D-3 |
| A7 all three | Claude Code only | three; one pauses, two continue | `claude`, named in both new consents |

A row passes when its examples hold, upgrade, rollback and new upgrade lose no marker, and removal of one source
leaves the others unchanged. An invented format tests the **core** only: A2 to A7 need approved schemas.

## Decisions pending owner approval

† changes a shared contract (AGENTS.md rule 13, DESIGN §12.1); its work does not start before approval.

- **D-1 † Consent** for each source and executor (amends D9). `loom check` answers `enabled` if any source is.
  Plain `loom enable` still means Claude Code. Recommended: yes.
- **D-2 † Evidence:** who records the Codex and Antigravity sessions, and with which versions.
- **D-3 † No Claude Code:** (a) A2, A3 and A6 wait, or (b) approve another executor after its proof (amends D5,
  §5, `FLAGS.md`) and decide what D23 `run_model` calls. Recommended: (a) first.
- **D-4 † Origin and identity:** an optional `client` field in `POST /api/entries` (today's server ignores it),
  and the `covered_*` values above for new sources. Recommended: yes to both.
- **D-5 † Error matrix and layout:** the new rows, also for Claude Code quota, and `sources/`. Recommended: yes.
- **D-6 Limits:** the two numbers. This repository has no usage data, so this brief proposes none.
- **D-7 † G3 in Claude Code:** a prefix check adds a field to `state.json`. Recommended: a separate change.
