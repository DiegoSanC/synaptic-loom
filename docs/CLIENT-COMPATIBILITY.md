# Client compatibility: lookup and feedback

Three clients can use the `loom` and `loom-feedback` skills. All three run the same command,
`~/.loom/venv/bin/loom`. **Loom captures sessions from Claude Code only.**
See the separate capture and execution checks for [Codex](qualification/codex.md)
and [agy](qualification/agy.md).

| | Claude Code | Codex | Antigravity CLI (`agy`) |
|---|---|---|---|
| Installed by | `client/install.sh` | `client/shared_skills.py install` | the same as Codex |
| Skills in | `~/.claude/skills` | `~/.agents/skills` | `~/.agents/skills` |
| Oldest version | not determined | not determined | 1.5.16 |
| When it looks | at the start of a task | when you ask | when you ask |
| Other directories it reads | not checked | `~/.codex/skills` | `~/.gemini/config/skills`, `~/.gemini/antigravity-cli/skills`, `~/.gemini/skills` |
| Skill of the same name there | not checked | `install` does **not** detect it | it wins, so `install` refuses |

## What the check proves

From the checkout, with the [development environment](../AGENTS.md#environment):

```bash
.venv/bin/python -m pytest client/tests/integration/test_client_compat.py \
  client/tests/integration/test_shared_skills.py
```

It needs no network, account or client. It runs the real installers in a temporary home and
proves that:

- each client's directories hold each skill once, and `remove` takes away only the shared ones;
- the frontmatter is within the limits of the validator that Codex ships;
- the three clients get the same `check`, `log`, `extract` and `feedback` commands;
- install, lookup, feedback and remove do not change your decision for a project: undecided
  stays undecided, and disabled stays disabled, with nothing captured.

**It does not start a client.** That each one loads the skills and follows them is not tested.

## Where the facts come from

Most were read from the text inside the programs, which were not run. The last one is from
Google's documentation:

- **Codex 0.180.0:** it names `.agents/skills` as the user's skills and `$CODEX_HOME/skills`
  (`~/.codex/skills`) as its own. The limits are those of its `skill-creator` skill: only known
  fields, a hyphen-case name, a description of at most 1024 characters with no `<` or `>`.
- **Antigravity CLI, changelog up to 1.6.3:** version 1.5.16 "added discovery of user-global
  skills in `~/.agents/skills`", "with skills in `~/.gemini` taking precedence on name
  collisions". Version 1.6.1 names `~/.gemini/config/skills` and
  `~/.gemini/antigravity-cli/skills`.
- **Antigravity CLI, `~/.gemini/skills`:** Google's
  [customization discovery](https://antigravity.google/docs/customization-discovery/?tab=cli)
  page gives it priority over `~/.agents/skills`.

A later version can change this. Read these facts again before you change `ROOTS` in the check
or `ANTIGRAVITY_OWN` in the script.

## Known gaps

- **Two copies in Codex.** With a `loom` skill in `~/.codex/skills` too, Codex has two skills of
  one name. Which one it uses is not known. Delete the copy that you made by hand.
- **Skills of a repository or a plugin.** `agy` prefers a skill of the same name in the
  repository's `.agents/skills`. The script does not look there or inside plugins.
- **Agent sandboxes.** The commands need the network and write access to `~/.loom`. Without the
  network and with no cached project list, `loom check` answers `unknown`. With the network but
  without write access, the commands can stop with a Python `PermissionError`.
- **No read-only consent.** `loom enable` also authorizes the capture of Claude Code sessions
  ([user guide](USER-GUIDE.md#shared-skills)).

## Capture from other clients: a simulation only

`client/tests/unit/test_adapter_eligibility_sim.py` holds scenarios for a possible future
adapter: a separate consent for each client, the same session id in two clients, replay and
resume, input that is absent, and a session with more than one project. Its sessions are
invented and describe no client's format. No product code uses it, and its rules are a proposal.

It also shows one limit of today's queue: a marker is named after the session id alone, so two
clients with the same id would share one marker.
