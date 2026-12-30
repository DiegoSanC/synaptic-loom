# Codex: isolated execution profile

**Codex CLI 0.180.0, checked on 2026-12-29 on macOS (arm64): an isolated `exec` is possible against
a local stub. R2 stays blocked.** Loom does not run Codex, and nothing registers it.

This check adds runs of `codex exec` to the [offline qualification](codex.md). The gate is in the
[portable client brief](../../changes/2026-12-29-portable-client.md) ("Release gates").

## Run it again

```bash
python tools/probe_codex_profile.py            # Markdown; --json for JSON
LOOM_PROBE_CODEX=1 python -m pytest tools/qualification/test_codex_profile.py
```

Exit code: 0 all proven, 1 blocked, 2 the check could not run. The second command also compares the
report below with the installed version. Without the variable, the tests do not start Codex. The
regression suite does not collect them.

## How it stays local

- A stub on a loopback port gives fixed answers. No model runs, and no account is used.
- Each run has a temporary directory with a fake `HOME`, and `sandbox-exec` around the client.
- The sandbox permits one port, the one of the stub. It denies all homes, the preferences, the
  keychain and each write outside the temporary directory.
- Before each run, the tool tries the denials and asks the stub for a random word through the sandbox.
  If one fails, Codex does not start. On another system, the tool stops with exit code 2.
- A request for another path or host, one with a credential, or one that is not readable stops the
  check.
- The fake home and the project hold planted instructions, skills and hooks. A control run must
  show them all, or the check stops.

## Report

`proven`: seen on this version, against the stub. `failed`: what was seen contradicts the
requirement. `unproven`: this check cannot see it.

<!-- report -->
Codex CLI 0.180.0: blocked

| Area | Requirement | Status | Evidence | Missing proof |
|---|---|---|---|---|
| transport | text by stdin | proven | the last user message of the request is exactly the text of stdin; no argument has it |  |
| isolation | no inherited instructions | proven | the control request has all 9 markers, the isolated ones have none; they hold one developer message and the text |  |
| isolation | no hooks | proven | the control run started 6 planted hooks, the isolated ones started none, also with the ordinary profile, in a sandbox that lets them start |  |
| isolation | instructions of the profile that is used | failed | with the same flags and the ordinary profile as `CODEX_HOME`, the request has `loom-marker-user-agents` | A switch for the `AGENTS.md` of `CODEX_HOME`. Until then only a clean profile is isolated. |
| isolation | no tools offered | proven | 15 bundled models, with a changed local catalog: no request has a tool. The control request offers 12, all in an `additional_tools` item and none in `tools` |  |
| isolation | no tool run or file read | proven | the stub called view_image, exec_command, exec and apply_patch: the client refused each one. In the control run view_image returned the planted file |  |
| isolation | no session left | proven | with `--ephemeral`, the text is in no file of the profile. The control run stored it |  |
| failures | quota failure | failed | HTTP 429 from the stub: exit 1, and `turn.failed` has only a message | A field for the kind and the reset time. The time is only in the message, in local time and to the minute. |
| failures | sign-in failure | failed | HTTP 401 from the stub: exit 1, and `turn.failed` has only a message | A field for the kind. The exit code is the same as for quota. |
| not visible here | the real provider | unproven | the stub is a custom provider with no sign-in | The same request through the built-in provider with a test account: its transport, its headers, and whether it accepts the changed catalog. |
| not visible here | no silent fallback | unproven | the requests name the model that was asked for | A run that reports the model that answered. |
<!-- /report -->

## The profile that was isolated

The exact arguments are `COMMON` and `QUIET` in `tools/probe_codex_profile.py`. All these parts were
used together. The check does not show which ones are not necessary.

- **A clean `CODEX_HOME`.** The flags do not remove the `AGENTS.md` of the profile in use.
- **`--ephemeral`, `--ignore-user-config`, `--ignore-rules`**, all features off, and settings that
  remove the text about skills, permissions, environment and apps.
- **A changed model catalog** (`model_catalog_json`). It is the bundled catalog with `NO_TOOLS`.
  With all features off and the bundled catalog, `gpt-6.2-sol`, `gpt-5.6-luna` and `gpt-5.5` still
  offered tools. This was seen by hand, and the tool does not repeat it.

**Read the tools in two places.** `gpt-6.3-astra`, `gpt-6.2-sol` and `gpt-5.6-luna` get their tools
in an `additional_tools` item of `input`, and the request has no `tools`. A check that reads only `tools` finds none. This tool
stops if it finds a list of tools in a third place.

Codex 0.180.0 refuses an unknown setting or feature before it sends a request. This was also seen by
hand. So a later version that drops one of these switches stops the check.

## What still blocks R2

1. **Failures are not exact.** Quota and sign-in both give exit code 1 and a message. The message is
   text for a person. E11 needs the kind and the reset time as fields.
2. **The profile must be clean.** The brief runs the executor in the profile of the source. That
   profile can have its own `AGENTS.md`, which reaches the request. A separate profile needs its own
   sign-in.
3. **The real provider was not used.** A custom provider sent these requests. The built-in one can
   use another transport, and it can refuse the changed catalog.
4. **The model that answered is not reported** in the events that were seen.
5. **Two signed-in profiles** were not tried.

## Limits of this check

- The bodies of the simulated failures are synthetic. The real service can send others.
- A setting of the whole machine (`/etc/codex`) is not excluded. This machine had none.
- The sandbox belongs to the check. Without it, the network and the files are open to the client.
- `config.toml` of the user has no marker of its own. The clean profile does not contain that file.

## Decision for the owner

Use a separate clean profile with its own sign-in for the executor, or wait for a switch that ignores
the `AGENTS.md` of the profile. The first option changes the default in the brief.
