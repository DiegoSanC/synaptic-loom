# Codex: offline qualification

**Codex CLI 0.180.0, checked on 2026-12-29 on macOS (arm64): R1 blocked, R2 blocked.** Loom captures
nothing from Codex, and no source uses it.

The gates are in the [portable client brief](../../changes/2026-12-29-portable-client.md) ("Release
gates") and in [FLAGS.md](../../contract/FLAGS.md) ("Additional executors").

## Run it again

```bash
python tools/qualify_codex.py            # Markdown; --json for JSON
LOOM_QUALIFY_CODEX=1 python -m pytest client/tests/unit/test_qualification_codex.py
```

Exit code: 0 both gates passed, 1 blocked, 2 the check could not run. The second command also
compares the report below with the installed version, and the synthetic threads of the tests with
its schema. Without the variable, the tests do not start Codex.

The client runs with an empty temporary profile and no inherited variable. A macOS sandbox denies
the network, the keychain and the person's home. On another system the tool stops with exit code 2.

## Report

`proven`: seen on this version. `declared`: the help or the official schema says it, and nothing
showed it. `failed`: what was seen or declared contradicts the requirement. A gate needs `proven`
in every row.

<!-- report -->
Codex CLI 0.180.0

| Gate | Result |
|---|---|
| R1 | blocked |
| R2 | blocked |

| Gate | Area | Requirement | Status | Evidence | Missing proof |
|---|---|---|---|---|---|
| R1 | reader | schema | declared | the export has `thread/list`, `thread/read`, `thread/turns/list`, and the normalizer knows every item type | The owner's approval of this schema (the help marks the app-server experimental), and a synthetic recorded session read through it. |
| R1 | reader | location | declared | the server names the given empty `CODEX_HOME` and lists no thread | A recorded session, listed by its own profile only. |
| R1 | reader | version | proven | installed 0.180.0; the normalizer is for 0.180.0 |  |
| R1 | reader | turn id | declared | `Turn.id` (required) | The same turn and item ids in two reads, after a restart and a resume. |
| R1 | reader | time | declared | `Turn.startedAt` (optional, nullable); `Turn.completedAt` (optional, nullable); `Thread.updatedAt` (required) | A start time in every turn of a recorded session. |
| R1 | reader | project directory | declared | `Thread.cwd` (required) | What a thread reports when it works in more than one directory: the stable schema shows one. |
| R1 | reader | open turns | declared | `Turn.status` (required); `Turn.itemsView` (optional); `TurnStatus` has `inProgress`; `TurnStatus` has `interrupted` | What a second process reads while another one runs the turn. |
| R1 | reader | compaction | declared | `ThreadItem` has `contextCompaction` | A compacted session that still returns its old turns. |
| R1 | reader | copied turns | unproven | `Thread.forkedFromId` (optional, nullable); `Thread.parentThreadId` (optional, nullable) | A mark on each copied turn, or proof that copies keep the ids of the original. The schema marks only the thread. |
| R1 | reader | account change | unproven | `Account.userId` (optional, nullable) | A mark that is always there. With no sign-in the server gave no account; an API key account has no id in the schema. |
| R2 | transport | text by stdin | declared | in the `exec` help: `instructions are read from stdin` | A run of `exec` in which a planted text arrives by stdin and is in no argument. |
| R2 | isolation | neutral directory | declared | in the `exec` help: `--cd`, `--skip-git-repo-check` | A run of `exec` in an empty directory that is not a repository. |
| R2 | isolation | no tools | failed | with 81 features off, the prompt still offers: functions.exec (apply_patch, list_mcp_resource_templates, list_mcp_resources, read_mcp_resource, clock__curr_time); functions.wait; functions.request_user_input_async; functions.send_message_to_user_async; collaboration.followup_task; collaboration.interrupt_agent; collaboration.list_agents; collaboration.send_message; collaboration.spawn_agent; collaboration.wait_agent | A way to run `exec` with no tool, and a run that cannot return a planted file. `debug prompt-input` is not `exec`. |
| R2 | isolation | no file reads | unproven | the help of `--sandbox` names no mode that stops reads | A run that cannot return a planted file. |
| R2 | isolation | no network for the model | declared | in the `exec` help: `--sandbox`, `--web-search` | A run that cannot reach a local port, with web search off. |
| R2 | isolation | no inherited instructions | failed | with `project_doc_max_bytes=0`, the rendered prompt still has the planted `AGENTS.md` of: user | A run of `exec` with planted instructions in the profile and the directory. |
| R2 | isolation | no hooks, rules or plugins | declared | `--ignore-rules` in the `exec` help: yes; features to switch off: `hooks` yes, `plugins` yes | A run of `exec` in which a planted hook and a planted plugin stay silent. |
| R2 | isolation | own session recognized | declared | in the `exec` help: `--ephemeral`, `--thread-source` | A run that leaves no session, or one that `thread/list` returns with the given source. |
| R2 | isolation | separate profiles | unproven | `CODEX_HOME` selects the profile of the app-server | Two signed-in test profiles, each used by its own `exec` only. |
| R2 | failures | sign-in failure | declared | `login status` exits 1 in an empty profile; schema code `unauthorized`: yes | The exit code and output of `exec` when signed out and when the sign-in expired. |
| R2 | failures | quota failure | declared | schema code `usageLimitExceeded`: yes; reset time: `RateLimitWindow.resetsAt` (optional, nullable) | The exit code and output of `exec` at the limit, with the reset time. |
| R2 | failures | no silent fallback | unproven | the schema has `model/rerouted`: the server can change the model in a turn | A run that reports the model that answered, and fails if it is another one. |
<!-- /report -->

## R1: what exists and what stops it

The app-server protocol has a structured history: `thread/list`, `thread/read` and
`thread/turns/list`, in the schema that the client exports without `--experimental`. The help marks
the app-server itself `[experimental]`. `client/loom/portable_codex.py` turns those objects into
the turns of `loom.portable`. Nothing loads it, and it opens no file and no process. The JSONL files
on disk have no exported schema (`Thread.path` is "[UNSTABLE]"), so Loom does not read them.

| Input | Result |
|---|---|
| user and agent messages | one turn each; id `<turn id>/<item id>`; time `Turn.startedAt` |
| other known items, compaction included | a record, not a turn |
| `inProgress`, or stopped with no `completedAt` | held, with all that follows |
| no id, no start time, items not loaded, wrong order, unknown type | `AdapterError` with a position and no text |
| a forked or child thread | `AdapterError`: the schema does not mark the copied turns |

Do these before R1 can pass:

1. The owner approves this schema, and a test account records a synthetic session.
2. Read that session twice, after a restart, a resume, a compaction and a fork. Compare the ids.
3. Read it from a second process during a turn.
4. Find a mark of the account that is always there. `userId` can be null, and an API key has none.

## R2: what stops it

- **Tools.** The tool passes `--disable` for every feature that is on and not marked `removed`, except
  `incremental_tools`. The rendered prompt still offers `exec` with `apply_patch`, and tools that start
  other agents. `incremental_tools` only removes the list from the prompt that is printed: that is not
  proof that the tools are gone.
- **Instructions.** `project_doc_max_bytes=0` removes the `AGENTS.md` of the directory. The one of
  the profile stays.
- **Transport.** The offline tool checks the stdin option in help. A separate local experiment
  exercised it with synthetic input, as described below.
- **Failures.** The schema has codes for quota and sign-in. The output of `exec` for them is unknown.

`debug prompt-input` rendered these prompts. It is not `exec`, so it can show a problem and cannot
prove a safeguard. The automated check makes no model request.

### Separate local experiment

A loopback HTTP stub received the synthetic stdin marker from `exec` in an empty temporary
profile with planted instruction files. The request had no authorization header. That experiment inspected
only the top-level `tools` field. An empty field does not establish isolation because
`input` can contain an `additional_tools` item. See the [isolated profile
check](codex-profile.md) for the full check and its limitations. With `--ignore-user-config`, `--ignore-rules` and
`project_doc_max_bytes=0`, the project marker was absent, but the marker from
`CODEX_HOME/AGENTS.md` still reached the stub. The stub returned an error without inference.
This blocks execution in a profile with its own instructions. A clean profile would need
its own qualification before use.

## A request to avoid

`thread/start` tried to open the connection to the model endpoint (`failed to connect to Responses
WebSocket`) with no turn and no sign-in. The sandbox stopped it. This was seen once, by hand, and the
tool does not repeat it. A reader must use only the calls that list and read. With an empty profile,
those logged no connection attempt; a profile with a sign-in was not tried.

## Decisions for the owner

- **Turn identity.** One Codex turn holds several messages, and Loom's turn has one role. The id
  above is a proposal. If item ids change between reads, the core stops with `history_changed`.
- **Time.** The history gives one time for each turn, so its messages share the start time. A turn
  that starts before the consent stays out completely, also what was added to it later.
- **A stopped turn with no end time** can hold a session for ever. The other choice can capture a turn
  that is not finished.
- **More than one directory.** Only the experimental schema has `environments`. The normalizer uses
  them when they are there, and the core then withholds the session. A reader on the stable schema
  cannot see the second directory.
- **Same profile.** The brief runs the executor in the profile of the source. Then the `AGENTS.md` of
  that profile reaches the summarizer. A separate profile needs its own sign-in.
