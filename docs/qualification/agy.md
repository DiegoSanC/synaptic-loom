# Antigravity CLI (`agy`) 1.6.5: offline qualification

Result on 2026-12-29: **NOT QUALIFIED**. R1 and R2 are both blocked, each for its own reasons.
Loom must not capture `agy` sessions or use `agy` as an executor. Requirements:
[portable capture design](../../changes/2026-12-29-portable-client.md) and
[`contract/FLAGS.md`](../../contract/FLAGS.md).

## Repeat the check

```bash
python tools/qualify_agy.py            # this report, for the installed build
python tools/qualify_agy.py --json     # the same, for a program
```

Exit code 0: both gates passed. 1: blocked. 2: the check could not run. It needs macOS
(`sandbox-exec`) and takes about one second. For a build that nobody reviewed, each requirement
is `unverified`: review it, then update `CLAIMS` and the `REVIEWED_*` values in the tool.

## What the check does

- It runs `--version`, `--help`, `changelog`, `login --status` and the help of `acp`,
  `conversations`, `login` and `usage`. It sends `initialize` and `session/list` to the local ACP
  server. It sends no prompt and starts no sign-in.
- The profile is empty and temporary, and the check removes it. The client inherits no
  environment variable. It cannot read the data of the user's home, write outside the profile,
  look up the Keychain service or connect outside the machine. Only the ACP server gets loopback.
- The guides are the files that the client writes in the empty profile when its server starts.

`partial`: the vendor documents a part. `against`: the vendor documents the opposite.
`missing`: there is no usable statement. Only `proven` passes a gate, and nothing here is
proven. The changelog in this build ends at 1.6.4, so it does not describe 1.6.5.

## Why there is no reader

The client gives no history that Loom can use without a guess:

| Interface | Why it is not enough |
|---|---|
| `transcript.jsonl` | the guides give a path and no definition of the records |
| `trajectory()` step (`index`, `type`, `status`, `text`) | it exists only inside a model turn, and has no time |
| `ConversationService` | it documents metadata of a conversation, and no turns |
| ACP `session/load` | the server offers it, but answers `Authentication required` with no sign-in |

`loom.portable.Turn` needs an id and a time from the client. No documented interface gives both,
so `client/loom/portable_agy.py` does not exist and no fixture imitates the format.

## What would unblock it

1. **R1:** the vendor's schema of the transcript records or of the `session/load` replay, with
   the version it applies to. Then a synthetic session recorded with a test account.
2. **R2:** an option that removes all tools, hooks, plugins and rules for one run. Then runs with
   a test account and planted secrets, hooks and rules, and the exact sign-in and quota errors.
3. **Both:** D-2 permits synthetic live checks only after isolation and protected input
   have been demonstrated independently. These prerequisites remain unmet.

## Input transport

The [headless CLI guide](https://antigravity.google/docs/cli/headless/) documents
one user message per line on stdin with `--input-format stream-json --output-format stream-json`.
This supplies the message shape missing from local help. It does not establish how the
client handles the text after reading it, or whether tools and rules are disabled.
The report below records only what the installed build exposes locally.

## Recorded output

Build: sha256 `23261008e761db731c5537785fbd0352fa2b90bef97f63668d7b37a6f9d63b3b`. Reviewed build: yes.

### R1 Reader: blocked

| Requirement | Status | Local evidence | Missing proof |
|---|---|---|---|
| `recorded-session` | missing | guide/skills/run-workflow/SKILL.md: “`trajectory()` only returns steps before the `run_workflow` call started”<br>guide/skills/conversations/SKILL.md: “Reads a single conversation's metadata, user annotations, and current run state.”<br>acp/session-list: “Authentication required” | A vendor schema of the records in transcript.jsonl, or of a session/load replay, and a synthetic session recorded with it. The guides name the file and do not define its records. The one documented step record exists only inside a model turn. |
| `location` | partial | guide/plugins/swarm/sidecars/swarm_board/README.md: “`<appData>/brain/<memberConv>/.system_generated/logs/transcript.jsonl`”<br>guide/skills/agy-customizations/docs/hooks.md: “The `transcriptPath` and `artifactDirectoryPath` are product-specific.” | A vendor statement that this path holds every CLI session and stays stable. It comes from the README of a built-in plugin. |
| `format-version` | missing | none | A version mark in the records, or a rule that ties the format to the CLI version. |
| `turn-id` | partial | guide/skills/run-workflow/SKILL.md: “`index` (`int`): 0-based step index.”<br>changelog: “attaching step-keyed `messageId` values to `agent_message_chunk`” | An id for each turn that stays the same after a rewind, a fork and a compaction. A step index is a position, and messageId exists only in the signed-in ACP stream. |
| `time` | missing | guide/skills/conversations/SKILL.md: “`updateTime` (`string`): RFC 3339 timestamp of the last update.” | A time with a zone for each turn. Only the whole conversation has documented times. |
| `project-directory` | partial | guide/skills/agy-customizations/docs/hooks.md: “"workspacePaths": ["/path/to/workspace"]” | The project directories in the saved session. They are documented only as the input of a live hook. |
| `open-turns` | partial | guide/skills/conversations/SKILL.md: “`runState` (`string`): `"RUN_STATE_IDLE"`”<br>changelog: “pre-existing partial tails heal automatically” | A mark on each saved turn that says it is complete. The documented states are for the whole conversation in a running server, or for a live hook. The vendor reports cut records that it repairs later. |
| `compaction` | partial | changelog: “Added the `/compact` command to compact the conversation on demand”<br>help/conversations: “Shrink idle conversations, keeping the originals as backups” | The record that a compaction adds, and proof that the earlier turns stay as they were. A second command rewrites saved conversations. |
| `copied-turns` | partial | changelog: “letting clients branch an existing conversation into a new active session” | A mark on the turns that a fork copies, and the id of the session they come from. |
| `account-change` | missing | help/login: “Check current authentication status and exit (0 if signed in, 1 otherwise)” | A local, opaque mark of the signed-in account. The status command tells only whether someone is signed in. |

### R2 Executor: blocked

| Requirement | Status | Local evidence | Missing proof |
|---|---|---|---|
| `stdin-text` | partial | help: “stream-json reads one NDJSON message per line from stdin and runs a turn for each”<br>changelog: “no longer reading stdin when a prompt is provided via a flag” | The shape of one input message, and a run that shows the text arrives only by standard input. With the prompt in a flag, the client does not read standard input. |
| `no-tools` | missing | guide/skills/migrate-agent-settings/SKILL.md: “an omitted `tools` gets only a small read-only default set” | An option that removes every tool, and a run where the model fails to read a planted secret. A custom agent has a tool list, but no guide says that an empty list means no tools. |
| `no-file-access` | missing | help: “Run in a sandbox with terminal restrictions enabled” | An option that stops file reads, and a run that proves it. The sandbox option documents only terminal limits. |
| `no-network` | missing | none | An option that stops network use by the model, separate from the connection to the provider, and a run that proves it. |
| `no-hooks` | missing | guide/skills/agy-customizations/docs/hooks.md: “Set `"enabled": false` at the hook level” | One option that stops all hooks of a run, and a planted hook that does not start. Hooks are disabled one at a time, in the file that defines them. |
| `no-plugins` | missing | guide/skills/agy-customizations/docs/plugins.md: “Most discovered plugins are **enabled by default**”<br>help: “Disable slash command and skill expansion in print mode” | One option that stops all plugins of a run, and a planted plugin that does not load. |
| `no-project-instructions` | partial | guide/skills/agy-customizations/docs/rules.md: “The system walks up from the current working directory to the repository root and loads these files.” | A run in the neutral directory that shows no rule file reached the model. No option disables rules. |
| `neutral-directory` | partial | guide/skills/agy-customizations/docs/rules.md: “They apply to the directory they reside in and all its subdirectories.” | A summarizer run from an empty directory outside a repository. This check starts the client in one, but runs no model. |
| `separate-profiles` | against | changelog: “concurrent OAuth token refreshes on macOS across `agy`, `agy acp`, and the Antigravity desktop app signing out other sessions”<br>changelog: “the shared Keychain entry”<br>help/acp: “Path where Gemini files are stored (default .gemini)” | Two profiles that hold two accounts at the same time. On macOS the sign-in is in a Keychain entry shared with other Antigravity apps, so another HOME does not prove another account. |
| `own-session` | partial | changelog: “Unresumed headless runs are now also always excluded from `@conversation:` completions, `session/list` in `agy acp`” | A mark in the saved session that identifies a Loom run. The client hides headless runs from some lists and still saves them. |
| `sign-in-failure` | partial | login-status: “exit=1”<br>login-status: “not signed in”<br>acp/session-list: “"code":-32000” | The exit code and text of a print run with no sign-in, or with an expired one. Only the status command and the ACP server were checked here. |
| `quota-failure` | partial | changelog: “the CLI now prints a structured `AGY_ERROR: {...}` JSON line on stderr”<br>changelog: “exits with code `3` instead of `1`” | The exact AGY_ERROR line for quota, with its field names and reset time. The vendor documents one exit code for all model failures. |
| `no-silent-fallback` | partial | changelog: “Fixed print mode silently downgrading to the default model when --model cannot be resolved by hard-failing”<br>changelog: “by falling back to an available default model” | A run that shows the model that answered is the model that was asked for, also after a capacity error. |
