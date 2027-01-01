# Synaptic Loom — user guide

For the engineer installing the **client** on their own machine. Operating the server is
`docs/RUNBOOK.md`; removing the client is `client/UNINSTALL.md`; why any of this is shaped
the way it is, is `DESIGN.md`.

This file is the authority. A shareable page may be published from it; when the two
disagree, this file is right.

---

## What it is

When a Claude Code session ends in a repo you have opted in, Loom summarizes what was
decided in that session and posts the summary to a small shared server. Your teammates'
agents read that logbook before planning their own work, so a decision made on Tuesday is
available to the team on Wednesday instead of staying in one person's terminal history.

You never write an entry by hand and you never run anything to make capture happen.

**What it is not:** an activity tracker or per-person metrics. The raw transcript never
leaves your machine: the summary does, and so does the conversation it was written from,
with every secret gitleaks finds replaced ([below](#what-actually-leaves-your-machine)).
`loom stats` reports team
totals and counts distinct people per item; it never reports a named person's output. The
one place a name sits next to a verdict is the item the verdict is about: the web UI shows
who found an item stale or not applicable, so it can be curated ([Feedback](#feedback-the-only-part-that-needs-you)).

---

## Before you start

You need an **invitation link** from whoever operates the server (§4 of the RUNBOOK). It
looks like `https://<your-server>/ui/join#code=…`: the server's address, then a single-use
enrolment code that expires in 24 h by default. It is the only thing that travels to you:
your machine mints its own token from the code, so no permanent credential is ever handed
around. An operator may send the bare code instead; step 3 covers both.

| Tool | | Why |
|---|---|---|
| `git` | required | A repo is identified by its git remote. No remote, no capture. |
| `claude` | required | The summarizer runs the Claude Code CLI headless. Match `contract/VERSION`. |
| `jq` | required | The installer edits `~/.claude/settings.json` with it. |
| `uv`, or `python3 -m venv` | required | Builds the client's own venv. |
| `setsid`, or `python3` | required | Detaches the processor so it outlives the session that started it. |
| `gitleaks` | required, installed for you | The secret scanner (D16). The installer downloads the pinned version into `~/.loom/bin` and checks it against a pinned checksum. Without a working gitleaks, capture **pauses** — nothing is summarized or posted, the queue waits — and `loom doctor` shows a `✗`. |

Plus HTTPS access to the server. Docker is **not** needed to use the client — only to run
this repo's test suite (`AGENTS.md` § Environment).

---

## Install

### 0. Open the invitation link

Open it in a browser. The page explains these same steps. It never reads the code, which
sits after the `#` and is never sent to the server. Keep the link, because you paste it in
step 3.

### 1. Clone the repo

```bash
git clone <repo-url> loom && cd loom
```

Keep this checkout. The client is installed **editable** from it, so a later `git pull`
updates the code with nothing to reinstall (DESIGN §7). Delete the checkout and you break
the install.

### 2. Run the installer

```bash
bash client/install.sh          # asks before each merge
bash client/install.sh --yes    # non-interactive
```

Idempotent: running it twice never duplicates anything. [What it changes](#what-it-changes-on-your-machine)
lists every file it touches.

> **It pulls and runs code, and installs a persistent scheduled job.** Run it from a
> checkout you trust, and read `client/install.sh` first if you would read any other script
> before running it.

**If you run Claude Code with `CLAUDE_CONFIG_DIR`** (a wrapper such as
`CLAUDE_CONFIG_DIR=~/.claude-personal claude`), set it for the installer and for step 3 too:

```bash
export CLAUDE_CONFIG_DIR=~/.claude-personal
bash client/install.sh
```

The installer then puts the hook, the `CLAUDE.md` block and the skills in that directory
instead of `~/.claude`, and `loom enroll` records it in `config.json` as
`claude_config_dir`. From then on the scheduled pass, `loom doctor` and the summarizer use it
without the variable, and the summarizer signs in with that directory's account.

One machine serves one Claude Code configuration directory: the hook and the scheduled pass
exist once per machine. An install that already has its hook in `~/.claude` stays there
even when the installer runs with `CLAUDE_CONFIG_DIR` set (it says so). To move an install,
remove the hook, the `CLAUDE.md` block and the loom skills from the old directory
([client/UNINSTALL.md](../client/UNINSTALL.md) §1, §1b and §1c), delete `claude_config_dir`
from `~/.loom/config.json` if it is there, and run the installer again with the new
`CLAUDE_CONFIG_DIR`.

### 3. Enrol this machine

```bash
~/.loom/venv/bin/loom enroll
```

Paste the **whole invitation link** at the hidden prompt. There is deliberately no flag for
it, so it cannot land in your shell history. Your machine mints a device token that lasts
90 days and renews itself while the machine keeps running passes.

The link carries the server's address, so before contacting it `loom enroll` prints that
host on a line of its own and asks `[y/N]`: on this machine's first enrolment, and whenever
the link points at another server than the one the machine already uses. Answer `y` only if
it is the server you expected. A link from anyone but your operator is a reason to stop and
ask, not to answer `y`.

Given a bare code instead of a link, name the server and paste the code:

```bash
~/.loom/venv/bin/loom enroll --server-url=https://<your-server>
```

With `--server-url`, a pasted link must point at that same server, or enrolment is refused.

`loom init` (a permanent token at a hidden prompt) remains the break-glass form of this
step. `loom doctor` flags such a token and tells you to re-enrol.

**Re-enrolling this machine.** Ask the operator for a new invitation (or, from another
machine of yours, "Add a machine" in the web UI) and run `loom enroll` again, exactly as above; every other setting in `~/.loom/config.json` is
kept. When the server is the one this machine already uses, `loom enroll` sends the old
device token along and the server revokes it, so the token you replaced stops working at
once. Moving the machine to another server sends nothing to the new one: ask the old
server's operator to revoke this machine.

### 4. Check the environment

```bash
~/.loom/venv/bin/loom doctor
```

Every row should be `✓`. A `⚠` is informational — an unpinned scanner version, a Claude
Code version that has drifted from `contract/VERSION`. A `✗` is a real fault and the exit
code is non-zero.

The `account` row names you and your role (`member` or `admin`). A `⚠` indicates a
recorded change by someone else in the last 7 days, such as a role change or a
device revocation through the web UI. Of the operator's `admin.py` commands, only
`promote` and `demote` write account events. Run `loom status` to see recent events.
An older server without this information shows no `account` row.

A `⚠` row about `CLAUDE_CONFIG_DIR` means the shell you ran `loom doctor` from sets it to
another directory than the one this install serves, so the sessions of the Claude Code
that uses it are not captured. [Step 2](#2-run-the-installer) says how to move an install.

A `⚠ session extracts` row, always the last one, names the projects you capture here whose
redacted conversations the server keeps next to their summaries. Nothing is broken and the
exit code does not change. Doctor asks the server for the list on each run, also at the end
of `install.sh --update`. If the server gives none (it is unreachable, or refuses your
token), doctor uses the list this machine cached last, and the row says so. The row is
missing although a project keeps extracts in two cases only: `config.json` cannot be read,
or the server gives no list and the cached one is absent or older than the change.
[What actually leaves your machine](#what-actually-leaves-your-machine) says what is kept
and how the server operator can turn it off.

---

## Connect a project

Installing captures nothing. Two separate decisions have to happen, and both are explicit
(D9/D10):

```bash
cd <your-project>
~/.loom/venv/bin/loom register   # the PROJECT joins the logbook (once, by anyone)
~/.loom/venv/bin/loom enable     # THIS machine captures it (each person, each machine)
```

**Capture starts when you enable, not before.** Sessions of that repo from earlier days
stay on your machine, and in a session already open at that moment only what follows
counts. The same holds for `loom register`, which enables the repo for you.

A project a teammate registered is **not** captured from your machine until you say so
here. `loom disable` records the "no" so nothing asks you twice. The `/loom-register` skill
does the same from inside Claude Code.

Ask where a repo stands at any time:

```bash
~/.loom/venv/bin/loom check
```

| Answer | Meaning |
|---|---|
| `not_registered` | The project is not in the logbook at all. |
| `registered_undecided` | It is in the logbook, but you have not decided on this machine. |
| `enabled` | Capturing here. |
| `disabled` | You said no on this machine. |
| `unknown` | The server could not be reached. Carry on working. |

> **Enabling is a judgement call, not a setting.** Everything decided in an enabled repo
> becomes readable by the whole team. Do not enable a repo carrying customer data, secrets
> in the working tree, or anything you would not paste into a team channel.

<a id="shared-skills"></a>
### Optional: read the logbook from Codex or Antigravity CLI

Two skills, `loom` and `loom-feedback`, can also serve the agents that read
`~/.agents/skills`: Codex and Google Antigravity CLI (`agy`, 1.5.16 or later). There, the
agent consults the logbook when you ask it to, reads an extract when you ask for a detail, and
records feedback that you confirmed. **Loom captures nothing from those agents.**
[Client compatibility](CLIENT-COMPATIBILITY.md) says what is tested and what is not.

From your checkout of the repository:

```bash
python3 client/shared_skills.py install   # again after a git pull, to update them
python3 client/shared_skills.py remove
```

Nothing installs or updates them for you. The script writes `~/.agents/skills/loom` and
`~/.agents/skills/loom-feedback` and says so. It changes both or neither. It refuses to
touch a skill of the same name that it did not install, one that you edited, and one behind
a link. It also refuses to install when `~/.gemini/config/skills`,
`~/.gemini/antigravity-cli/skills` or `~/.gemini/skills` has a skill of the same name, because
`agy` would use that one. It does not look in `~/.codex/skills`: delete any copy of these
skills that you put there.

The skills run `~/.loom/venv/bin/loom`, so they need the client in `~/.loom`. On a machine
that has none, and where you want **no capture**, this is enough, instead of
[step 2](#2-run-the-installer):

```bash
uv venv ~/.loom/venv
uv pip install --python ~/.loom/venv/bin/python -e '.[client]'
~/.loom/venv/bin/loom enroll
```

It installs no hook, scheduled job or gitleaks, does not need `claude`, and configures no
agent. `loom doctor` checks a capturing install, so it reports what is missing here.

> **`loom enable` is more than permission to read.** The skills answer only where
> `loom check` says `enabled`, and only you run `loom enable`. The same command also
> authorizes the capture and upload of that repo's Claude Code sessions, wherever capture is
> installed on this machine, now or later. There is no read-only setting.

---

## What it changes on your machine

Everything lives under your home directory. Nothing is installed system-wide and nothing
touches your global Python — the venv sits inside `~/.loom`. With `CLAUDE_CONFIG_DIR` set
([step 2](#2-run-the-installer)), read that directory wherever `~/.claude` appears below.

| What | Change | Undo |
|---|---|---|
| `~/.loom/` | New directory: the venv, `config.json` (chmod 600, holds your token), the marker queue, `undelivered/` and quarantine (both hold **session content**: summaries not uploaded yet, and entries stopped by the secret scan), `plugins_spool/` when a client plugin is installed (**session content** too: entries, with their extracts, that it has still to process), `failed/`, state files and caches, logs, prompts, the session hook, gitleaks, backups. [UNINSTALL](../client/UNINSTALL.md#2-delete-the-local-state) lists the files. | `rm -rf ~/.loom` |
| `~/.claude/settings.json` | Adds one SessionEnd hook entry. Merged with `jq`, never overwritten; every other setting preserved. | timestamped `settings.json.bak-<ts>` |
| `~/.claude/CLAUDE.md` | Adds one block between `<!-- loom:start -->` and `<!-- loom:end -->`: the rule that makes your agent run `loom check` when a task begins. Not one byte outside the markers is touched; the file is created if absent. | timestamped backup, or delete the block |
| `~/.claude/skills/` | Three skills: `loom`, `loom-register`, `loom-feedback`. | delete the three directories |
| `~/.agents/skills/` | Nothing, unless you run [`shared_skills.py`](#shared-skills): then `loom` and `loom-feedback`. | `python3 client/shared_skills.py remove` |
| Scheduler | One job every 15 min running `loom process` — a systemd **user** timer where `systemctl --user` works, otherwise a crontab block tagged `# loom-process`. Replaced in place, never duplicated. | `install.sh --uninstall-trigger`; previous crontab saved under `~/.loom/backup/` |

The scheduled job carries its own `LOOM_HOME` and the PATH from install time. That second
part matters: under a scheduler's minimal PATH the client could miss a `gitleaks` that
lives only on your shell's PATH, and the unattended pass would pause capture while an
interactive check still reported green. The installer's own copy in `~/.loom/bin` is run by
absolute path, so it is found either way. `loom doctor` has a row for exactly this (RUNBOOK
§2, "scanner parity").

Your Claude Code transcripts in `~/.claude/projects/` are never modified or deleted.

---

## What actually leaves your machine

Capture sends one request per captured session (`client/loom/processor.py`, the entry
payload), a search sends its words ([below](#what-a-search-sends)), and `loom feedback` sends
your note ([below](#what-feedback-sends)):

```jsonc
{
  "project_remote": "github.com/org/repo",   // canonical, credentials stripped
  "session_id":     "…",
  "covered_from":   "<uuid>",                // the range summarized
  "covered_to":     "<uuid>",
  "occurred_at":    "2026-07-24T12:20:15Z",  // when that range ended, below
  "content_md":     "## Decisions\n- …",     // THE SUMMARY
  "content_hash":   "sha256:…",
  "model":          "sonnet",
  "prompt_version": "v4",
  "item_types":     ["decision", "fact"],
  "items":          [ /* the decisions, one per line, addressable */ ],
  "extract":        "[user]: …\n[assistant]: …"  // D22, below
}
```

**`occurred_at`** is the time of the last message the entry covers, in UTC, to the second.
It tells the server, and any teammate who reads the entry through its API, **when that part
of your session ended**, so roughly when you were working, also when the entry is uploaded
hours later. It is left out when the transcript does not date that message.

**The extract** is the text the summarizer read: the session's new turns, your messages,
the agent's replies and its tool calls and results, with every value gitleaks finds
replaced by `[REDACTED:<kind>]` (step 5b, D16). A session longer than 500 000 characters
keeps its first and last 250 000. The server stores it next to the entry, compressed, and
**never searches it**: it is there so the entry can be re-read against what was said.
Anything the conversation itself contains travels with it, file paths and command output
included. It is sent only for projects whose listing says `store_extracts: true`, which is
the default. The operator can turn it off from the server console with
`python -m server.admin extracts --remote <repo> off`. Adding `--purge` also deletes
stored extracts for the project. Backup copies age out according to their retention
policy. The web admin role alone does not grant console access.
Your client reads a cached listing, refreshed hourly, so for
up to an hour after a switch-off it may still send one; the server drops it. `loom enable`
and `loom register` say so when they enable a project that keeps extracts. `loom doctor`
(last row, so also the end of `install.sh --update`) shows a `⚠` row naming every project you
capture whose extracts are kept, from the server's listing or, when it gives none, from the
cached one. `loom status` shows the same row near the top, always from the cached listing:
until the next refresh it can miss a project you just registered, or still name one that was
just switched off.

<a id="what-a-search-sends"></a>
**The words of a search.** `loom log --grep "<words>"`, which is also what the `/loom` skill
runs, sends the words to the server as you typed them. They are not scanned for secrets, and
they are sent from any repo whose project is registered, also when you have not enabled it
on this machine. Use only terms that are safe to store. The server can keep search
terms in two places even with session extracts disabled.

- Its database (`recall_events`): one row per `loom log` that gets an answer, with your user, the project,
  whether the agent or you asked, the words, the number of results and the time. It is there
  to measure whether the logbook is used. No API answer and no page of the web UI shows the
  words; `loom stats` shows only totals. Whoever can read the database can read the row.
- Its request log: the words are part of the address of the request, which the server
  process writes to its output by default.

Web searches also send the words in the request address and can appear in request
logs. They do not create a `recall_events` row. Ask the operator how long the server,
proxy and database backups retain this information.

<a id="what-feedback-sends"></a>
**The note of `loom feedback`.** The command sends the item, the verdict and your note as you
typed it. The note is not scanned for secrets, and it is sent from any repo whose project is
registered, also when you have not enabled it on this machine. The server stores it in its
database with your user, and the web UI shows it with your name
([Feedback](#feedback-the-only-part-that-needs-you)). It is not in the request log.

**Client plugins** (D23). The client can be extended by Python packages installed in its
own environment (`~/.loom/venv`). After a capture pass has stored an entry, each plugin is
run once with that entry, in a process of its own, and can call the model the way the
summarizer does and send requests to your team's server with your credential. It is
handed the redacted extract only for a project that keeps extracts (see above); for one
that does not, it gets the entry and an empty extract. A request body a plugin sends
through the client is scanned for secrets first, like every summary, and is not sent if
the scan finds one or cannot run. What a plugin sends by its own means, and where, is up
to the plugin: treat installing one like installing any other program that can read your
files. None is installed by default.
`loom doctor` lists every one under `client plugins:`; `~/.loom/venv/bin/pip uninstall
<package>` removes one.

What never leaves, under any configuration of Loom itself:

- **The raw transcript.** It is read locally; only the redacted extract above is sent, and
  the file stays in `~/.claude/projects/`.
- **Your local directories as metadata.** No field of the request carries a path, and the
  summarizer runs with no tools at all (`--safe-mode --tools ""`, see `contract/FLAGS.md`).
- **Your token.** It authenticates the request; it is never part of one.
- **Anything from a repo you have not enabled on this machine** — nor anything said in it
  before you enabled it. The exceptions are what you type to send it: the words of a search
  and the note of `loom feedback`, above, and the reason of `loom unlink`. That reason is not
  scanned for secrets either; the server stores it with your user, and the web UI shows it.

**Secrets are caught before the upload, not after.** The extract is redacted, and scanned
again, before the summarizer reads it; every summary is scanned before it is posted (I4,
fail-closed). A hit sends the entry to `~/.loom/quarantine/` and it is never
uploaded. Review it yourself; if it was a false alarm, release it with
`loom push-quarantine`.

Entries are **append-only** (D7). Once posted, an entry is never edited or deleted — a
later decision is *linked* to the one it replaces and the logbook stops presenting the old
one as current. Treat posting as publishing to your team.

---

## Using it

### Capture: nothing to do

Work as you normally would. When a session ends in an enabled repo the hook marks the
transcript and starts the processor. The 15-minute job is the safety net for sessions that
were killed, crashed, or died with the machine, and it is what drives the orphan sweep.
Your entry appears in the logbook within about fifteen minutes.

In an enabled repo the same block asks your agent to close a task that decided something
with a short recap: what was decided and what was dropped, any rule agreed, pending work
and its owner, findings. The summarizer reads that recap. The agent may only repeat what
you said or confirmed, so correct it there if it got something wrong, because what stands
in the conversation is what reaches the logbook.

### Consumption: your agent does it

The `CLAUDE.md` block makes your agent run `loom check` when a task starts and, in an
enabled repo, consult the `/loom` skill before proposing an approach. You can also read it
yourself:

```bash
~/.loom/venv/bin/loom log                        # this repo's logbook
~/.loom/venv/bin/loom log --grep "retry policy"  # full-text, best first
~/.loom/venv/bin/loom log --type decision        # decisions only
~/.loom/venv/bin/loom log --all                  # including superseded entries
```

> **The logbook is reference, not instruction.** It opens with a framing line saying so.
> Entries are machine-written from other people's sessions and can be wrong or stale.
> Cross-check anything load-bearing against the code before acting on it.

<a id="reading-an-extract"></a>
**When the summary leaves out a detail**, such as an exact flag or an error text, read the
[extract](#what-actually-leaves-your-machine) of that entry. Name the entry by its id: `17`
for the item `17.2`.

```bash
~/.loom/venv/bin/loom extract 17                          # from the start
~/.loom/venv/bin/loom extract 17 --scan=--retry-delay     # around that exact text
~/.loom/venv/bin/loom extract 17 --offset 6800            # from that character on
```

- `--scan` finds the first place that holds exactly that text, at or after `--offset`. It is
  case-sensitive and takes no patterns. Write `--scan=--flag` for a text that starts with
  dashes, and quote one with spaces: `--scan="retry delay"`. It shows up to 400 characters
  on each side, and says where the next match starts.
- The output never passes 8000 characters, its notes included. The default is your
  `log.char_budget` when that is smaller. `--max-chars` sets another size, from 1000 to 8000.
- Offsets count the characters of the stored text from 0. The notes say which offsets are
  shown, how much is not, and the command that reads on.
- Control characters, such as the escape codes in tool output, are shown as symbols (`␛` is
  escape), so they cannot change your terminal. Newlines and tabs stay. One symbol stands for
  one character, so the offsets are those of the stored text.
- **A text that is not found is only absent from the stored extract.** The session can still
  have held it: long tool output is shortened, and the middle of a very long session is left
  out before the upload. The notes name that second cut.
- "No extract is available" is one answer for three cases: no such entry, an entry stored
  without an extract, and an entry you cannot read.

Your agent can run it for you: ask for the detail. The skill tells it to do so only when you
ask, and only for an entry that its lookup printed.

The command makes one request, which holds the entry's id and not the text you look for. The
server answers with the whole extract, which your teammate's client redacted before the
upload, and **your machine looks for the text in it**. The server does not search extracts:
`loom log --grep` finds only what the summaries hold. Only the part shown is limited, and your
machine keeps no copy.

### Browsing: `loom ui`

To look at the logbook yourself — every registered project, what stands today and what
was reversed — open the web UI:

```bash
~/.loom/venv/bin/loom ui              # the projects overview
~/.loom/venv/bin/loom ui <project>    # straight to one project
```

It opens your browser already signed in. There is no password to create: the command uses
this machine's token to ask the server for a one-time link, opens it, and also prints it.
The link works **once** and only for **two minutes**; the browser session it opens lasts
7 days and renews itself while you use it, so a bookmark keeps working until you stop
using the UI for a week (or this machine's token expires). Run `loom ui` again for a new
one. Nothing in the logbook can be changed from
the UI; what you can change there is your own machines (below) and, if you are an admin,
the team's accounts. **Sign out** (top right) ends this browser session at once; your
machine and its other sessions are untouched.

| Page | What it shows |
|---|---|
| **Projects** | One row per project: entries, current and replaced items, open tasks, last capture, authors of the last 30 days, curation signals. On top, the team's last 7 days. |
| **A project → Current** | What stands today, grouped as decisions, tasks, methods and facts. Tick *Show replaced* to see what was reversed, by which item and why. Filter by type, author or text. |
| **→ Timeline** | Every entry, newest first, with its state (`current`, `superseded (by #N)`…). |
| **→ Curation** | Items someone marked stale or not applicable, with who said so; the history of links between items. |
| **An item** | Its text and state, what replaced it or what it replaced, where it came from (session, model, prompt), and every feedback on it. |
| **Usage** | The same team totals as `loom stats`, over 7 days, 30 days or all time. |
| **My machines** | One row per machine you enrolled: when it was enrolled, when it last renewed its token, when that expires, and whether it is live, expired or revoked. "Add a machine", "Retire" and "Revoke (lost or stolen)" (below). |
| **Users** (admins only) | Every user with their role, state, pending invitation and machines: "Invite" (email, name, role) shows an invitation link once; "Change role", "Deactivate", and "Retire" or "Revoke (lost or stolen)" on any machine. The operator's side of it is `docs/RUNBOOK.md` §4. |

The pages carry the same "unverified reference" banner as `loom log`, and browsing is not
counted as a recall in `loom stats`.

**Add a machine.** On *My machines*, "Add a machine" shows a setup code and its
`/ui/join#code=…` link, **once**. It enrols one more machine as yours, works once and
expires in 10 minutes. On the new machine, install the client and run `loom enroll` as in
[step 3](#3-enrol-this-machine), pasting that link. No operator is involved, so do not
forward the link: whoever redeems it gets a machine of yours.

**Retire.** "Retire" on a live machine's row stops it at once — its device token and every
renewal of it — and its setup codes nobody has used yet; a machine added from it keeps
working. Retire a machine you replaced, sold or no longer use.

**Replacing a laptop.** On the old laptop, `loom ui` → *My machines* → "Add a machine";
enrol the new laptop with that link; check it works (`loom doctor`); then, from either
one, "Retire" the old laptop's row. The new laptop keeps working.

**Revoke (lost or stolen).** "Revoke (lost or stolen)" stops the machine the same way and
also every machine added with a setup code it issued (and the machines those added, and so
on), since whoever has the machine may have added some. Use it for a machine you lost or
that was stolen.

Retiring or revoking the machine your browser session was opened from (marked *this
session*) also signs you out.

> **WSL2:** a stock install has no browser Python can open, so nothing pops up — copy the
> printed link into your Windows browser within two minutes. To have it open by itself,
> `sudo apt install wslu` and add `export BROWSER=wslview` to your shell profile.

If your client lacks `loom ui`, update with `git pull` in your checkout
(the install is editable), or `bash client/install.sh --yes --update`. If it answers that
the server does not serve the web UI yet, the server predates it — tell the operator.

### Feedback: the only part that needs you

When something you recalled changed your approach — or turned out to be wrong — say so.
Your agent offers `/loom-feedback` at the end of a task and confirms each verdict with you
before filing it.

```bash
~/.loom/venv/bin/loom feedback --item 17.2 \
    --verdict useful \
    --note "pointed at the retry cap before I rewrote it"
```

Verdicts are `useful`, `not_applicable` or `stale`. Feedback is item-grained: it names the
`<entry>.<n>` id that `loom log` printed. This is what tells the team whether the logbook is
earning its keep, and it is the one signal nothing else can produce (issues #14/#15).

**Your feedback carries your name in the web UI**: on the item's page and in the project's
*Curation* tab, next to your verdict and note. That is deliberate (D14): whoever curates
needs to know whose agent consumed an item that turned out stale. `loom stats` and the UI's
*Usage* page stay team totals.

```bash
~/.loom/venv/bin/loom stats --since 7d
```

---

## Commands

All shown as `~/.loom/venv/bin/loom …`. Commands taking a project name use the current
directory's git remote when you omit it.

| Command | What it does |
|---|---|
| `check` | Where this repo stands on this machine. `--json` for scripts. |
| `register` | Add this repo to the logbook. |
| `enable` / `disable` | Start or stop capturing this repo, on this machine only. |
| `log [project]` | Read the logbook. `--grep`, `--type`, `--limit`, `--all`. |
| `extract <entry id>` | Read the stored extract of one entry. `--scan`, `--offset`, `--max-chars`. |
| `feedback` | File a verdict on one item. Needs `--item`, `--verdict`, `--note`. |
| `stats [--since 7d]` | Team totals. Never per person. |
| `ui [project]` | Open the web UI in your browser, signed in: browse the logbook, manage your machines. |
| `status` | Local panel: your account and role with its changes of the last 30 days, pending, parked, quarantined, recent errors. |
| `doctor` | Environment checklist. Run it first when something looks wrong. |
| `process` | Force a pass now instead of waiting for the scheduler. |
| `push-quarantine` | Upload a quarantined entry after you have read it. |
| `enroll` | Redeem an invitation link or enrolment code. The normal way to join. |
| `curate` / `unlink` | **Operator only** — see below. |

---

## Three rules

1. **Never run `loom curate` unless you are the designated machine.** Curation links
   superseded decisions to the ones replacing them. Its watermark lives in that machine's
   `~/.loom/curation_state.json` and the server keeps no copy, so a second machine
   re-curates from zero, pays for the LLM calls again, and can create links no single pass
   would have produced. Ask the operator which machine runs curation before you start.
2. **Never paste, commit or forward your token.** It lives in `~/.loom/config.json` at mode
   600. Invitation links and enrolment codes are safe to send over a team channel (single
   use, short-lived); tokens never are.
3. **Enable deliberately.** Opting a repo in publishes what gets decided in it. That is the
   point, and it is also the risk.

---

## Turning it off

Stop capturing one repo, from this machine, keeping everything else:

```bash
cd <project> && ~/.loom/venv/bin/loom disable
```

It also deletes the project's summaries still waiting in `~/.loom/undelivered/`, with or
without a connection. If you renamed the repo's remote, or a capture pass is running, one
can stay on your disk until a later pass. What is already uploaded stays.

Stop the background job but keep the client:

```bash
bash client/install.sh --uninstall-trigger
```

Remove the client completely: five steps, with the exact commands — including
a `jq` filter that strips only Loom's hook and leaves your other settings untouched — in
[`client/UNINSTALL.md`](../client/UNINSTALL.md):

1. Remove the SessionEnd hook from `~/.claude/settings.json`.
2. Remove the block from `~/.claude/CLAUDE.md`.
3. Remove the loom skills from `~/.claude/skills/`, and the [shared ones](#shared-skills) if
   you installed them.
4. Remove the scheduled job, before the next step.
5. `rm -rf ~/.loom` (this also removes the venv).

Uninstalling does not touch your transcripts and does not withdraw entries already posted.
Retire this machine when you are done: "Retire" on *My machines* in `loom ui`, or ask the
operator (`admin.py revokedevice --id <n> --no-cascade`, RUNBOOK §4).
