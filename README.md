# Synaptic Loom

[![CI](https://github.com/DiegoSanC/synaptic-loom/actions/workflows/ci.yml/badge.svg)](https://github.com/DiegoSanC/synaptic-loom/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)

**A team logbook of the decisions, and the reasoning behind them, captured from Claude Code
sessions.**

When a team builds with coding agents, the code moves faster than anyone's understanding
of it. Reviewing a teammate's work, or inheriting a project, means reconstructing *what*
was decided and *why* from a diff that no longer says. The reasons were in the agent
sessions, and those stay on one person's laptop.

Synaptic Loom keeps them. When a session ends in a repo you chose to share, your machine
summarizes the decisions, facts, methods and open tasks it contains, checks the summary
for secrets, and posts **only that summary** to a small server your team runs. Your
teammates' agents read the logbook before they propose an approach, and people can browse
it on the web.

## How it works

![How a decision travels through Synaptic Loom](docs/diagrams/information-flow.svg)

- **Capture is opt-in, per project and per machine.** `loom register` adds a project to
  the logbook; `loom enable` lets this machine contribute to it. Nothing is captured from
  a repo you did not enable, nor from before you enabled it.
- **The summary leaves your machine, and so does the redacted conversation it was written
  from.** gitleaks redacts the extract before the summarizer reads it, and that redacted
  text is what the server keeps next to the entry. Search excludes these extracts. The
  server operator can turn off storage per project with `python -m server.admin extracts`.
  The client scans the summary again before posting it. A hit is
  quarantined, never uploaded. The raw transcript and your token never leave. The
  summarizer runs headless with no tools at all. Details: [What actually leaves your
  machine](docs/USER-GUIDE.md#what-actually-leaves-your-machine).
- **Entries are append-only.** An operator can link a new decision to the one it replaces.
  The logbook then marks the older one as superseded and preserves its history.
- **The logbook is reference, not instruction.** Every read opens with a line saying so,
  and the agent is told to check entries against the code.

## What you get

| | |
|---|---|
| **Automatic capture** | A Claude Code `SessionEnd` hook plus a 15-minute safety-net job (systemd user timer or cron). Killed and crashed sessions are picked up too. |
| **Typed, addressable items** | Each summary lists `[decision]`, `[fact]`, `[method]` and `[task]` items, each with its rationale and status. |
| **Consumption by agents** | A `CLAUDE.md` block and the `/loom` skill make your agent run `loom check` when a task starts and search the logbook (`loom log --grep`) before proposing an approach. |
| **A web UI** | `loom ui` opens a signed-in browser session: projects, entries, usage, your machines; users and roles for admins. |
| **Onboarding without shared secrets** | Single-use invitation links; each machine mints its own device token, which renews itself. Add another machine of yours with a setup code from the web. |
| **Revocation that holds** | *Retire* a replaced machine, or *Revoke* a lost one together with every machine added from it. |
| **Feedback and curation** | Mark entries as useful, not applicable or stale (`/loom-feedback`). The designated operator runs `loom curate` manually to identify replacements and duplicates. |
| **One small server** | FastAPI, one process, on the PostgreSQL you already run (the default) or on SQLite in one file. A Compose example for PostgreSQL; on SQLite, deploy guides for Fly.io, for any Linux host with Docker Compose + Caddy and for Kubernetes, including backups pulled off the host and a restore drill. Backup and restore procedures for both. |

## Status

**Working pilot.** This guide describes the main branch. For a tagged release,
use the documentation in that tag. Before upgrading a server, take a backup and
follow the upgrade checks in the [runbook](docs/RUNBOOK.md).

PostgreSQL support on main has an [open search limitation](docs/DATABASE.md).
PostgreSQL and SQLite can return different results or disagree on whether a query
is valid for certain Unicode characters or deeply nested expressions. See
[the release criteria](DESIGN.md#open-limitations) before choosing a build.

**It captures Claude Code sessions only, for now.** Codex and Google Antigravity CLI can read
the logbook when you ask them to, with [two optional
skills](docs/USER-GUIDE.md#shared-skills). The design keeps the agent-specific parts at
the edges, so adapting capture to another agent harness should be contained. These
are the places that know about Claude Code:

| Seam | Today | For another harness |
|---|---|---|
| Session end | Claude Code's `SessionEnd` hook (`client/hooks/sessionend.sh`) | The harness's own end-of-session hook, or the existing periodic sweep alone |
| Transcript | Claude Code's JSONL transcripts (`client/loom/transcript_adapter.py`, `contract/SCHEMA.md`) | An adapter for that harness's transcript format |
| Summarizer | `claude -p` headless, with no tools (`contract/FLAGS.md`) | Any CLI or API that takes the prompt in `prompts/` and returns Markdown |
| Consumption | A `CLAUDE.md` block and skills under `client/skills/` | The harness's equivalent (`AGENTS.md`, its skill or command format) |

The server, its API, the web UI and the logbook format are agent-agnostic.

## Getting started

- **Use it on your machine:** [User guide](docs/USER-GUIDE.md). You need an invitation
  link from whoever runs your team's server, `git`, `jq`, Python 3.12+ and the Claude Code
  CLI; the installer fetches a pinned gitleaks for you.
- **Run the server for your team:** on PostgreSQL, the default: the
  [database guide](docs/DATABASE.md) takes you from your database's URL to a running
  server. On SQLite: the [server guide](docs/SERVER-GUIDE.md), on Fly.io (Part 1), one
  Linux host with Docker Compose + Caddy (Part 2) or Kubernetes (Part 3). Then
  `python -m server.admin invite --email you@example.com --name you` and
  `python -m server.admin promote --email you@example.com` make you the first admin.
- **Operate it:** [Runbook](docs/RUNBOOK.md): upgrades, backups, revocation, diagnostics.

## Repository layout

```
server/            # FastAPI API, web UI (/ui), database schema and migrations, admin CLI
  admin.py         # adduser, invite, promote, demote, deactivate, listusers,
                   # listdevices, revokedevice, revoke-orphans
client/
  loom/            # the `loom` CLI: process, register, enable, check, log, ui, status,
                   # enroll, doctor, curate, feedback, …
  hooks/           # the SessionEnd hook
  skills/          # Claude Code skills: loom, loom-register, loom-feedback
  install.sh       # idempotent installer (venv, hook, skills, scheduled job, gitleaks)
  shared_skills.py # optional: loom and loom-feedback for Codex and Antigravity CLI
prompts/           # versioned summarizer prompts
contract/          # verified facts about the Claude Code CLI and transcript format,
                   # and the project-attribution rule (ATTRIBUTION.md)
deploy/compose/    # Docker Compose: compose.postgresql.yml (your PostgreSQL), and
                   # docker-compose.yml (SQLite, with Caddy, backups and restore.sh)
deploy/kubernetes/ # Kubernetes deployment (SQLite), backups and restore.sh
fly.toml           # Fly.io deployment (SQLite)
test/waves/        # frozen goal tests that drive the real boundary (Docker, real image)
docs/              # user, server and operations guides; the README diagram
```

## Development

```bash
uv venv .venv && uv pip install --python .venv/bin/python -e '.[server,client,dev]'
make test                       # needs a running Docker daemon and gitleaks 8.30.1
LOOM_SKIP_LIVE=1 make contract  # static contract assertions
```

Read [`AGENTS.md`](AGENTS.md) first: it is the working doctrine for humans and agents
(test-first, real-boundary tests, frozen goal waves, shared contracts are read-only) and
lists the environment the suite needs. [`DESIGN.md`](DESIGN.md) is the specification, with
every decision recorded as `D<n>`. CI runs `make test` and the static contract on every
push and pull request.

Issue, PR and commit references in older docs and code comments (`#N`, or a commit hash)
may refer to the original development repository and not resolve here.

## Security

Please report vulnerabilities privately: see [SECURITY.md](SECURITY.md).

## License

[Apache License 2.0](LICENSE).
