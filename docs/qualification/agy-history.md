# Antigravity CLI (`agy`) 1.6.5: saved history, offline

Result on 2026-12-29: **BLOCKED**. No official local interface gives a saved session with a
stable message id and a time. Capture stays disabled, and there is no reader and no invented
fixture. This record continues [agy.md](agy.md), whose R1 and R2 results do not change.

## Repeat the check

```bash
python tools/probe_agy_history.py            # the tables below, for the installed build
python tools/probe_agy_history.py --json     # the same, for a program
PYTHONPATH="$PWD/client:$PWD" python -m pytest tools/qualification/test_agy_history.py
```

Exit code 1: blocked. 2: the check could not run. There is no exit code 0, because this tool
cannot supply the missing proof. The tests are opt-in and are not part of `make test`. For a
build that nobody reviewed, each row is `unverified`.

## What the probe does

- It uses the sandbox, the empty temporary profile and the review rules of `tools/qualify_agy.py`.
- It starts the local ACP server and sends five calls: `initialize`, one method that does not
  exist, `session/load` with no id, `session/load` with a synthetic id, and `session/list`.
- It does not sign in, send a prompt or read a user profile. It ends the client and removes the
  profile.
- The report holds error codes, known messages, a count and the reviewed quotations. Any other
  text of the client becomes `other text`.

## What the answers mean

| Probe | Answer | Meaning |
|---|---|---|
| `load-offered` | yes | the server says that it can load a session |
| `unknown-method` | -32601 Method not found | the refusal below is not a missing method |
| `load-without-id` | -32602 Missing sessionId | the server reads the input before it checks the sign-in |
| `load-synthetic-id` | -32000 Authentication required | the input is good, and the sign-in stops the call |
| `replayed-updates` | 0 | no message came before or after the refusal |

The changelog gives `-32002` for a session that does not exist. The probe gets `-32000` for one,
so the server checks the sign-in first. An empty profile cannot show a replayed message.

## Saved history and live streams

Only `session/load` is documented to replay a saved session. These interfaces are not history:

- `--input-format stream-json` reads new prompts from stdin, and each one starts a turn.
- `--output-format stream-json` gives the events of the current run. A resumed run prints only
  the new response.
- `session/resume` and `session/fork` open a session and do not replay it.

## Recorded result

| About | Question | Status | Missing proof |
|---|---|---|---|
| history | `replay` | partial | A replay of a synthetic session |
| history | `replay-schema` | missing | A vendor schema of the replay or of the transcript records, for a named version |
| history | `message-id` | partial | That a replay repeats the same `messageId`, also for user messages and after a rewind, a fork and a compaction. The vendor names only agent chunks |
| history | `message-time` | missing | A time with a zone on each replayed message. No local text documents one |
| not-history | `stream-json` | not-history | None: it cannot meet R1 |
| not-history | `resume-and-fork` | not-history | None: they cannot meet R1 |
| isolation | `customizations` | partial | What `--include-default-customizations` covers, and planted rules, hooks and plugins that do not load when it is false. Only `agy acp` has it |
| isolation | `plugins` | partial | An option for one run. `pluginControls.pluginsDisabled` belongs to an administrator and keeps the built-in plugins |
| isolation | `tools` | missing | An option that removes every tool, and a planted secret that the model fails to read |

The tool prints the quotation for each row. The changelog in this build ends at 1.6.4.

## What would unblock it

1. **The vendor** answers two questions: which schema and version apply to a `session/load`
   replay, and which field holds the time of each message. With no time, R1 stays blocked even
   if the replay works.
2. **The owner** chooses how to get a synthetic session. Neither option is approved here:
   - a test account, as D-2 of the [change](../../changes/2026-12-29-portable-client.md)
     describes, only after the isolation is proven; or
   - a synthetic API key and a model simulator on loopback. The changelog (1.1.13) documents
     `modelProvider: "gemini"`, `GEMINI_API_KEY` and `GOOGLE_GEMINI_BASE_URL`. Nobody tested
     whether this also opens `session/load`.
3. **Then a test** loads the same synthetic session twice, and again after a rewind, a fork and a
   compaction. It compares the ids of user and agent messages and looks for a time.
4. **For R2**, the vendor defines `--include-default-customizations` and gives an option that
   removes all tools. Planted rules, hooks, plugins and secrets then prove the effect.
