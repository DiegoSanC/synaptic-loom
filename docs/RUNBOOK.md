# Synaptic Loom — operations RUNBOOK

How to operate a Synaptic Loom server and its clients. This first part covers two setups on
SQLite. The loopback server is for **development and testing only**. Never connect a
working client to it. The hosted example uses Fly.io. Docker Compose and
Kubernetes are in `docs/SERVER-GUIDE.md` (Parts 2 and 3), and PostgreSQL is in
`docs/DATABASE.md`.

**One logbook has one authoritative server.** Two live servers on two independent SQLite
files **split the logbook silently**: each client writes to the server that its
`config.json` names, with no error and no warning. After you move from a local server to a
hosted one, the local unit stays stopped and disabled, and its database is a frozen copy.
The sections about the local server are then rollback history: do not follow them to bring
a second server up.

This file complements `DESIGN.md §8` and `server/README.md`. To stand up a new server:
`docs/SERVER-GUIDE.md`. To uninstall the client: `client/UNINSTALL.md`.

Placeholders used below:

| Placeholder | Value |
|---|---|
| `<repo>` | The checkout that the client venv is installed from (editable). Run nothing from any other, stale clone of the tool |
| `<app>` | The Fly app name: `app` in `fly.toml` |
| `<machine-id>` | From `fly machine list -a <app>` |
| `<volume-id>` | From `fly volumes list -a <app>` |

Keep the records of your own deployment (machine names, IDs, users, dated measurements) in
private operations notes, not in this repository.

---

## 0. Summary of a deployment

| Component | Local server (test only) | Hosted server (Fly.io) |
|---|---|---|
| Server | `uvicorn server.app:app` on `127.0.0.1:8787`, no TLS | The same app in a container at `https://<app>.fly.dev`, platform TLS, one Machine in the `primary_region` of `fly.toml` |
| Server management | `systemctl --user … loom-server` (§2) | The `fly` CLI: `fly status`, `fly logs`, `fly machine restart -a <app>` |
| Server DB (`LOOM_DB`) | `~/.loom-server/loom.db` | `/data/loom.db` on the app's one volume, `loom_data` |
| Backups | `server/backup.sh` from cron (§3b) | Fly volume snapshots, retention 14 days (§3a) |
| Server interpreter | `<repo>/.venv/bin/python` (extras `[server,dev]`) | The Python of the image |
| Admin commands | `.venv/bin/python -m server.admin …`, with the server's `LOOM_DB` | The same module, inside the Machine (§2 → "Administering users") |
| After a move to a hosted server | **RETIRED**: `loom-server.service` stopped and disabled, `~/.loom-server/loom.db` frozen, not an authority | The only authority |

The client is the same for both setups:

| Component | Value |
|---|---|
| Client | `~/.loom/` + venv `~/.loom/venv` (`loom` package, editable, extra `[client]`) |
| SessionEnd hook | `~/.loom/hooks/sessionend.sh`, registered in `~/.claude/settings.json` (or the `claude_config_dir` of `config.json`) |
| Skills | `~/.claude/skills/loom/` and `~/.claude/skills/loom-register/` (same directory) |
| Client config | `~/.loom/config.json` (chmod 600): the server URL and the machine's device token |
| Client machines | Each enrolled with `loom enroll` (§5). The periodic trigger is a systemd user timer or cron (§2) |
| Summarizer prompt (D11) | A fresh `loom enroll` writes the newest version. An enrolled machine keeps what its config says (§5). Do not trust a remembered version, read `loom doctor` |
| Curation (E7) | **Manual**, on ONE machine, always the same one, weekly: §6 → "Curating". Choose that machine and record its name in your operations notes |
| Capture mode (D9) | New machines land in `opt_in` through `loom enroll`. A machine enrolled before D9 stays on `all_registered` (legacy; `doctor` warns) until `loom enable` is run inside each repo it should capture |

---

## 1. Environment checks

Run these checks on a host before you install a local server or a client. A Fly server needs
only the `fly` CLI and a checkout.

| Check | Command | What the result means |
|---|---|---|
| systemd (system) | `systemctl is-system-running` | `running`, or `degraded` when a unit failed. `degraded` is acceptable if the failed unit is unrelated |
| systemd (user) | `systemctl --user is-system-running` | `running`: use the user unit and the user timer. A bus error: see the WSL2 issue below |
| Session variables | `echo "$XDG_RUNTIME_DIR" "$DBUS_SESSION_BUS_ADDRESS"` | `systemctl --user` needs both |
| linger | `loginctl show-user "$USER" --property=Linger` | `Linger=yes` keeps the unit alive with no login session open. Enable it with `loginctl enable-linger` |
| cron | `systemctl is-active cron` | `active`: necessary for the local backup (§3b) and for the cron trigger (§2) |
| Tools | `command -v claude jq uv python3 sqlite3 git` | One path for each tool that is present |
| Claude Code version | `claude --version` and `cat contract/VERSION` | If they differ, `loom doctor` warns about the drift: §6 "After updating Claude Code" |
| gitleaks (D16) | `~/.loom/bin/gitleaks version` | The pinned version, `8.30.1`. `client/install.sh` installs it. Without a gitleaks the client does not capture (§5, §6 "Capture paused") |
| SessionEnd kick launcher | `command -v setsid`, then `loom doctor` | See below |
| Claude auth | `loom doctor` | The summarizer uses `--safe-mode --tools ""` (see `contract/FLAGS.md`). `--bare` does NOT work with an **OAuth** subscription (no `ANTHROPIC_API_KEY`) |

- **SessionEnd kick launcher.** The kick must start the processor in a *new session*, or it
  dies with the Claude Code session that spawned it. `setsid` (util-linux) gives that, and it
  is tier 1. `loom doctor` reports which tier a host actually resolves. §5 has the
  per-platform table.
- **WSL2 stops with its sessions.** If ALL WSL sessions are closed, the distro may stop, even
  with linger enabled. When WSL is reopened, `systemd --user` relaunches the unit.
- **⚠ Known WSL2 issue — `systemctl --user` can stop working.** Every `systemctl --user` and
  `journalctl --user` command in this file then fails with
  `Failed to connect to bus: No such file or directory`.
  - *Why it is silent:* the user manager itself is alive, and *timers it already has loaded
    keep firing*. You lose the ability to inspect, stop or read the journal of a unit that is
    still running.
  - *Cause:* two tmpfs are stacked on `/run/user/<uid>`. The lower one is systemd's and holds
    the bus and `systemd/private`. The upper one is WSLg's (`pulse`, `wayland-0`) and is all
    that is visible, so `systemctl --user` finds no bus.
  - *Check:* the bus is missing and the mount count is `2`:

    ```bash
    ls -l "/run/user/$(id -u)/bus"
    grep -c " /run/user/$(id -u) " /proc/self/mountinfo
    ```
  - *Effect on Loom:* it can **recur on every boot**, `wsl --shutdown` included. Nothing in
    this repo can fix it, and the client does not need it fixed. `install.sh` probes
    `systemctl --user is-system-running` and, on that failure, installs the **cron** trigger
    instead (§2).

**Process management of a local server:** if `systemctl --user` works, run the server as the
**user unit** `loom-server.service` (not root). The `server/start.sh` / `server/stop.sh`
scripts (nohup + pidfile) are the **portable fallback** for a host without
`systemctl --user`. Use one of the two mechanisms, never both.

---

## 2. Server: start / stop / status

### Local development and tests (user systemd)

For a local server only. The hosted server is under "Fly.io deployment" below.

```bash
systemctl --user status  loom-server        # status
systemctl --user restart loom-server         # restart
systemctl --user stop    loom-server         # stop
systemctl --user start   loom-server         # start
journalctl --user -u loom-server -n 50 --no-pager   # logs
```

The unit lives at `~/.config/systemd/user/loom-server.service` (a copy of
`server/loom-server.service`, whose header has the install commands). Adjust its checkout
path if the repo is not in `~/synaptic-loom`. After editing it:
`systemctl --user daemon-reload`.

The unit binds only to `127.0.0.1`, because it has no TLS. Do not expose it to a network: use
a hosted setup for that.

### Health check

```bash
curl -sf https://<app>.fly.dev/api/health   # -> {"status":"ok","version":"0.1.0"}
```

For a local server, use `http://127.0.0.1:8787/api/health`.

### Fallback without systemd (local server only)

**Do not run this when a hosted server is the authority**: it starts a second server on a
second database.

```bash
bash server/start.sh      # nohup uvicorn 127.0.0.1:8787, pidfile ~/.loom-server/uvicorn.pid
bash server/stop.sh
# Configured by environment: LOOM_DB, LOOM_HOST, LOOM_PORT, LOOM_SERVER_PY
```

### Running the server as a container (the Fly.io packaging)

This is what Fly runs, and it runs identically on any machine with Docker. It does **not**
touch another server or `~/.loom-server/`: it is a separate server on a separate database.
Use it to test an image before a deploy, and do not point a working client at it.

```bash
docker build -t loom-server .
mkdir -p /tmp/loom-vol                     # stands in for the Fly volume
docker run --rm -p 127.0.0.1:8080:8080 -e LOOM_DB=/data/loom.db -v /tmp/loom-vol:/data loom-server
curl -sf http://127.0.0.1:8080/api/health  # -> {"status":"ok","version":"0.1.0"}
```

`docker run` stays in the foreground, so run the `curl` from a second terminal.

Everything else needs a token, `/docs` included. Create a user the same way as on the
host, but **inside** the container (`-u app`, so the files it writes stay writable by the
server process):

```bash
docker exec -u app <container> python -m server.admin adduser --name dev --email dev@example.com
```

Things worth knowing before changing any of it:

| Thing | Why it is the way it is |
|---|---|
| `LOOM_DB=/data/loom.db` | Set in `fly.toml`, and on the command line above. The image names no database: with neither `LOOM_DB` (SQLite) nor `LOOM_DATABASE_URL` (PostgreSQL) the entrypoint exits 78, because a server on a file nobody chose boots, answers health and loses every entry with the container. `docs/DATABASE.md` §1 has every case. |
| The entrypoint runs as root, briefly | Fly attaches the volume at runtime as `root:root`, so `COPY --chown` cannot help. It `chown -R`s `/data` and then `exec`s as `app`. With PostgreSQL it does not touch `/data`. |
| The `CMD` is in exec form | So uvicorn is PID 1 and gets SIGTERM directly. In shell form `/bin/sh -c` swallows it and the process is hard-killed on every idle stop. |
| `fly.toml`'s `kill_timeout` | Must stay greater than uvicorn's `--timeout-graceful-shutdown`, or Fly kills it mid-shutdown. |
| The image has no client | `server/` imports nothing from `loom`, so the image carries the dependencies and `server/` and nothing else — not `client/`, not the test suites. |

All of the above is asserted by `test/waves/m/test_goal_fly_packaging.py` against a real
build and real containers, so a change that breaks one of them fails the suite rather than
the deployment. Requires a Docker daemon; under `LOOM_GATE=1` a missing one is a failure,
not a skip.

### Fly.io deployment (issue #2, Phase 3)

`docs/SERVER-GUIDE.md` Part 1 has the first deployment, step by step. This section is for an
app that exists. When it holds the logbook, it is the only authority: see "Migration from the
phase-1 server" below.

| Component | Value |
|---|---|
| App | `<app>` (`fly.toml` → `app`) — https://<app>.fly.dev |
| Machine | `shared-cpu-1x` · 256MB · the `primary_region` of `fly.toml` — exactly one (AC4) |
| Volume | `loom_data` · 1GB · same region · encrypted · daily snapshots, **retention 14 days** (§3 — the backup) |
| IPs | v4 **shared** (Fly charges for a dedicated v4) · one v6 |
| DB path | `/data/loom.db` (`LOOM_DB`, `fly.toml [env]` alone: the image has no default) |
| Image | whatever the last `fly deploy` built. History: `fly releases --image -a <app>` |

```bash
fly deploy --ha=false                 # --ha=false is not optional: see AC4
fly status -a <app>              # exactly one Machine
fly logs -a <app>                # WATCH THIS for a minute after every deploy
```

**AC4: exactly one Machine.** The database is one SQLite file on one volume, and a volume
attaches to one Machine at a time.

**Watch the logs after every deploy, by hand, until health checks exist.** There is one
Machine, no HA and no `[[http_service.checks]]` block (deferred deliberately — see the
comment in `fly.toml`). Nothing will tell you a release is crash-looping; the first
symptom is an engineer getting a timeout.

#### Hosted API security gate (issue #19)

Enable 2FA on the Fly account. This is a manual account control; the repository and Fly
CLI cannot prove it.

| Control | State |
|---|---|
| Fly account 2FA | **Manual** — enable it on the account; nothing here can check it |
| Failed-auth audit | Security-audit lines log `outcome`, UTC `timestamp` and validated `client_ip`; never a bearer value |
| Failed-auth limit | 10 failures per validated client IP (`Fly-Client-IP` here, D17) in 60 seconds; then `429` + `Retry-After` for further failures — a valid credential is still accepted |
| Public health limit | 120 requests per validated client IP in 60 seconds; remains unauthenticated |
| Transport header | `Strict-Transport-Security: max-age=31536000; includeSubDomains` on every response |

The two limiters live in this one Uvicorn process and reset on restart. That matches the
deployed one-worker, one-Machine topology. Do not add another worker or Machine without
moving the policy to shared state. `fly.toml [env]` sets `LOOM_CLIENT_IP_SOURCE=fly-client-ip`
(D17) and Fly Proxy supplies `Fly-Client-IP`; a missing or invalid value is grouped into one
`unavailable` bucket and is never copied verbatim into logs. At startup the server logs
`client_ip_source mode=fly-client-ip`, and a `WARNING` there means the mode and the Fly
marker disagree — fix `fly.toml` before anything else.

The health response deliberately remains `{"status":"ok","version":"0.1.0"}`. The
version is a non-secret semantic compatibility signal used by `loom init` and
`loom doctor`. It is also a minor fingerprinting surface. That trade-off was accepted for
synthetic data only, so review it before you store other data.

After deployment, verify the public boundary and inspect `fly logs` for the structured
failed-auth line. Use a disposable invalid value, never a real token:

```bash
curl -si https://<app>.fly.dev/api/health | grep -i strict-transport-security
curl -si -H 'Authorization: Bearer deliberately-invalid' \
  https://<app>.fly.dev/api/projects
fly logs -a <app>
```

#### Checking auto-stop and cold start

Do these checks after the first deploy, and after a change of the Machine size, the region or
the `auto_stop_machines` setting. Record the results in your operations notes.

1. **The Machine stops when idle.** Send no request for some minutes: no open browser tab, no
   client pass. Then read its state. `stopped` is correct. If it stays `started`, find what
   sends requests before you accept the cost.

   ```bash
   fly machine list -a <app>
   ```
2. **A cold start fits the client's timeouts.** With the Machine stopped, time the first
   request, then repeat the command for the warm figure:

   ```bash
   curl -s -o /dev/null -w 'connect=%{time_connect}s total=%{time_total}s\n' https://<app>.fly.dev/api/health
   ```

   The limits are `DEFAULT_TIMEOUT` in `client/loom/api_client.py`: 3.05 s to connect and
   15.0 s to read. The Fly proxy accepts the TCP connection immediately and holds the request
   while the Machine boots. So the cold-start wait counts against the **read** limit, and
   `connect` stays low.

`fly ssh console` does **not** wake a stopped Machine. It fails with
`app <app> has no started VMs`: start the Machine first.

#### Administering users

An admin can manage accounts in the web UI. For the first admin or for command-line
administration on Fly, use the commands below.

`server/admin.py` must run **inside the Machine**, against the volume. Running it locally
against a copy creates a second, divergent set of `token_hash` values with nothing to
surface the divergence.

```bash
fly machine start <machine-id> -a <app>       # REQUIRED first — ssh will not wake it
fly ssh console -a <app> -u app -C "python -m server.admin listusers"
# Onboard a machine (the default since #20): a single-use code, valid 24h, no token printed
fly ssh console -a <app> -u app -C "python -m server.admin invite --email dev@example.com --name dev"
fly ssh console -a <app> -u app -C "python -m server.admin invite --email dev@example.com"   # a second machine of an existing user
fly ssh console -a <app> -u app -C "python -m server.admin listdevices"
fly ssh console -a <app> -u app -C "python -m server.admin revokedevice --id 3"            # one lost or stolen machine
fly ssh console -a <app> -u app -C "python -m server.admin revokedevice --id 3 --no-cascade"   # one replaced machine (§4)
fly ssh console -a <app> -u app -C "python -m server.admin promote --email dev@example.com" # roles (D20, §4)
# Break-glass only: a PERMANENT token, printed once (what #20 exists to stop hand-delivering)
fly ssh console -a <app> -u app -C "python -m server.admin adduser --name dev --email dev@example.com"
```

`invite` prints a single-use **enrolment code** and, when the public URL is known, an
invitation link containing the same code. The engineer redeems either with
`loom enroll` (§5) and that machine mints its own 90-day device token,
renewed silently by the client. A revoked or expired device token shows up in Fly Logs
as `outcome=revoked_token` / `outcome=expired_token`, and on the machine as a `✗` row in
`loom doctor` and an `AUTH REJECTED` block in `loom status`.

`-u app` matters: `fly ssh console` is root by default, and a root-created WAL sidecar in
`/data` is a file the server process then cannot write.

On a local server, run the same module on the server's host, as the server's user, with
`LOOM_DB` set to the server's database (`.venv/bin/python -m server.admin listusers`).

#### Deploying the item model (D13): server first, snapshot before

Check each feature below against the changes between your installed and target revisions.
The health response alone cannot identify the changes. These commands apply to Fly.
For Compose or Kubernetes use the deployment and backup procedures in
`docs/SERVER-GUIDE.md` Parts 2 and 3. For an isolated local test, back up the database
(§3b), update the checkout and restart the unit.

The release that adds `items` to `POST /api/entries` migrates
the database at boot: `server/items.py` creates `entry_items`, its FTS index and
`item_links` — new tables only, nothing existing is altered. Order matters, because an
**old server silently drops** the `items` field (the request model ignores unknown
fields) and the entry lands un-itemized, permanently:

1. Take an on-demand snapshot first (§3a) — the migration runs on the one worker at boot.
2. `fly deploy --ha=false`, then check `GET /api/health` and that
   `GET /api/projects/<id>/items?entry_ids=<an id>` answers `200 {"items": []}`.
3. Only then update the clients (`install.sh --update`).

Make sure that no updated client posts an entry before the deploy (queue and quarantine
empty), so none lands un-itemized.

Rolling the image back after step 2 is safe for the data (an old image ignores the new
tables), but entries it accepts in that window carry no items. An entry posted without
items — by an old client, or from a v1/pre-OKF capture — is simply read as a whole, as
before; there is no backfill.

#### Deploying stemmed search (RT.1)

The release that tokenizes both search indexes with Porter stemming (`migration` finds
"migrations") rebuilds them at boot: `entries_fts` and `entry_items_fts` are dropped and
re-created from the stored entries and items, each in its own transaction, before the
first request is served (an interrupted rebuild leaves that index as it was, and the next
start finishes the job). They are indexes only — no entry, item or link is touched —
and the rebuild takes a moment proportional to the logbook's size.

1. Take an on-demand snapshot first (§3a), as for every release that migrates at boot.
2. `fly deploy --ha=false`, then check `GET /api/health` and that a `?q=` search answers
   `200` (a plural finding its singular is the visible change).

No client update is needed. Rolling the image back is safe: an older server finds the
indexes complete and keeps using them, stemming included, because the tokenizer is part of
each index's own definition.

#### Deploying feedback and stats

The release that adds `POST /api/feedback` and `GET /api/stats` creates one table at boot,
`recall_feedback` (it references `entry_items`, so it needs the D13 release before it).
Same order as above: snapshot (§3a), `fly deploy
--ha=false`, check that `GET /api/stats` answers `200` with an authenticated request,
then update the clients with `install.sh --update` — that ships the `/loom-feedback`
skill and the `CLAUDE.md` block line that points the agent at it. A client ahead of its
server is harmless: `loom feedback` and `loom stats` say the server does not support them
yet and exit 1; nothing else changes.

#### Deploying the web UI (D14)

Server first, like every release: snapshot (§3a), `fly deploy --ha=false`, then check from
outside, with no credential:

```bash
curl -s -o /dev/null -w '%{http_code}\n' https://<app>.fly.dev/ui/login        # 200
curl -s -D - -o /dev/null https://<app>.fly.dev/ui/ | grep -i -E '^HTTP|content-security'
#   → 401, and the CSP header (every /ui response carries it)
```

The release creates two tables at boot (`ui_login_codes`, `ui_sessions`) and nothing else
changes for the API. Then update a client (`install.sh --update`) and run `loom ui` from it:
the browser lands on the projects overview, signed in. A client ahead of its server is
harmless: `loom ui` says the server does not serve the web UI yet and exits 1.

#### Deploying item links

The release that adds `POST /api/item-links` and `POST /api/item-links/{id}/revoke`
creates nothing at boot: `item_links` has existed, empty, since the D13 release.
Same order anyway — snapshot (§3a), `fly deploy --ha=false`, then prove the route with a
harmless probe from an updated client (it reads the token from `config.json`, never from
the command line): revoking a link that does not exist must fail with `link_not_found`,
not with "does not support item links yet":

```bash
~/.loom/venv/bin/loom unlink 999999 --reason "deploy probe"
# expected: exit 1, "Server error: HTTP 404 link_not_found: No item link 999999"
```

Then update the clients (`install.sh --update`). A client ahead of its server is safe
but useless: `loom curate` on itemized entries stops with "the server does not support
item links yet", posts no whole-entry link in their place and keeps the verdicts to
replay; `loom unlink` says the same. Run `loom curate` after the server supports item links.

#### Deploying chain revocation (D19): count the orphans, then revoke them

Before D19, renewing the same device token twice (a lost `201`, a copied `config.json`, a
thief) overwrote the link to the first successor, which then stayed **live for up to 90
days and out of reach** of `revokedevice`. The D19 server never forks a chain again, but
it does not touch what is already in the database: it only **counts** those orphaned
tokens at every start. Revoking them is a **required** step of this upgrade:

```bash
# 1. Snapshot (§3a), then deploy.
fly deploy --ha=false
# 2. Read-only: the count the server logged at boot (Compose: docker compose logs loom | grep …)
fly logs -a <app> --no-tail | grep device_token_orphans
#   device_token_orphans count=0                       → nothing to do
#   device_token_orphans count=N: run `python -m server.admin revoke-orphans` …
# 3. Only when N > 0: revoke them. It prints every id it revoked, by the chain it hung
#    from; their number must be N.
fly ssh console -a <app> -u app -C "python -m server.admin revoke-orphans"
```

An orphaned branch may be the one a real machine kept using (the other branch then came
from a copy or a thief). That machine gets a **loud 401** (`loom status`, `loom doctor`)
and recovers by enrolling again with a fresh `invite`: the accepted trade-off. After step 3
the next start logs `count=0`.

#### Deploying stored extracts (D22)

The release that keeps each entry's redacted extract adds one table, `entry_extracts`,
and one column, `projects.store_extracts`, at boot. The column's default is **on, for the
projects that already exist too**: from the first entry posted by an updated client, the
server keeps the redacted conversation next to it. Decide per project before you deploy.

1. Snapshot (§3a), then `fly deploy --ha=false`; check `GET /api/health` and that
   `GET /api/projects` lists `store_extracts` for each project.
2. For every project that must not keep extracts, right after the deploy:
   ```bash
   fly ssh console -a <app> -u app -C "python -m server.admin extracts --remote <repo> off"
   # Compose (as `app`, never root: a root-owned WAL sidecar is one the server cannot write)
   docker compose exec -u app loom python -m server.admin extracts --remote <repo> off
   ```
   A client that already runs the new version reads the flag from a listing cached for up
   to an hour; until it refreshes it may still send an extract, which the server drops.
3. Update the clients with `install.sh --update`; its `loom doctor` names the captured
   projects that keep extracts. An older client sends none, and an older server is sent
   none.

`--purge` with `off` deletes the stored rows and then rewrites the database file (`VACUUM`,
then a checkpoint that empties the WAL): when it exits 0, neither the live database file
nor its WAL holds the purged extracts' bytes any more. The rewrite needs free space for
about one more copy of the database on the data volume and one in the container's
temporary directory, and writes wait while it runs. It exits 1 and says so when another
connection (a request being served, a backup being taken) kept it from finishing: the rows
are deleted, the bytes may not be, and running the same command again completes it. A
purge run by a server version that only deleted the rows left their bytes in the file;
running `off --purge` again rewrites it.

Backups and volume snapshots taken **before** the purge (§3) keep the extracts until
their retention removes them (D8/D18).

#### Deploying session time and link origin (`occurred_at`, `origin`)

The release that stores when a session happened (`occurred_at` on `POST /api/entries`) and
who decided a link (`origin` on `POST /api/item-links`) adds one column to each of two
existing tables at boot: `entries.occurred_at` and `item_links.origin`. Existing rows keep
`NULL`, which reads as "unknown". Order matters, because an **old server answers `201` and
silently drops** both fields:

1. Take an on-demand snapshot first (§3a), as for every release that migrates at boot.
2. `fly deploy --ha=false`, then check `GET /api/health` and prove the new server is the one
   answering: an authenticated `POST /api/item-links` with
   `{"from": "999999.1", "to": "999998.1", "kind": "supersedes", "origin": "deploy probe"}`
   must be a `422 validation_error` that names `origin`. A `404 item_not_found` is the old
   server. Neither stores anything.
3. Only then update the clients (`install.sh --update`).

**What the wrong order loses for good:** the session time of every entry, and the origin of
every link, that an updated client posts before the server is upgraded. Sending them again
does not repair it: the upgraded server answers `409` (`duplicate_entry`, `duplicate_link`)
and keeps the row without the value. There is no backfill. The entries and links themselves
are stored whole.

An older client works against the new server: its entries have no session time and its links
no origin. Rolling the image back after step 2 keeps the values already stored, although the
old image does not serve them; what it accepts in that window is stored without them.

#### A database that requires an access policy (D27)

A server plugin may decide which projects each user reaches. **The plugin, not the server,
records in the database that its policy is needed**, when it writes a rule that limits
access. With that record, a server without the policy does not start, and the last lines of
its log name both:

```
RuntimeError: this database requires the access policy 'example', version 2 or later; the policy in use is none. …
Application startup failed. Exiting.
```

- `the policy in use is none`: the image has no plugin that provides one. Another name, or a
  lower version: it has another plugin, or an older copy.
- **The fix is the image, not the database:** deploy one that has the plugin, at that version
  or later. The data is untouched, and a restored backup asks for the same policy.

`access-requirement` prints the record. It works while the server is down, from any process
that can open the database, on SQLite and on PostgreSQL:

```bash
.venv/bin/python -m server.admin access-requirement
# -> A server starts on this database only with the access policy 'example', version 2 or later (since …).
# Compose: the container does not stay up for `exec`, so start one for the command.
docker compose run --rm --no-deps loom python -m server.admin access-requirement
```

`access-requirement --clear` removes the record. It is for whoever stops using the plugin.
**From the next start without the policy, every user of the server reads every project.**

**Without the record, a server without the plugin starts, and every user reads every
project.** Installing the plugin does not, by itself, write it. So run
`access-requirement` before you remove or replace the plugin, and after a restore. If it
answers `No access policy is required to start a server on this database.`, nothing stops a
server that lacks the plugin, whatever the plugin limits today.

Two more cases that the record does not cover:

- **An image from before D27 does not look for it**, on SQLite or on PostgreSQL: it starts, and
  shows every project to every user. Never open a database whose plugin limits access with such
  an image, and do not roll back to one. This includes a copy restored from a backup.
- A backup from before a rule was written does not hold that rule. After a restore, check the
  plugin's rules before you let users in.

#### Rollback restores the IMAGE, not the data

Fly's own wording. `fly deploy --image` puts an old image back; it does **not** roll back
the database, and it does not roll back `fly.toml`, env or secrets either — an old image
then runs against current config. Data rollback is a volume snapshot restore — §3.

```bash
fly releases --image -a <app>
fly deploy --image <previous-image-ref> -a <app>
```

#### Cost (AC6)

Fly enforces **no hard spend cap and offers no billing alerts**, so any budget is a sizing
target verified by hand. `flyctl` has no `billing` command and no spend-limit subcommand. The
ceiling is **org-wide, not app-scoped**: every other app and volume in the same Fly org bills
against it too, including a suspended app's volume.

The only protections in place are structural. Check each one:

| Protection | Check |
|---|---|
| One Machine, enforced by the volume | `fly status -a <app>` |
| `shared-cpu-1x` / 256MB | `fly machine list -a <app>` |
| `min_machines_running = 0`, with auto-stop | `fly config show -a <app>`, and "Checking auto-stop and cold start" above |
| One 1GB volume | `fly volumes list -a <app>` |
| A **shared** IPv4 (Fly charges for a dedicated one) | `fly ips list -a <app>` |

**`auto_stop_machines` is `"stop"`, not `"suspend"`, and the reason is cost certainty rather
than latency.** `"suspend"` starts faster, but it retains a memory snapshot on disk, and this
project did not verify how Fly bills that retained RAM. Verify that billing before you change
the setting. Note `fly config show` reports this as the legacy boolean
`auto_stop_machines = true`, not the string `"stop"` — the API normalises it; that is not
drift.

**Monthly cost audit:**

1. Read the month-to-date bill of the whole org in the Fly dashboard. The figure carries no
   signal on day zero: **recheck it once the deployment has run a full billing cycle.**
2. Compare it with the worst case. Under `auto_start` that is the always-on price of the
   Machine plus its volume, at Fly's current prices. A higher bill comes from something else
   in the org.
3. Check volume usage at the same time — nothing warns before a full volume, and the first
   symptom is a wave of 500s. The second command needs a started Machine:

```bash
fly volumes show <volume-id> -a <app>
fly ssh console -a <app> -u app -C "df -h /data"
```

#### Migration from a legacy local server

This procedure moves an existing test logbook with approved data onto the Fly
volume. Afterwards Fly is the only authority. Rehearse it first against a **copy** of the
database, in the real image ("Running the server as a container" above).

1. **Stop the writes.** Stop and disable the local unit, and post nothing to the Fly server
   until step 6. `is-active` must answer `inactive`, `is-enabled` must answer `disabled`, and
   nothing may listen on port 8787.
2. **Keep a copy of the source and snapshot the target.** Make the source copy with
   `server/backup.sh` (§3b). Put it outside the directory that its retention purges, with
   mode 400. Take an on-demand Fly snapshot (§3a) immediately before the overwrite.
3. **Replace the target offline.** Use a maintenance environment with exclusive access
   to the volume. Keep the application stopped and prevent automatic restarts. Stop here
   if you cannot guarantee that all database handles are closed. Upload the source copy
   under a staging name on the same volume and check that `PRAGMA integrity_check` returns
   `ok`. Preserve the old database together with any matching `-wal`, `-shm` and
   `-journal` files in a separate directory. Keep those files together for recovery.
   Use maintenance privileges only to
   set the staged copy to owner `app:app` and mode `0600`. Keep the source backup
   read-only. Move the staged copy into place. A file owned by root
   can pass read checks and fail on the first write. Verify that the application user
   can write to the file and its directory. End maintenance and start the application
   with client traffic still paused.
4. **Compare both sides.** Row counts must be equal, and `PRAGMA integrity_check` must answer
   `ok` on both.
   - An older database gains its missing tables on first boot (`entries_fts`,
     `entry_item_types` and `entry_links`, for one from before Block T). The goal waves start
     from an empty volume and never exercise that migration: this is why you rehearse it.
   - **`count(*) FROM entries_fts` cannot detect a failed backfill.** It is an
     external-content table, so a full scan reads `entries` and reports the same number
     either way; assert `entries_fts_docsize` instead (see `search._needs_backfill`).
5. **Check access and search.** A token from the source must still authenticate (200), and a
   `?q=` search must find a known entry.
6. **Repoint the test clients.** Verify that the destination belongs to you and serves
   the migrated database. With the clients paused, update only `server_url` in each
   test client's `~/.loom/config.json` to the verified HTTPS endpoint. Preserve the
   migrated device credentials and file permissions. Resume the test clients and verify
   one capture through the SessionEnd hook against a cold Machine, then read it back
   as a second user.
7. **Retire the local server for good.** Remove its backup from cron (§3b).

**Rollback to the frozen source is possible only before the first hosted write.**
Even a test read can record an event or renew a device token. Stop client traffic
and the hosted server before any rollback. If the hosted database has changed,
keep it authoritative and use its recovery procedure (§3a).

### Client periodic trigger — `loom-process` every 15 min (phase 2, R2.2)

The SessionEnd hook's *kick* is best-effort: it does not survive a crash, a `kill`, or a
WSL shutdown, and it needs a session-detach launcher on the host (see the platform note
below). So the client also runs `loom process` **every 15 minutes**, installed by `bash client/install.sh`
(step 5, idempotent — re-running never duplicates it). The kick still gives the fast path;
the trigger is the safety net, and it is what drives the orphan sweep.

**On a WSL2 host whose `systemctl --user` broke (§1): cron.** `install.sh` takes the cron
branch below and `loom doctor` reports `✓ no systemd unit files installed (cron-branch
host)`. If timer units had been installed before the bus broke, **removing their files does
not stop the timer.** The user manager loaded it at boot and cannot be told to reload
without the bus, so both triggers keep firing until the user manager restarts. Harmless (the processor serialises on a `flock` over `~/.loom/lock`, so
nothing is posted twice) but invisible to `doctor`, which on a cron host only checks the
crontab; it surfaces as unexplained off-schedule passes.

> **Deleting a timer's unit files does not stop the timer.** Stop it first —
> `systemctl --user stop loom-process.timer`, then `disable`, then remove the files. On a
> host where that cannot connect (the broken-bus case above), the only way is to restart
> the user manager: `wsl --shutdown` from Windows. A laptop that sleeps instead of shutting
> down can carry a stale timer for a long time.

How to tell the two triggers apart, in the log and in the act:

- **The signature in `processor.log`.** cron passes land in the first seconds of `:00`,
  `:15`, `:30`, `:45`. A timer (`OnUnitActiveSec=15min` plus systemd's default one-minute
  `AccuracySec`) fires every **16:00**, always at the same second. Two interleaved cadences
  is the tell. A lone pass at any other time is a SessionEnd kick, and `hook.log` has a
  `kick dispatched` line at that second.
- **The parent, caught live.** Poll `pgrep -f 'loom process'` and walk
  `/proc/<pid>/status` → `PPid`: a cron pass descends from `/usr/sbin/cron`, a timer pass
  from `systemd --user`, and a timer pass also carries `INVOCATION_ID` in its environment.
  Poll several times per second: a pass with nothing to do is very short.

**On a host where `systemctl --user` works: user systemd timer.**
`client/timer/loom-process.{service,timer}` are copied to `~/.config/systemd/user/`,
then `systemctl --user daemon-reload` + `systemctl --user enable --now loom-process.timer`.

> Only ONE trigger may be armed per machine. `install.sh` picks the branch by probing
> `systemctl --user is-system-running`; if you switch a host from one branch to the other,
> remove the old trigger — `install.sh --uninstall-trigger` removes **both**, so re-run
> `install.sh --yes` afterwards to arm the one you want.

```bash
systemctl --user list-timers loom-process.timer     # NEXT / LEFT / LAST / PASSED
systemctl --user status loom-process.timer          # timer state
systemctl --user status loom-process.service        # last run's result
journalctl --user -u loom-process -n 50 --no-pager  # what the last runs did
systemctl --user start loom-process.service         # force one pass right now
systemctl --user disable --now loom-process.timer   # stop the periodic trigger
```

After editing the units by hand: `systemctl --user daemon-reload`.

> The units shipped in `client/timer/` are static (`%h/.loom`), but install.sh resolves
> them as it copies: the **installed** `~/.config/systemd/user/loom-process.service` gets an
> `ExecStart=<LOOM_HOME>/venv/bin/loom process --quiet`, an
> `Environment=LOOM_HOME=<LOOM_HOME>` for the `LOOM_HOME` the install actually used, and an
> `Environment=PATH=<the trigger's minimal PATH>` (the same value as the cron block's `PATH=`
> line, below). All three matter: a systemd *user* service
> inherits the **user manager's** environment, not the environment of the shell that ran the
> installer, so without them a non-default `LOOM_HOME` would point the timer at a binary that
> was never created — and even if it started, the pass would resolve its home to `~/.loom`,
> work on a different queue, config and token, and look for `claude`, `git` and a fallback
> gitleaks on a PATH that does not have them (see "the trigger's PATH" below). If you move
> `LOOM_HOME`, or `claude`, `git` or `gitleaks` move, re-run `bash client/install.sh --yes`
> rather than hand-editing.

**Manual verification after installing/updating on a systemd host, WSL2 included (AC-2.2c)** —
do this once per install or update against live systemd. It is the step the automated tests cannot cover (they shim
`systemctl`):

These commands need a working `systemctl --user`, which a broken-bus WSL2 host lacks (§1); on
the cron branch verify with `crontab -l`, `loom doctor` and the pass timestamps in
`~/.loom/log/processor.log` instead.

```bash
bash client/install.sh --yes                        # or --update
systemctl --user is-enabled loom-process.timer      # -> enabled
systemctl --user is-active  loom-process.timer      # -> active
systemctl --user list-timers loom-process.timer     # NEXT is <= 15 min away
systemctl --user start loom-process.service         # one pass on demand
journalctl --user -u loom-process -n 20 --no-pager  # exit status 0
~/.loom/venv/bin/loom doctor                        # trigger check is ✓
```

**WSL2 caveat.** A systemd *user* timer only counts time while the VM is alive: if WSL is
shut down (`wsl --shutdown`, host reboot, the 8-second idle collapse) the clock does not
advance and no run is missed *silently* — it is simply not run. `Persistent=true` in
`loom-process.timer` makes systemd fire the missed run **as soon as the VM comes back**,
and `OnBootSec=5min` covers a cold boot, so the queue catches up within a few minutes of
the next time you open WSL. Corollary: `loom doctor`'s sweep-age check can legitimately
be `⚠` (stale) right after a resume — that is not a fault, re-check after one period.
`linger` (`loginctl enable-linger`) keeps the user manager alive without a login session,
but it cannot keep the VM alive.

**Fallback without `systemctl --user` (macOS, hosts with no user manager): cron.**
install.sh appends a tagged block — same pattern as the `# loom-server-backup` one in §3 —
replacing its own block in place, never duplicating, and preserving every other entry:

```cron
# loom-process
LOOM_HOME=/home/<user>/.loom
PATH=/home/<user>/.loom/venv/bin:<dirs of claude, git, jq, python3>:/usr/bin:/bin:/usr/sbin:/sbin
*/15 * * * * /home/<user>/.loom/venv/bin/loom process --quiet
```

`LOOM_HOME=` and `PATH=` are **crontab environment assignments** (crontab syntax, not
shell): cron's environment is minimal, so without them the periodic pass would work on
`~/.loom` — a different queue, config and token than a non-default install — and would
resolve its binaries on cron's `/usr/bin:/bin`. They apply from their line to the end of the
file, which is why the block is always appended **last**. If you add your own entries
afterwards, put them *above* the block.

**The trigger's PATH (why the `PATH=` line exists, and why it is short).** The unattended
pass still resolves binaries through `PATH`: the summarizer (`claude`, or `claude_bin` from
`config.json`), `git` for project attribution, and a gitleaks you installed yourself when
there is no `$LOOM_HOME/bin/gitleaks`. Under cron's own `/usr/bin:/bin` a homebrew
(`/opt/homebrew/bin`), nvm or per-user (`~/.local/bin`) binary is invisible. That can hide
the scanner too (§7, finding 1). Since D16 install.sh installs a
checksum-verified gitleaks 8.30.1 into `$LOOM_HOME/bin/gitleaks`, loom runs it **by absolute
path**, and with no gitleaks at all capture **pauses** instead of degrading (§6, "Capture
paused") — but `claude` and `git` still need the trigger's `PATH`.

That `PATH` is **minimal and deterministic**, never a copy of your interactive one:
`$LOOM_HOME/venv/bin` first (it is also how install.sh and doctor recognise the line as
theirs), then the directory each of `claude` (or `claude_bin`), `git`, `jq` and `python3` —
plus gitleaks, only when `$LOOM_HOME/bin` has none — resolves from in the shell that ran the
installer, de-duplicated and **in the order they appear on that shell's `PATH`** (so each one
resolves to the very same file it did there), then `/usr/bin:/bin:/usr/sbin:/sbin`.
Nothing else: no `/usr/local/bin` or homebrew prefix is guessed, and a tool living there
brings its own directory. An absolute `claude_bin` is run as is and needs no directory.
Like `python3` for a `#!/usr/bin/env python3` tool, **`node` comes along when claude needs
it**: install.sh reads the first line of the file `claude` (or `claude_bin`) resolves to,
following symlinks, and when it is a `#!/usr/bin/env node` script — how an npm global install
starts it, often from a prefix that is not node's own directory — node's directory is carried
too, under the same order, de-duplication and 900-byte rules, and a node that does not
resolve is reported by name. A native claude binary (the standalone installer, the Homebrew
cask) needs nothing extra.

The reason it must be short: macOS cron silently **drops** an environment line of 999
bytes or more. Apple's cron (`apple-oss-distributions/cron`, tag `cron-52`) reads each line
into a `MAX_ENVSTR` = 1000-byte buffer (`cron/cron.h`) and `load_env` (`lib/env.c`) rejects
an assignment once `strlen(name) + 1 + strlen(value) >= MAX_ENVSTR - 1` — without an error
from `crontab -` or from cron, and the job then runs on `_PATH_DEFPATH` (`/usr/bin:/bin`,
`cron/pathnames.h`). An interactive `PATH` with nvm, Homebrew and system paths can pass that
limit. The symptom is that every scheduled pass fails to find its tools while the SessionEnd
kick (run from an interactive shell) keeps working. So install.sh:

- **reports** a needed binary that does not resolve in your shell (`WARNING: 'claude' is not
  on this shell's PATH ...`) or resolves from a directory a scheduler entry cannot carry
  (relative, or characters outside the whitelist below) — the install still completes, and
  you re-run it once the binary is in place;
- **fails the install** (exit 1, nothing written to the scheduler — your crontab or units
  are left exactly as they were) when the composed `PATH=` line would exceed **900 bytes**,
  a margin below cron's 998. With only a handful of directories that takes very deep install
  locations; move the tools somewhere shorter (or set an absolute `claude_bin`) and re-run.

The systemd unit gets the same value in `Environment=PATH=`, for parity. `loom doctor` has
two rows about it: **trigger scanner parity** (`✓` when the pass will run
`$LOOM_HOME/bin/gitleaks`; a warning when only a PATH gitleaks exists and the trigger's
`PATH` cannot reach it — that pass would pause), and **trigger tool parity** (a warning when
the trigger's `PATH` — or, with no `PATH=` line, cron's `/usr/bin:/bin` — does not resolve
the same `claude` and `git` this shell does, nor the `node` an npm claude starts with: unattended passes would fail to summarize or
attribute). Both are `⚠`, not `✗`: the SessionEnd kick still captures. Re-run
`bash client/install.sh --yes` to fix either.

> **Trust note.** The unattended pass resolves binaries from the directories your `claude`,
> `git`, `jq` and `python3` live in, so any other executable in those directories is
> reachable unattended too — far less than your whole `PATH`, but not nothing. Relative and
> empty `PATH` components (`.`, a trailing `:`) are never carried, since "the current
> directory" means something different in a 15-minute cron job than it does under your
> fingers. install.sh replaces the whole block on its next run, so a hand edit of the
> `PATH=` line does not survive a re-install.

```bash
crontab -l | grep -A3 'loom-process'          # check it
bash client/install.sh --uninstall-trigger    # remove it (timer and/or cron)
```

> **Remove it with `--uninstall-trigger`, not with a hand-rolled `grep`.** The obvious
> `crontab -l | grep -v -A1 'loom-process' | crontab -` is a **no-op**: `-v` selects the
> non-matching lines and `-A1` then re-adds one line of trailing context after each match,
> putting the loom lines straight back — the output is byte-identical to the input, and on
> GNU grep it also injects `--` separators that `crontab -` chokes on. If you must do it by
> hand: `crontab -l | grep -v -F -e '# loom-process' -e 'LOOM_HOME=' -e "PATH=$HOME/.loom/venv/bin" -e '/venv/bin/loom process' | crontab -`
> — note the `PATH=` pattern is anchored on **our** venv path, not on the bare `PATH=`
> prefix: `PATH=` is a shared namespace and dropping your own assignment would quietly
> change what every entry below it can run. And if that leaves an empty crontab, finish with
> `crontab -r` — which is exactly the bookkeeping `--uninstall-trigger` does for you.

**Safety rails on the crontab** (it is a single shared resource with no undo):

- the previous crontab is copied to `~/.loom/backup/crontab.<epoch>` (mode 600) before
  **every** write, install and uninstall alike, *including before a removal* — that is your
  undo;
- if `crontab -l` fails for any reason other than "no crontab for &lt;user&gt;" (denied
  spool, `cron.deny`, a refused macOS permission prompt), install.sh **refuses to write**
  rather than rebuild your crontab from an empty read;
- our block is matched by content (the tag, the `LOOM_HOME=` line, a `PATH=` line carrying
  our venv path, and any line running `/venv/bin/loom process`), never by position, so a
  stray `# loom-process` comment in a hand-edited crontab cannot cost you the entry
  underneath it, and a `PATH=` line of your own is neither read as ours nor removed;
- `LOOM_HOME` must be a plain path — letters, digits and `_ . / @ + -`, no leading `-`.
  Cron passes its command field to `/bin/sh`, so a path containing `;`, `|`, `&&`, backticks,
  `$( )`, quotes, a bare space or `%` is **rejected** (both branches) with a warning instead
  of being escaped; the install still succeeds, only the trigger is skipped;
- the `PATH=` value is whitelisted *per component* under a slightly wider rule — cron reads
  an assignment value literally, so `:` (the separator itself) is allowed there, while a
  newline, a CR or a `%` (cron's "the rest of the line is stdin" separator) never is. A
  needed binary whose directory cannot be written safely is **left out** of the trigger's
  `PATH`, with a warning on stderr naming the binary (never the directory); the line is
  still written for the rest.

Hosts with neither `systemctl --user` nor `crontab` get a warning from install.sh (the
install still succeeds) and `loom doctor` reports the missing trigger. `launchd` support
on macOS is deliberately out of scope, because cron is present there.
Set `LOOM_SKIP_TRIGGER=1` to skip step 5 entirely (CI, or a host whose scheduler is
managed by other means).

> **Platform note — macOS.** macOS does not ship `setsid`, so `client/hooks/sessionend.sh`
> detaches the kick with `python3` there. With neither launcher the kick is skipped, the
> marker waits in `~/.loom/queue/`, and the entry lands on the next periodic pass (≤ 15 min
> while the machine is awake) instead of within seconds. §5 → "Supported platforms" has the
> tiers and the one case that no signal reports.

### Client plugins (D23)

A client plugin is a Python distribution installed into the client's venv that declares
an entry point in `loom.client_plugins`. After each `loom process` pass, every entry the
pass stored is handed to every plugin, each in a child process of its own.

```bash
~/.loom/venv/bin/pip install <distribution>     # install one (pip uninstall removes it)
~/.loom/venv/bin/loom doctor | grep 'client plugins'
grep -P '\tplugin_(done|failed)\t' ~/.loom/log/processor.log | tail
```

- **`plugin_done` / `plugin_failed`:** one line per plugin and entry, with its name, the
  entry id and, on failure, `exit=<n>`, `timeout`, `error=<type>`, `not_installed` (the
  distribution was uninstalled meanwhile) or `body_refused` (below). A plugin's own output
  is discarded; it keeps its own log if it needs one.
- **What a plugin is handed:** the stored entry, and its redacted extract only when the
  project keeps extracts (`store_extracts`, D22). For a project that keeps none the
  plugin is still called, with an empty extract.
- **`body_refused`:** a body a plugin sends with `loom.server_request` is scanned first
  with the scanner of step 8 (gitleaks ∪ regex). A finding, or a scan that cannot run,
  sends nothing and raises `loom.plugins.BodyRefused` in the plugin; the line appears
  when the plugin does not catch it. Neither the body nor the value found is logged. A
  request without a body is not scanned.
- **`spool not removed file=<name> error=<type>`** (session `plugins`): a file in
  `~/.loom/plugins_spool/` could not be deleted, so its entry was not run and the pass
  stopped running plugins. Fix the directory's permissions (it is `0700`, yours) or
  remove the named file; the next pass carries on from there.
- **Timeout:** `plugins.timeout_s` in `config.json` (default 600 s, 1–3600). Past it the
  run ends as `timeout`.
- **Nothing of a run outlives it.** When a run ends, however it ends, its process group is
  killed: the plugin and whatever it started without leaving that group (a process that
  calls `setsid` itself escapes it). If the pass dies first, the plugin kills its own
  group within a second.
- **Nothing a plugin does costs or delays a capture.** Plugins run after the pass has
  settled every entry and released its lock. The pass leaves its entries in
  `~/.loom/plugins_spool/` and takes `~/.loom/plugins.lock` without waiting: if another
  pass is running plugins, that one takes the new entries too, and otherwise the next pass
  does. No capture waits for a plugin, and two plugin runs never overlap; the pass that
  holds the lock runs the plugins before it exits, so under systemd the timer's next pass
  starts after that run. A plugin's work for an entry is not retried, and with no plugin
  installed a pass deletes what is left in the spool (`plugin_spool_dropped`).

---

## 3. Backup and restore

One mechanism per topology. Use the one for your server:

- **3a**: a server on Fly.io.
- **3b**: a local test server with its SQLite file on disk.
- **3c**: a server on Kubernetes.
- Docker Compose is in `docs/SERVER-GUIDE.md` Part 2 §8.

All of these are for SQLite; on PostgreSQL the procedure is `docs/POSTGRES-BACKUP.md`.

**If you move off SQLite, retire its backup schedule too.** A schedule that stays keeps
copying the old database and keeps reporting success, while nothing backs up the new one. The
steps are in `docs/DATABASE.md` §4.

### 3a. Fly.io — volume snapshots (DESIGN.md D8)

**Decision (D8).** On Fly, the backup is Fly's own daily block-level snapshot of the app's
volume. The shipped `fly.toml` configures a retention of **14 days**. There is no off-volume
copy: D8 names the trigger that would add one. Decide if that is sufficient for your data
before you store real data.

| Property | Value |
|---|---|
| Mechanism | Fly automatic daily volume snapshot (block-level, stored by Fly, survives loss of the volume's host) |
| **RPO** | **≤ 24 h** — entries written after the last snapshot are lost in a volume-loss event. |
| RTO | The time to create a volume from the snapshot, clone the Machine onto it, verify, and destroy the old one. It depends on the size of the volume: measure it in your own drill. |
| Retention | **14 days** (configuration option). `fly.toml [mounts].snapshot_retention = 14` covers volumes a future deploy creates; an existing volume needs the by-hand command below. |
| Alerting | **None.** Fly does not alert on a missing snapshot. The monthly check below is the only oracle. |
| What it does NOT give | A copy independent of the Fly account (lose the account, lose the snapshots), keys Fly does not hold, application-level consistency (a block snapshot of a live SQLite is crash-consistent: the WAL replays on open). |

**Apply the retention to the existing volume — a one-time, by-hand step** (the
`fly.toml` key does not touch volumes that already exist):

```bash
fly volumes update <volume-id> --snapshot-retention 14 -a <app>
fly volumes show   <volume-id> -a <app>        # confirm "Snapshot retention: 14", "Scheduled snapshots: true"
```

**Snapshot on demand before anything that rewrites `/data`** — a data migration (§2), a
schema-changing deploy, a restore:

```bash
fly volumes snapshots create <volume-id> -a <app>
fly volumes snapshots list   <volume-id> -a <app>   # wait for STATUS=created
```

**Restore — into a NEW volume, never over the live one.** A volume attaches to one Machine
at a time and there is exactly one Machine (AC4), so the restore is a clone-and-replace.
Use the region of your volume for `<region>`. Isolate the app from client traffic
before cloning. Maintain isolation until only the chosen Machine is serving. If you
cannot guarantee that isolation, stop here.

```bash
# 1. Pick the snapshot. Automatic ones are daily; on-demand ones are whatever you took.
fly volumes snapshots list <volume-id> -a <app>

# 2. Clone the Machine onto a new volume restored from that snapshot ('last' = newest).
#    The clone gets a NEW volume named loom_data in the same region; the old Machine and
#    volume are untouched until step 4.
fly machine clone <machine-id> -a <app> -r <region> --from-snapshot <snapshot-id|last>

# 3. Verify on the CLONE before touching anything else: it must answer health, an
#    authenticated read AND a `?q=` search — the FTS5 index is what a naive restore loses.
fly machine list -a <app>                                   # note the new Machine id
fly ssh console -a <app> -u app --machine <new-id> \
  -C "python -c \"import sqlite3; c=sqlite3.connect('/data/loom.db'); \
      print(c.execute('PRAGMA integrity_check').fetchall()); \
      print([(t, c.execute(f'select count(*) from {t}').fetchone()[0]) \
             for t in ('users','projects','project_paths','entries','entry_item_types','entry_links')])\""
# Open a shell on the clone for the checks below. Exit it before step 4.
fly ssh console -a <app> -u app --machine <new-id>
```

Inside the clone, check `/api/health` on `http://127.0.0.1:8080`. Using an
authenticated test client against that same loopback address, check a known
project and search its entries for an expected term. Keep credentials out of
command arguments. Compare the returned entries and counts to the snapshot's
expected contents. Stop on any mismatch or if you cannot verify the clone.
For a drill, follow “Restore drill” below and leave the original intact.

```bash
# 4. Only when step 3 passed: retire the old Machine, then its volume. This is the
#    destructive step and it is deliberately last. Afterwards exactly one Machine remains.
fly machine destroy <machine-id> -a <app> --force
fly volumes destroy <volume-id> -a <app>
fly status -a <app>                                        # exactly one Machine (AC4)

# 5. The volume a clone creates is born with Fly's DEFAULT retention (5 days), not the
#    14 in fly.toml — that key only governs volumes `fly deploy` creates. Re-apply it:
fly volumes update <new-vol-id> --snapshot-retention 14 -a <app>
fly volumes show   <new-vol-id> -a <app>                   # Snapshot retention: 14

# 6. From here on, <machine-id> and <volume-id> in this runbook mean the clone and its volume.
```

Between steps 2 and 4 the app briefly has two Machines. The Fly proxy may route to either;
do the verification through `--machine <new-id>` and do not leave the app in that state.

**Monthly check** — do it together with the cost check in §2:

```bash
fly volumes snapshots list <volume-id> -a <app>   # newest CREATED AT < 24 h; about one row per day of retention
```

If the newest snapshot is older than a day, or the list is short, the backup has silently
stopped and nothing else will say so.

### Restore drill

A snapshot that was never restored is a hope, not a backup. Perform the restore above once
against the deployed app, and repeat it after any change to the Machine, the volume or the
image's storage layout. A drill may stop before step 4 — destroy the clone and its volume
instead of the original — and still prove the mechanics. Keep the dated record of each drill in
your private operations notes. Know this before you start:

1. **A restored volume is born with retention 5, not 14.** `fly.toml`'s
   `snapshot_retention` governs only volumes `fly deploy` creates; `fly machine clone
   --from-snapshot` uses Fly's default. Step 5 of the procedure above corrects it.
2. Between steps 2 and 4 the Fly proxy may route the public `/api/health` to the started
   clone while the original stays `stopped` — convenient for verification, but it means
   the app serves from the restored copy before anyone decided it should. Do not leave
   the two-Machine state standing.
3. **A drill against an empty database proves only the mechanics.** The authenticated
   read and the `?q=` search in step 3 need users, entries and an FTS index worth
   searching, so seed the drill with representative synthetic entries.

### 3b. Localhost server (isolated tests only)

Script: `server/backup.sh` — a consistent copy using SQLite's online backup API (through
the server venv's Python), checked with `PRAGMA integrity_check` before it counts. It keeps
the newest `LOOM_BACKUP_KEEP` copies (configuration option, default 56). The Compose
topology's `backup` service runs the same script (`docs/SERVER-GUIDE.md` Part 2 §8).

```bash
LOOM_DB=~/.loom-server/loom.db bash server/backup.sh
# -> ~/.loom-server/backups/loom-<UTC time>.db  (purges what it named past LOOM_BACKUP_KEEP)
```

Backups from releases before D18 are named `loom-<date>-<time>.db`; the script never purges a name
it does not write, so delete those by hand once they are not needed.

**Scheduling (cron):**

```cron
# loom-server-backup
0 3 * * * /home/<user>/<repo>/server/backup.sh >> /home/<user>/.loom-server/backup.log 2>&1
```

> **If the authority moves to another server, remove this entry** with `crontab -e`. Left
> installed, it keeps running and keeps reporting success, but it copies a database that
> nobody writes to. It does not protect the new server: configure that server's own backup.

To view/edit: `crontab -l` / `crontab -e`. On machines without cron, run it by hand or
hook it to server startup.

**Restore an isolated test server.** Stop the unit with `systemctl --user stop
loom-server` or shut down the fallback process. Ensure all database handles are
closed and the server cannot restart. Keep the existing database and all its
sidecars (`-wal`, `-shm`, `-journal` if present) together in a separate, protected
directory. Stage a copy of the selected backup as the service user, check that
`PRAGMA integrity_check` returns `ok` and set permissions to `0600`. Only then move
the copy to the vacant database path. Start the test service using §2 and verify
a known entry and a search. On failure stop the service before restoring the
complete original set.

> The backup inherits the sensitivity of the data (same host, same permissions) — DESIGN §8.
> Never restore this file to run a second server beside the authoritative one: two live servers
> on two SQLite files split the logbook silently.

### 3c. Kubernetes (DESIGN.md D24)

For a server deployed with `docs/SERVER-GUIDE.md` Part 3, which explains each piece. Run the
commands from your own directory, the one with your `kustomization.yaml`. Replace each `<…>`
first. Paste one block at a time: every block works in bash and in zsh, and stops at the first
command that fails.

The figures in this table follow from the shipped configuration options: `LOOM_BACKUP_INTERVAL`
(6 h), `LOOM_BACKUP_KEEP` (56) and the pull schedule of the guide. Calculate them again if you
change one.

| Property | Value |
|---|---|
| Mechanism | `server/backup.sh` in the `backup` container of `loom-0`, into the claim `loom-backups`; another machine pulls the copies out of the cluster |
| **RPO**, while backups and pulls succeed | Volume lost: the interval plus the time one backup takes, **about 6 h**. Cluster lost: that plus the time between two pulls, **about 12 h** with the 6-hourly pull. While they fail, the loss grows until someone acts on the alert |
| Retention | The newest 56 copies in the cluster: 14 days of scheduled backups at 6 h, less for each restart of the pod and each backup by hand, because those add copies too. A held copy (`backup.sh --hold`, before an upgrade) stays besides those until you delete its marker. 30 days on the machine that pulls |
| Alerting | The pull fails when it cannot reach the server, when a copy arrives damaged, or when the newest backup there is more than 13 h old; cron mails that if the machine delivers mail. In the cluster, **nothing**: the pod stays `2/2 Running` while backups fail, and only the container's log says `BACKUP FAILED` |

**Back up now** — before an upgrade (before its `kubectl apply`, SERVER-GUIDE Part 3 §7), a
restore, or anything that rewrites `/data`:

```bash
kubectl -n loom exec loom-0 -c backup -- /app/server/backup.sh
```

It answers `backup.sh: wrote /backups/loom/loom-<UTC time>.db (… bytes, integrity_check ok)`.
Add `--hold` before an upgrade: that copy then stays until you release it.

**Weekly check:**

```bash
kubectl -n loom logs loom-0 -c backup --tail=4
kubectl -n loom exec loom-0 -c backup -- df -h /data /backups
```

The last `wrote` line has the UTC time of the newest backup in its name: not older than
`LOOM_BACKUP_INTERVAL` (6 h by default) plus the time one backup takes. There is no `BACKUP FAILED`
after it.

When backups fail, the lines above `BACKUP FAILED` give the cause.

- `no source database at …`: on the very first start, the server had not created the database
  yet, and the next try succeeds. Later, the database file is gone: restore the newest backup.
- `has no table …`: the database file exists without its tables. On the very first start the
  server was creating them, and the next try succeeds. Later, the live file is damaged: treat it
  as the next case.
- `integrity_check … is not ok`: the copy is damaged, usually because the live database is.
  Delete no older backup, and restore the newest one.
- `database or disk is full`: `/backups` is full (`df` above). A lower `LOOM_BACKUP_KEEP` frees
  nothing by itself, because old copies are deleted only after a new one is written, and that
  one does not fit. Free the space by hand. First see that the machine that pulls has the
  copies (`ls ~/loom-offsite`). This deletes the older half of the copies in the cluster, never
  the last one and never a held one:

  ```bash
  kubectl -n loom exec loom-0 -c backup -- /app/server/backup.sh --free-half
  ```

  Back up now, and run it again if that still fails. When only one copy is left and a second one
  does not fit, the claim is too small. Then make it last: set `LOOM_BACKUP_KEEP` in
  `kustomization.yaml` to the number of copies that the command left, or less, apply and delete
  the pod; or give `loom-backups` more room with a patch, if your storage class has
  `allowVolumeExpansion`.

**A node is lost** (`kubectl get nodes` says `NotReady`, and `loom-0` stays `Terminating`).
Kubernetes starts no second `loom-0`, because it cannot know whether the first one still runs.
That protects the database. **Never force it with `kubectl delete pod --force`**: if the node
is only cut off, two servers then write to one database.

1. If the node comes back, `loom-0` starts again by itself.
2. If it does not, first make sure that it is **off**: power it off or delete the machine at
   your provider. Only then tell the cluster, which removes the pod and makes a new one on
   another node. A network disk follows it, and that can take some minutes:

   ```bash
   kubectl delete node <the lost node>
   ```
3. With a **local** disk, both volumes are gone with the node, the backups too, and `loom-0`
   stays `Pending`. Make an empty backups claim, then restore the newest **off-cluster** copy
   (below, from step 3):

   ```bash
   kubectl -n loom delete pvc loom-backups && kubectl apply -k .
   ```

**Restore, and the drill** — into a NEW volume, never over the live one. In another cluster,
SERVER-GUIDE Part 3 §8b says how to begin; `kubectl config current-context` says where you are.

**1. Take the backup out of the cluster**, or use the newest copy of the machine that pulls. The
first block lists the backups, the second one fetches the one you chose.

```bash
kubectl -n loom exec loom-0 -c backup -- /app/server/backup.sh --export | tar -tvf -
```

```bash
mkdir -p ~/restore && chmod 700 ~/restore &&
kubectl -n loom exec loom-0 -c backup -- /app/server/backup.sh --export \
  | tar -C ~/restore -xf - loom-<UTC time>.db
```

**2. Mark the server you leave**, if it still answers, now that the backup is taken. The
restored server must not know this entry: that is how the drill tells the two apart. The entry
stays in the logbook of the server you leave, so use a project that you keep for tests. The
token is `token` in a client's `~/.loom/config.json`.

```bash
TOKEN='<a device token>'
REMOTE='<the remote of a registered test project>'
MARKER="drillmarker$(date -u +%Y%m%d%H%M%S)"
```

```bash
kubectl -n loom exec -i loom-0 -c loom -- env TOKEN="$TOKEN" REMOTE="$REMOTE" MARKER="$MARKER" python - <<'PY'
import hashlib, json, os, urllib.request
marker = os.environ["MARKER"]
text = f"## Notes\n\n- [fact] Restore drill: {marker} was written after the backup.\n"
body = {"project_remote": os.environ["REMOTE"], "session_id": marker, "content_md": text,
        "content_hash": hashlib.sha256(text.encode()).hexdigest()}
request = urllib.request.Request(
    "http://127.0.0.1:8080/api/entries", data=json.dumps(body).encode(),
    headers={"Authorization": "Bearer " + os.environ["TOKEN"], "Content-Type": "application/json"})
urllib.request.urlopen(request, timeout=10)
print("marker stored:", marker)
PY
```

**3. Fill a new claim** with the backup. The server keeps running; a bad file changes nothing.

```bash
../loom/deploy/kubernetes/restore.sh loom ~/restore/loom-<UTC time>.db
```

**4. Switch.** First put the claim name that `restore.sh` printed in `claimName` in
`kustomization.yaml`. Then:

```bash
kubectl apply -k . &&
kubectl -n loom delete pod loom-0 --ignore-not-found &&
kubectl -n loom wait --for=create pod/loom-0 --timeout=60s &&
kubectl -n loom wait --for=condition=Ready pod/loom-0 --timeout=300s
```

**5. Verify**: health, an authenticated read AND a `?q=` search, on the restored data. `NEW` is
the claim that `restore.sh` printed. `WORD` is a word of an entry that is in the backup. `TOKEN`
is a device token, as in step 2. The last line keeps the `MARKER` of step 2 and leaves it empty if
you skipped that step or opened a new terminal.

```bash
NEW='<the new claim>'
WORD='<a word you expect>'
TOKEN='<a device token>'
MARKER="${MARKER:-}"
```

```bash
CLAIM=$(kubectl -n loom get pod loom-0 -o jsonpath='{.spec.volumes[?(@.name=="data")].persistentVolumeClaim.claimName}')
kubectl -n loom exec -i loom-0 -c loom -- env TOKEN="$TOKEN" CLAIM="$CLAIM" NEW="$NEW" WORD="$WORD" MARKER="$MARKER" python - <<'PY'
import json, os, sys, urllib.parse, urllib.request
env = os.environ
def get(path):
    request = urllib.request.Request("http://127.0.0.1:8080" + path,
                                     headers={"Authorization": "Bearer " + env["TOKEN"]})
    return json.load(urllib.request.urlopen(request, timeout=10))
def hits(word):
    return sum(len(get(f"/api/projects/{p['id']}/entries?q={urllib.parse.quote(word)}")["entries"])
               for p in projects)
health = get("/api/health")["status"]
projects = get("/api/projects")["projects"]
found, late = hits(env["WORD"]), hits(env["MARKER"]) if env["MARKER"] else 0
print(f"health {health}; {len(projects)} projects; {found} entries with {env['WORD']!r}; claim {env['CLAIM']}")
wrong = [text for bad, text in [
    (health != "ok", "the server is not healthy"),
    (env["CLAIM"] != env["NEW"], f"the pod does not mount {env['NEW']!r}"),
    (not found, "the search finds nothing"),
    (late, "the marker is there: this is the server you left, not the backup"),
] if bad]
if not env["MARKER"]:
    print("no MARKER: only the claim's name says that this is the restored database")
sys.exit("DRILL FAILED: " + "; ".join(wrong) if wrong else print("DRILL PASSED"))
PY
```

Then, for the server that people use, `curl -sf https://loom.example.com/api/health` from a
client machine proves the way in.

**6. Only when step 5 says `DRILL PASSED`**, delete the claim you left. With most storage
classes this deletes the disk. The first block lists the claims, and then the one in use, which
you keep:

```bash
kubectl -n loom get pvc &&
kubectl -n loom get pod loom-0 -o jsonpath='{.spec.volumes[?(@.name=="data")].persistentVolumeClaim.claimName}{"\n"}'
```

```bash
kubectl -n loom delete pvc <the old claim>
```

Until step 6, the way back is the old name in `claimName` and step 4 again. **If the old claim
is `loom-data`, step 6 is not final**: that claim is in the manifests, so the next
`kubectl apply -k .` makes it again, empty and unused.

**Rollback.** The image and the data roll back separately, as on Fly (§2). **An older server on a
database that a newer one has migrated is not supported**, so decide first which case you have:

- **The new version changed the schema, or you do not know.** Go back to the held copy that the
  upgrade made (SERVER-GUIDE Part 3 §7). Put the previous tag in `newTag`, and do not apply it
  yet. Do step 1 above with the name of the held copy, then steps 3 to 5. The `apply` of step 4
  starts the old version on the restored data. Entries written since the upgrade stay on the
  volume you leave.
- **The release notes of the new version say that the schema is the same.** Put the previous tag
  in `newTag`, then:

  ```bash
  kubectl apply -k . &&
  kubectl -n loom delete pod loom-0 &&
  kubectl -n loom wait --for=create pod/loom-0 --timeout=60s &&
  kubectl -n loom wait --for=condition=Ready pod/loom-0 --timeout=300s
  ```

`kubectl rollout undo` is not the way: it changes the cluster and not your files, and the next
`kubectl apply -k .` undoes it.

---

## 4. Adding / removing users and machines

On Fly every command below runs inside the Machine (§2 → "Administering users"). The examples
use a local `LOOM_DB` for brevity.

```bash
cd <repo>
export LOOM_DB=~/.loom-server/loom.db
# Add a user AND invite their first machine — prints a single-use enrolment code, never a token
.venv/bin/python -m server.admin invite --name dev2 --email dev2@example.test     # --ttl 24h default
.venv/bin/python -m server.admin invite --email dev2@example.test                 # their second machine
.venv/bin/python -m server.admin listusers
.venv/bin/python -m server.admin listdevices [--email dev2@example.test]
.venv/bin/python -m server.admin revokedevice --id 3                              # ONE machine, lost or stolen
.venv/bin/python -m server.admin revokedevice --id 3 --no-cascade                 # ONE machine, replaced (retire)
.venv/bin/python -m server.admin deactivate --email dev2@example.test             # the person: every token of theirs
.venv/bin/python -m server.admin revoke-orphans                                   # once, on the D19 upgrade (§2)
.venv/bin/python -m server.admin promote --email dev2@example.test                # role admin (D20)
.venv/bin/python -m server.admin demote --email dev2@example.test                 # role member
.venv/bin/python -m server.admin extracts --remote github.com/org/repo off        # D22: stop keeping its extracts
.venv/bin/python -m server.admin extracts --remote github.com/org/repo off --purge  # …and delete the stored ones
.venv/bin/python -m server.admin extracts --remote github.com/org/repo on
.venv/bin/python -m server.admin access-requirement                               # D27: the access policy this database needs (§2)
# Break-glass: a permanent token printed once (pre-#20 flow; still valid, never expires)
.venv/bin/python -m server.admin adduser --name dev2 --email dev2@example.test
```

**Roles (D20).** Every user is a `member` (`invite` and `adduser` create members, and an
existing database's users all start as members); `listusers` shows the role in its last
column. **Bootstrap the first admin** by promoting an existing user, normally yourself
right after your own `invite` and `loom enroll`:

```bash
.venv/bin/python -m server.admin promote --email dev2@example.test   # -> User dev2@example.test promoted to admin.
```

Once there is an active admin the server never loses its last one: `demote` and
`deactivate` of the **last active admin** exit 1 with `last_admin` and change nothing, so
promote the successor first. A deactivated admin does not count. `promote`/`demote` of a
user who already has that role says so and changes nothing; an unknown email exits 1.
They are the only `admin.py` commands that record an `auth_events` row (`promoted` /
`demoted`, with no actor, since nobody is signed in to a shell); the other commands
record none, as before (retention of these rows: "Settings for the web's writes" below).

**From the web (D20, DESIGN §6.4).** An admin does the same in the browser: `loom ui` →
*Users* (`/ui/admin/users`) lists every user with their role, state, pending invitation and
machines. **Invite** (email, name, role) has `invite`'s semantics — a new email creates the
user with that name and role, a known one keeps both and gets a new 24 h code — and shows
the invitation link once. **Deactivate** and **Change role** have `deactivate`'s and
`promote`/`demote`'s effects, the last-admin refusal included (`409 last_admin`), and each
live machine has a **Retire** and a **Revoke (lost or stolen)** button (`revokedevice
--no-cascade` and `revokedevice`; "Retire or revoke" below). Every web change records an
`auth_events` row naming the admin (`user_invited`, `user_deactivated`, `promoted`,
`demoted`, `device_retired`, `device_revoked`); a member gets `403` on that page.

**Settings for the web's writes (D20).** Three server settings, read from the environment
(`fly.toml [env]`; on Compose, the `loom` service's `environment:` in
`deploy/compose/docker-compose.yml`; on Kubernetes, the ConfigMap `loom-config`, through your
own `kustomization.yaml`):

| Setting | Default | What it does |
|---|---|---|
| `LOOM_PUBLIC_URL` | Fly: `https://$FLY_APP_NAME.fly.dev`; Compose: `https://${LOOM_DOMAIN}`; Kubernetes: the ConfigMap's; otherwise none | The URL people open the UI at. Every `/ui` write must come from that origin (`403 bad_origin` otherwise), so set it whenever the browser reaches the server under another name. With no URL at all, every write — sign-out, "Add a machine", "Revoke", the *Users* forms — answers `403 public_url_unset` while browsing still works, and startup logs one `WARNING` from the logger `uvicorn.error.loom.public_url`: `public_url_unset: no LOOM_PUBLIC_URL (or FLY_APP_NAME), so every /ui write is refused (D20)`. Seeing it after a deploy means: set `LOOM_PUBLIC_URL` and restart |
| `LOOM_SETUP_CODE_TTL_S` | `600` (10 minutes) | Life of a setup code from *My machines* → "Add a machine", in seconds; read when a code is issued. A non-positive or non-numeric value is the default |
| `LOOM_AUTH_EVENTS_RETENTION_DAYS` | `180` | `auth_events.client_ip` (the address of every web action and sign-in) is **personal data**, so the server deletes `auth_events` rows older than this many days every time it starts. A non-positive or non-numeric value is the default |

Revoking a machine or deactivating a person also ends their open web-UI sessions (D14) on
their next request; there is nothing UI-specific to revoke.

`revokedevice --id` takes **any** id of the machine's chain (the `chain` column of
`listdevices` names it by its first token) and revokes the whole chain: every token the
machine has renewed through, so no older one keeps working. `deactivate` does it for every
machine of the person at once, **expires their pending enrolment codes** and refuses their
break-glass `adduser` token, and prints how many tokens and codes it revoked and expired.
It is **one-way** for machines and codes: there is no `reactivate`, and flipping
`users.active` back by SQL brings no machine and no code back (only a break-glass token,
which was refused, not revoked). A returning person is re-created with a new email (or by
SQL) and enrols again.

**The issuer cascade (D20).** A machine added from the web (*My machines* → "Add a
machine") was enrolled with a setup code that names the machine whose `/ui` session issued
it. Every chain revocation — `revokedevice`, `deactivate`, the web's "Revoke" and B2's
re-enrolment — also revokes, in the same transaction, every chain minted from a setup code
one of the revoked tokens issued, then the chains those issued, until nothing changes; and
it expires every code still unredeemed, setup code or web invitation, that any of those
tokens issued. A web invitation that someone already redeemed is not followed: the person
it invited keeps their machine. Machines enrolled from an `admin.py invite` name no
issuer, so revoking another machine never reaches them. The counts `revokedevice` and
`deactivate` print include the cascade.

**Retire or revoke (D20).** *Retiring* a machine — `revokedevice --id N --no-cascade`, or
"Retire" in the web — revokes its chain and expires every code its tokens issued that
nobody redeemed yet, **without** the cascade: a machine added from it keeps working, and
nothing else is touched. Use it for a machine that was **replaced**, sold or wiped: the
normal way to replace a laptop is "Add a machine" from the old one, enrol the new one, then
retire the old one. Use plain `revokedevice` ("Revoke (lost or stolen)" in the web) for a
machine that was **lost or stolen**: whoever holds it may have added machines from it.
`--no-cascade` prints `Device token N and its renewal chain retired (<n> token(s); …)`, or
the same `error:` line and exit 1 when the chain has no live token. Neither form of
`revokedevice` records an `auth_events` row (of `admin.py`'s commands only `promote` and
`demote` do); the web's Retire and Revoke record `device_retired` and `device_revoked`.

**An enrolment code sent to the wrong person or channel** is not a reason to `deactivate`
(that kills the person's working machines). Expire that user's unredeemed codes, then send
a fresh `invite`. The image has no `sqlite3` binary; Python's own CLI does the same:

```bash
.venv/bin/python -m sqlite3 "$LOOM_DB" "UPDATE enrolment_codes SET expires_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') WHERE redeemed_at IS NULL AND expires_at > strftime('%Y-%m-%dT%H:%M:%SZ', 'now') AND user_id = (SELECT id FROM users WHERE email = 'dev2@example.test')"
# On Fly, inside the Machine (the volume's LOOM_DB is /data/loom.db):
fly ssh console -a <app> -u app -C "python -m sqlite3 /data/loom.db \"UPDATE enrolment_codes SET expires_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') WHERE redeemed_at IS NULL AND expires_at > strftime('%Y-%m-%dT%H:%M:%SZ', 'now') AND user_id = (SELECT id FROM users WHERE email = 'dev2@example.test')\""
```

Send the enrolment code through the team's channel; it is useless once redeemed and dead
after its TTL. Device tokens live 90 days and renew themselves while the machine keeps
running passes; a machine idle for longer than that re-enrols with a fresh invitation.

**Re-enrolling a machine** (a reinstall, a token rejected after a long idle) is a fresh
`invite` for the same email and `loom enroll` on that machine. When the machine re-enrols
with the **same server** it already uses, the client sends its current token along and
the server revokes that token's whole chain (D19 B2): `listdevices` then shows the old
chain `revoked` and the new token `active`, with nothing to run. Only a live device token of the invited person counts: a machine
moving from another server, one whose `config.json` is gone, or a laptop handed to
someone else (invited under their own email) leaves the old chain alive, so revoke it
with `revokedevice --id` as above.

---

## 5. Onboarding another dev machine

Requirements: `git`, `jq`, `uv` (or `python3 -m venv`), `claude` (same version as
`contract/VERSION`), a session-detach launcher for the kick (`setsid` **or** `python3` —
see "Supported platforms" below), `curl`, `tar` and `sha256sum` or `shasum` (install.sh
downloads gitleaks with them), and HTTPS access to `<app>.fly.dev` and to `github.com`.
**gitleaks is mandatory (D16)**: install.sh downloads the official gitleaks **8.30.1**
release asset for darwin/linux × x64/arm64, verifies its sha256 against the values pinned
in the script, and installs it as `~/.loom/bin/gitleaks` (no sudo). A checksum mismatch or
another platform aborts the install with nothing installed; on another platform install
gitleaks 8.30.1 on your `PATH` yourself and run the installer with `LOOM_SKIP_GITLEAKS=1`.
An offline machine can be given the asset with `LOOM_GITLEAKS_TARBALL=<path to
gitleaks_8.30.1_<os>_<arch>.tar.gz>` — it is verified exactly like a download. Before this
flow, the operator runs `invite` for this machine through §2 → “Administering users”
(inside the Fly Machine, against the mounted database) and sends the **enrolment code**
through the team's agreed channel. The code is single-use and expires (24 h by default);
nothing permanent ever travels. Step 3 reads it at a hidden prompt — there is no flag to
pass it on the command line, so it cannot land in shell history.

**Onboarding with a link (D19).** When the server knows its public URL (`LOOM_PUBLIC_URL`;
on Fly it defaults to `https://<app>.fly.dev`; SERVER-GUIDE Part 1 §7), `invite` ends with
an **invitation link**, `https://<app>.fly.dev/ui/join#code=…`, and that link is what the
operator sends instead of the bare code. Opened in a browser, it shows a static page with
the steps below; the code rides in the link's fragment, which the browser never sends to
the server. At step 3 the engineer pastes the **whole link** at the same hidden prompt,
in place of the bare code. If `invite` printed no link (a hint on stderr says why), pass
`--public-url https://<app>.fly.dev` or send the bare code as before.

```bash
# 1. Clone the tool's repo
git clone <repo-url> loom && cd loom

# 2. Install the client (creates ~/.loom, installs the checksum-verified gitleaks 8.30.1 in
#    ~/.loom/bin, the venv, the hook in settings.json with a backup, the skills, the 15-min
#    periodic trigger — systemd user timer, or cron, see §2 — and the loom block in
#    ~/.claude/CLAUDE.md that makes the agent run `loom check` at task start)
bash client/install.sh            # asks to confirm each merge; --yes for non-interactive

# 3. Enrol this machine: paste the invitation link (or the bare enrolment code) at the
#    hidden prompt. The machine mints its own 90-day device token, written to
#    ~/.loom/config.json (600) and renewed silently.
~/.loom/venv/bin/loom enroll --server-url=https://<app>.fly.dev
#    The machine is listed server-side under its short host name (the part before the
#    first dot, so no network domain; 'device' if there is none); --device-name=NAME
#    sends NAME verbatim instead. A machine enrolled by an older client that sent the full
#    host name keeps that name until it re-enrols.

# 4. Verify the environment (all ✓ except, at most, optional warnings)
~/.loom/venv/bin/loom doctor      # includes "device token expires … (N days left; renews automatically …)"

# 5. Register a project (inside its repo, which must have a git remote; NO real customer data)
cd <project-repo> && ~/.loom/venv/bin/loom register
#   or the /loom-register skill from Claude Code

# 6. A project a teammate already registered is NOT captured from this machine until you
#    say so here (D9: enrolment leaves the machine in opt-in mode). Inside that repo:
~/.loom/venv/bin/loom enable      # loom disable records the "no"; loom status lists what was skipped
#    Capture starts at that moment (D9): older sessions of the repo
#    are read once, never summarized, and logged as dropped_before_enable.
#    You do not have to remember this: the CLAUDE.md block makes the agent run `loom check`
#    at the start of a task, and in a registered-but-undecided repo it asks you once.
~/.loom/venv/bin/loom check       # not_registered | registered_undecided | enabled | disabled | unknown

# 7. See what Loom holds, in a browser, signed in (D14; D20: My machines, Sign out)
~/.loom/venv/bin/loom ui          # the projects overview;  loom ui <project> opens that project
#    WSL2: Python finds no browser on a stock install, so the link is always printed too
#    (single-use, 2 minutes). To have it open by itself: sudo apt install wslu, then
#    export BROWSER=wslview   (or BROWSER=explorer.exe) in your shell profile.
```

`loom init --server-url=…` (a permanent `adduser` token at a hidden prompt, no lifetime
keys) remains the break-glass form of step 3; `loom doctor` flags such a token with a `⚠`
and suggests `loom enroll`.

From then on, whenever a Claude Code session closes in a registered repo, the hook marks
the transcript and launches the processor (kick); the entry appears in the logbook within
seconds. **No manual `loom process` is needed any more**: whenever the kick does not run
(crash, `kill`, WSL shutdown, or no launcher at all — see the table below and §2) the
periodic trigger picks the marker up on its next pass, so the worst case is ≤ 15 minutes
instead of "never".

#### Supported platforms — how the kick detaches

The kick must start the processor in a **new session**, or it is killed along with the
Claude Code session that spawned it. Backgrounding alone (`&`, `nohup`) does not do that:
it survives the hook *exiting* while leaving the process in the hook's own process group
and session. The hook therefore tries two launchers, in this order:

| Host | Tier used | Prerequisite |
|---|---|---|
| Linux / WSL2 | `setsid` | util-linux, present on every supported distro |
| macOS | `python3` | macOS does **not** ship `setsid`. `python3` comes with the Xcode Command Line Tools (`xcode-select --install`) |
| Neither available | *none* | The kick is **skipped and logged**; the 15-minute trigger is the only recovery |

Check a host with one line — it settles which tier that machine will use:

```bash
command -v setsid python3          # and/or: ~/.loom/venv/bin/loom doctor
```

`loom doctor` carries a row for this: `✓ SessionEnd kick session-detach launcher: …` when
one resolves, `⚠ no session-detach launcher on PATH …` when none does. It is a warning and
never a failure — a missing launcher costs *latency*, not correctness, because the periodic
pass still drains the queue.

What an operator sees when no launcher is present: `loom doctor` shows the `⚠` row, and
`~/.loom/log/hook.log` records `kick skipped (no session-detach launcher); the marker will
be processed by the periodic pass` for each closed session. Entries still land — up to 15
minutes late instead of within seconds.

**What hook.log can and cannot tell you.** When a launcher *is* found, hook.log records
`kick dispatched (launcher=…)`. It says *dispatched*, not *fired*, and the difference is
real: confirming the launcher reached the processor would mean waiting on it, which is the
one thing a SessionEnd hook must never do. So hook.log tells you which tier the hook handed
the work to; whether it then worked shows up in `~/.loom/log/processor.log`, or simply in
the queue draining.

**The one case all three signals miss — macOS without the Xcode Command Line Tools.** There,
`/usr/bin/python3` is a stub that satisfies `command -v` and then prompts to install the
tools instead of running. The launch is backgrounded with stdin at `/dev/null`, so it can
never block or prompt inside the session shutdown — but the kick does not happen, hook.log
still says `dispatched`, `loom doctor` still says the launcher resolved (it would have to
*run* the stub to learn otherwise, which is what triggers the prompt), and because the
prompt is a native dialog rather than a Python error, `processor.log` may stay empty too.
The queue draining only on the 15-minute pass is the symptom. `xcode-select --install`, or
any real python3 earlier on PATH, is the fix. This is the open risk in choosing `python3`
over `perl` for tier 2 — `/usr/bin/perl` is stock on macOS and needs no such provisioning
— and it is why you must do the check below on each Mac before you rely on the immediate
kick there.

> **Check the kick on a Mac.** Close a real Claude Code session inside a registered repo.
> `~/.loom/log/hook.log` must show `kick dispatched (launcher=python3)`, and
> `~/.loom/log/processor.log` must show the entry as `posted` before the next periodic pass.
> The automated test of the hook is `client/tests/integration/test_hook_install.py`; it does
> not prove the kick on your host.

**macOS: the cron trigger blocks until you grant cron access to `~/Documents`.** The
client is installed *editable* (`install.sh` step 2), so every unattended pass imports
`loom` from the checkout. When the checkout lives under `~/Documents` (or `~/Desktop`,
`~/Downloads`), macOS's privacy layer (TCC) stops the **cron-launched** pass on its first
file open and shows a "cron would like to access files in your Documents folder" dialog;
the process sleeps in that `open()` until the dialog is answered — a pass can sit for
minutes with no line in `processor.log`, while the SessionEnd kick (which inherits the
terminal's consent) captures normally. Click **Allow** once, or add
`/usr/sbin/cron` under *System Settings → Privacy & Security → Full Disk Access*; later
passes run unprompted. Until then the kick is the only path that captures on that Mac,
and each 15-minute pass adds one more sleeping process. `loom doctor` cannot see this
(it runs from the terminal, not from cron); the symptom is `sweep_last_run.json` never
advancing on the quarter hour.

**Updating an existing machine** (pull + re-copy + re-arm the trigger + doctor, in one go;
it keeps the venv and does not touch `settings.json` when the hook is already registered):

```bash
cd <repo> && bash client/install.sh --update         # lists the incoming commits, then asks
cd <repo> && bash client/install.sh --yes --update   # no prompt; exits with doctor's exit code
```

> **Trust assumption — `--update` runs code you have not read.** Whatever the pull brings
> down is executed by the SessionEnd hook and installed as a **persistent user timer**;
> `--ff-only` constrains the *shape* of the history (no rebase, no force-push landing
> silently), not its *contents*. A commit that rewrites `loom-process.service`'s `ExecStart`
> would be installed and enabled. This is acceptable only if you trust the remote, and
> everyone who can push to it, as much as the code you already run. That is why the interactive form prints the incoming
> commit range and asks before applying — **`--yes` skips that check**, so keep `--yes` for
> your own CI and prefer the plain form when updating from a remote you have not just
> reviewed. There is no signature verification.

**Consumption (reviewer):** `/loom <project>` from Claude Code, or
`~/.loom/venv/bin/loom log <project> --limit 30`.

### Upgrading an enrolled machine to the typed prompt (v2)

The prompt version is a configuration option: `summarizer.prompt_version` in
`~/.loom/config.json`. In `prompts/summarizer_v2.md` every
`## Decisions` bullet leads with one label from a closed vocabulary — `[decision]`,
`[method]`, `[task]`, `[fact]` — so a standing rule ("always run `make contract` after
CLI updates") stops being indistinguishable from a one-off choice. The **processor**
parses those labels (never the LLM) and records the aggregate as `item_types:` in the
entry's frontmatter and in the POST payload; a bullet that does not match the grammar
is captured as `[decision]` and counted, never dropped and never failed.

A fresh `loom init` writes `"prompt_version": "v2"` already. An **existing** machine
keeps whatever its `~/.loom/config.json` says (an old install can say `"v1"`), so the
upgrade is one key. A fresh `loom enroll` writes a later version: see v4 below.

```bash
bash client/install.sh --yes --update    # ships summarizer_v2.md next to v1 (v1 keeps working)

# then edit ~/.loom/config.json:  "summarizer": { ..., "prompt_version": "v2" }
# NOTE the umask: the temp file holds your bearer token and would otherwise be
# created world-readable (and survive a failed mv). Same rule as install.sh/loom init.
(umask 077; jq '.summarizer.prompt_version = "v2"' ~/.loom/config.json \
   > ~/.loom/config.json.new) && mv ~/.loom/config.json.new ~/.loom/config.json

~/.loom/venv/bin/loom doctor             # "summarizer prompt present (.../summarizer_v2.md)"
```

Notes:

- **Only `prompt_version` changes.** The prompt file is derived from it
  (`~/.loom/prompts/summarizer_<version>.md`), so there is no second key to keep in
  sync. The optional `prompt_path` key still overrides the derivation when it is set —
  if your config has one (test machines do), point it at the v2 file or delete it. A
  `prompt_version: "v2"` with a `prompt_path` still on v1 is the one combination that
  corrupts silently (v1 output parsed as v2, every item typed `[decision]`); `loom
  doctor` prints the resolved path, so compare the two before you walk away.
- **Typos resolve, they do not half-apply.** The version is normalized before anything
  uses it: `"V1"`/`"v1 "` are read as `v1`, and a value that is not a bare token at all
  falls back to the default. A *token-shaped but unknown* version (`"v9"`) is the one
  that bites — its prompt file does not exist, `loom doctor` says "summarizer prompt
  missing", and until it is fixed the processor keeps every marker queued (`loom status`
  shows the errors) rather than capturing with the wrong prompt.
- **Rolling back is the same edit** in reverse (`"v2"` → `"v1"`). Both prompts stay
  installed: `install.sh` adds v2, it never replaces v1.
- **No duplicates and no re-typing.** `prompt_version` is part of every entry's
  `content_hash`, so the same session summarized under v1 and later under v2 are two
  distinct entries rather than a dedupe collision. Entries already captured under v1
  are left exactly as they are — they carry no `item_types` and are never re-parsed.
- **What to check afterwards:** the next entry's frontmatter carries an `item_types:`
  line. Items that missed the grammar show up in `~/.loom/log/processor.log` as a
  single `label_fallback  count=<n>` line per CAPTURED entry — written next to the
  entry's `posted`/`duplicate`/`quarantined` line, so a server outage and its retries
  cannot inflate it (counts only; the log never records label or summary text). A
  rising count means the model is drifting off the grammar — most likely translating
  the labels in a non-English session — not that entries were lost: every fallback
  item was still captured, as `[decision]`.

### Moving an enrolled machine to summarizer v3 (D11)

`prompts/summarizer_v3.md` keeps v2's four labels and its `## Decisions` section, and
changes what an item is: only what still holds at the **end** of the session (a choice
reversed mid-session is one item whose rationale names the discarded option), no
per-item `Status:`, **all** pending work as `[task]` (the `## Open items` section is
gone; `## Open questions` holds only undecided questions), `[decision]` only for a real
choice between alternatives (otherwise `[fact]`), and headings always in literal English
whatever the session's language. `test/prompt_eval/` measures the behaviour of the prompts.

**Choose the version before you start to capture real sessions.** An entry is permanent (D7):
a session captured under v2 stays as v2 wrote it. The remedy is a new entry that supersedes it
(§6 → "Re-summarizing entries under a newer prompt").

- `loom init` and a config that omits the key resolve to v2 — that default is frozen.
- An **enrolled** machine keeps what its config says. Move it with the same one-key edit
  as the v2 upgrade above:

```bash
bash client/install.sh --yes --update    # ships summarizer_v3.md next to v1 and v2
(umask 077; jq '.summarizer.prompt_version = "v3"' ~/.loom/config.json \
   > ~/.loom/config.json.new) && mv ~/.loom/config.json.new ~/.loom/config.json
~/.loom/venv/bin/loom doctor             # "summarizer prompt present (.../summarizer_v3.md)"
```

The resulting key is `"summarizer": { ..., "prompt_version": "v3" }`. Rolling back is the
same edit with `"v2"`; entries already captured are never re-parsed, and the next entry's
frontmatter says `prompt: "v3"`.

### Moving an enrolled machine to summarizer v4 (D15)

`prompts/summarizer_v4.md` is v3 with the entry written **in English** whatever the
session's language — prose, rationale and evidence (a quote is translated and kept in
quotation marks; file names, commits, identifiers and code stay as written). Everything
else is v3's, byte for byte. `test/prompt_eval/` compares the two and fails any output that is
not English; `RESULTS.md` there has the recorded run. The results depend on the model and on
the CLI version, so run the evaluation again after you change one of them. v3 does not
guarantee the language of an entry, also for an English session.

- A **fresh** `loom enroll` writes `"prompt_version": "v4"`.
- An **enrolled** machine moves with the same one-key edit:

```bash
bash client/install.sh --yes --update    # ships summarizer_v4.md next to v1, v2 and v3
(umask 077; jq '.summarizer.prompt_version = "v4"' ~/.loom/config.json \
   > ~/.loom/config.json.new) && mv ~/.loom/config.json.new ~/.loom/config.json
~/.loom/venv/bin/loom doctor             # "summarizer prompt present (.../summarizer_v4.md)"
```

Entries captured under v3 keep their language (D7). To re-summarize a project's entries
under v4, rewind the pointers of their transcripts and supersede the old entries with
the new ones — see "Re-summarizing entries under a newer prompt" in §6.

---

## 6. Daily operation and validation

```bash
~/.loom/venv/bin/loom status        # pending markers, failed/, quarantine, errors, cache, version
~/.loom/venv/bin/loom doctor        # environment checklist (incl. trigger, sweep age, scanner)
```

Processing is unattended: the kick handles the normal case and the 15-min trigger (§2) the
rest, so running `loom process` by hand is only a debugging tool now (`--quiet` off gives
you the verbose pass). To force one pass immediately:
`systemctl --user start loom-process.service` on systemd hosts, or just
`~/.loom/venv/bin/loom process` anywhere.

- **Trigger health**: `loom doctor` reports whether the periodic trigger is installed
  (`loom-process.timer` enabled+active, or the `# loom-process` crontab tag) and how old the
  last orphan sweep is. A stale/absent sweep is a `⚠`, never a failure — the timer may not
  have fired yet, and after a WSL2 resume it is expected for one period (§2). A **missing**
  trigger is a `✗`: re-run `bash client/install.sh --yes` to reinstall it.
- **Scanner** (the first row): `✓ scanner engine gitleaks 8.30.1 (pin matched)` is the
  healthy state. A version other than the pin, or one it cannot parse, is a `⚠` — capture
  still runs. A `✗ scanner engine unusable … capture is PAUSED (D16)` means the next
  `loom process` will stop before touching any marker; see "Capture paused" below.
- **Trigger scanner parity**: a row of its own, because "the scanner is fine" and "the
  trigger is armed" can both be true while the *triggered* pass cannot find the scanner (§2
  "scanner parity", §7 finding 1). With gitleaks in `~/.loom/bin` it is a
  `✓` (the pass runs it by absolute path); with only a `PATH` gitleaks it compares what the
  installed trigger's environment can resolve with what your shell resolves, and a `⚠`
  means the unattended pass would find no gitleaks and pause capture — re-run
  `bash client/install.sh --yes`. It is never a `✗`: the kick from the SessionEnd hook runs
  with your session's environment and still captures.
- **Capture paused (D16)**: gitleaks is mandatory. When it is missing (no
  `~/.loom/bin/gitleaks` and none on `PATH`), when `gitleaks version` cannot run, or when
  `scanner.engine` is anything but `gitleaks` (`auto` is read as `gitleaks`; `regex` is no
  longer accepted), every `loom process` pass stops **before the first marker**: nothing is
  summarized or uploaded, every marker stays in `queue/` byte-identical and no attempt is
  counted, so nothing is lost and nothing is parked. The pass logs one `paused_no_scanner`
  line and exits 1 (the systemd unit shows as failed); `loom status` opens with
  `✗ CAPTURE PAUSED since <time>: <reason>`, and `loom doctor`'s scanner row is a `✗`.
  `loom push-quarantine` and `loom curate` refuse to run for the same reason. To recover:
  `bash client/install.sh --yes --update` (it downloads and verifies gitleaks 8.30.1 into
  `~/.loom/bin` and sets `scanner` in `config.json` to `gitleaks` / `8.30.1`), check
  `loom doctor`, then run `~/.loom/venv/bin/loom process` once — the queued markers are
  captured in that pass.
- **Redaction before the summarizer (D16, step 5b)**: the transcript extract is scanned
  (gitleaks ∪ the regex set) and every detected value is replaced by `[REDACTED:<kind>]`
  before the summarizer reads it; the run log records `redacted_before_summary` with the
  kinds and counts only. If the redacted text still trips the scanner, or the scan fails,
  the summarizer is not run: the marker is kept with a `pipeline_error` naming kinds and
  counts, retried, and parked in `failed/` after 3 attempts like any pipeline failure.
- **Unit integrity** (systemd hosts): compares the installed
  `~/.config/systemd/user/loom-process.{service,timer}` against the templates shipped in
  `client/timer/`, after resolving the substitutions install.sh makes (`ExecStart`,
  `Environment=LOOM_HOME=`, `Environment=PATH=`). Drift — a hand edit, a bad `--update`, a
  hostile pull that rewrote `ExecStart` — is a `⚠` naming the unit file; re-run
  `bash client/install.sh --yes` to restore it, or diff it yourself first if you did not
  expect it. On cron hosts the row simply reports there is nothing to compare. Like every
  other doctor row this is a **configuration** check (see the box below): it proves the files
  on disk match the checkout, not that what ran was what the files say.

> **`loom doctor` is a configuration check, not an attestation.** It resolves `crontab`,
> `systemctl` and (as a fallback to `~/.loom/bin`) `gitleaks` through `PATH`, by design, so
> anyone who can write to an early `PATH` entry — or to `~/.loom` — for your user can decide
> what it reports — a fake `gitleaks` that prints the
> pinned version and exits clean makes every scanner line green while nothing is scanned.
> A green doctor means "this machine looks configured the way we expect", and it must never
> be cited as evidence that secret scanning ran or that the trigger fired. For that, look at
> the actual artefacts: `journalctl --user -u loom-process`, `~/.loom/log/processor.log`,
> `~/.loom/sweep_last_run.json`, and the entries themselves.
- **Quarantine** (a secret detected in a summary): review the file in
  `~/.loom/quarantine/`, redact it and upload it with
  `~/.loom/venv/bin/loom push-quarantine <file>` (it rescans; rejects if still dirty).
- **Undelivered summaries** (`~/.loom/undelivered/`): the summary of a session whose upload
  has not been confirmed, one file per summary (directory `0700`, files `0600`). The next
  pass posts it instead of paying for a second model call. **The files hold session
  content**, like quarantine. There is nothing to do by hand: a file goes when its entry is
  delivered, quarantined or dropped, when its marker leaves `queue/`, and when its project
  is not enabled on this machine (opt-in mode) — `loom disable` deletes it at once, with the server down
  or capture paused too. In two rare cases it stays longer: if the repo's remote was renamed
  after the summary was stored, until a pass has the server or a fresh cached project list
  (less than `cache_ttl_s` old: one hour by default); if `loom disable` ended `all_registered` mode while a pass was running, until the next pass.
  Deleting one yourself is safe and costs one model call. In `~/.loom/log/processor.log`:

  | Line | Means | Action |
  |---|---|---|
  | `summary_replayed  no summarizer call` | a stored summary was used again; a later line of the same session says how its upload ended | none, unless it repeats on every pass: then read that later line (`kept_network_error`, `kept_auth_rejected`, `kept_registry_error`, `error  unexpected status …`) |
  | `summary_not_stored  <error>` | the file could not be written; the entry was posted anyway, and only a failed upload costs a second model call | `FileNotFoundError` is usually `loom disable`, run in any repo while the pass was writing the file: nothing to do. Any other error: check the free space and the permissions of `~/.loom/undelivered/` |
  | `undelivered_not_pruned  <error>` | a cleanup of the directory failed, so a file may have outlived its marker or its project; the next pass tries again | if it repeats, check the permissions of `~/.loom/`; deleting the files by hand is safe |

- **Stuck marker** (`failed/`, `adapter_error`, `registry_error`, `pipeline_error`): shows up in
  `loom status`. Diagnose in `~/.loom/log/processor.log` and `~/.loom/log/hook.log`.
  - `registry_error` / `kept_server_unreachable` are self-healing: they retry on the next
    pass and clear once the server or the registration is back.
  - `kept_summarizer_failed` is bounded — three attempts and the marker moves to `failed/`.
  - `kept_pipeline_error` means the processor hit a bug or environmental failure outside
    its named failure paths. It is bounded the same way: after three attempts the marker
    moves to `failed/`. Inspect the sanitized `pipeline_error` and nearby log lines, fix
    the underlying condition, then clear the park as described below.
  - **A torn transcript needs no operator action.** A session killed mid-write
    leaves its last JSONL line truncated — sometimes inside a multi-byte character. The
    delta reader (P2.F1) *classifies* such a line as torn instead of failing on it: an
    interior tear is skipped and counted (`torn_lines_skipped` in `processor.log`), and a
    **trailing** tear ends the delta before it, so the pointer parks below EOF and the
    held lines are reported (`held_lines_at_eof`) but not consumed. When the session is
    resumed and the half-written line is finished, the next pass captures it and the entry
    chains onto the previous one. Nothing is stranded, nothing is retried forever, and no
    human has to touch the file. (`client/tests/e2e/test_phase3_e2e.py` covers a mid-line and
    a mid-multi-byte tear.)
  - **Manual recovery is only for genuinely-corrupt transcripts — the schema-invalid
    case.** That is a line which parses as JSON *and* decodes as UTF-8 but is not a valid
    Claude Code message: a `user`/`assistant` line with no `uuid` or no `message`. It still
    raises `AdapterError`, and since P2.F2 that is bounded exactly like a summarizer
    failure — three attempts, then the marker is moved to `~/.loom/failed/` and the sweep
    stops re-enqueueing that session (so it costs no reads while it sits there). In
    `loom status` it appears under `Parked (failed/)` as `sess-xxx [adapter_error]`, and
    `~/.loom/log/processor.log` names the offending line number.
    **Resolution**: read that log line, then either repair the transcript (delete or fix the
    offending line — everything else is captured on the next pass) or accept the loss for
    that session. Either way you must **clear the park by deleting
    `~/.loom/failed/<session-id>.json`**: that tombstone is what keeps the sweep away from
    the session, so until it is gone even a repaired transcript is never picked up again.
    (If the marker is still pending rather than parked, the file to remove is
    `~/.loom/queue/<session_id>.json`.)
    Before assuming corruption, check *what* the recorded `adapter_error` says: a transient
    I/O error parks a session the same way a corrupt one does — see §7 checklist row 11.
- **Sessions that ran in an agent worktree never show up** (issue #4). Agent harnesses run
  each session in a git worktree they delete the moment the agent finishes — usually
  seconds after `SessionEnd`, always before the 15-minute pass. Project identity is
  resolved from the marker's `cwd`, so by then there is nothing to resolve.
  Since issue #4 the SessionEnd hook captures the remote **while the worktree still
  exists** and writes it into the marker as `cwd_remote_url`; the processor uses it only
  when the live `cwd` no longer answers. The authority rule is
  `contract/ATTRIBUTION.md` §2. These lines in `~/.loom/log/processor.log` tell you which
  path a session took:

  | Line | Means | Action |
  |---|---|---|
  | `attribution_from_marker <canonical>` | the worktree was gone and the captured remote was used — **this is the fix working** | none |
  | `attribution_superseded <canonical>` | the `cwd` still resolved and disagreed with the capture, so the **live** value won | none, unless the canonical named is not the project you expect — then the path was recycled for another repo (`ATTRIBUTION.md` §6 L-2) |
  | `dropped_no_remote  fallback not normalizable` | a capture was present but unusable | the marker is gone; the transcript is still on disk and the pointer never moved, so re-marking the session re-processes it |
  | `dropped_no_remote  no git remote origin` | no `cwd`, no capture — nothing to attribute to | see the two rows below |
  | `kept_pipeline_error  attempts=N ...` | the processor hit a bug or environmental failure while handling this marker | inspect the sanitized error and nearby lines; it retries up to three times, then follow the `failed/` recovery procedure above |

  **If you see `dropped_no_remote` on a worktree session that should have worked**, check
  `loom doctor` first: `install.sh` copies the hook into `~/.loom/hooks/`, so a machine
  that installed before this feature keeps running the old hook and loses every worktree
  session *silently*. The doctor row names it — re-run `install.sh` to update.

  **`sweep_unresolvable_cwd <session> <cwd>` in the log is the residual (L-1).** A session
  that died *without* `SessionEnd` — crash, `SIGKILL`, WSL shutdown — in a worktree that
  was then deleted has no marker and therefore no captured remote. The sweep cannot
  attribute it and withholds it on every pass. This line is the only signal; the transcript
  is intact under `~/.claude/projects/` and the pointer never moved, so the content is
  recoverable by hand if a session matters. The line repeats every pass by design — the
  verdict is recomputed with no tombstone precisely so that registering the project later
  can still recover ordinary orphans.

- **After updating Claude Code** (on any machine): `loom doctor` warns about the version
  change; run `make contract` before trusting that machine's captures. If it fails, fix
  `transcript_adapter`/flags, then update `contract/VERSION` and the fixtures.

### Usage metrics: `loom stats` and `loom feedback`

These commands report team totals, never a person:

```bash
~/.loom/venv/bin/loom stats --since 7d     # recalls by source, feedback by verdict, top items
~/.loom/venv/bin/loom feedback --item 17.2 --verdict useful --note "kept the flush from blocking writers"
```

The item id is the one `loom log` prints in front of each item (`<entry>.<n>`); entries
with no ids (pre-D13 captures) cannot receive feedback. The agent files feedback through
`/loom-feedback` at the end of a task, after the person confirms each verdict. The same
feedback twice is reported as `Already recorded` and stored once. The "most useful" list
counts PEOPLE per item, not rows: one person filing the same item twice counts once.

**What the read log records, and what it does not.** The server writes one `recall_events` row
for each answered logbook read that declares its reader: `skill` (the agent, through `/loom`)
or `cli` (a person at `loom log`). The scope of that log is narrow:

- **Not recorded:** pages of the web UI, the reads of `loom curate`, a client that does not
  declare a source, and a request that fails. If the write of a row fails, the server logs a
  warning and still answers the read. So a count is a lower limit of the use, not an audit trail.
- **Personal data:** a row has the user, the project, the source, the search words **in clear**,
  the number of results and the time. No API answer and no UI page shows the words or the person.
  Whoever can read the database, or a backup of it, can read them. The server's request log also
  has the words, because they are part of the address (`docs/USER-GUIDE.md` → "What a search
  sends").
- **Scope of the totals:** `loom stats` counts only the projects that the caller can read. With an
  access policy (D27), two people can get different totals.
- **Retention:** the server does not delete these rows. `LOOM_AUTH_EVENTS_RETENTION_DAYS` (§4)
  applies to `auth_events` only.

### Reading the logbook in a browser: `loom ui` (D14)

`loom ui` opens the web UI signed in; `loom ui <project>` lands on that project.
The link it prints works once, within two minutes; the browser session then lasts 7 days
and renews itself while it is used (`LOOM_UI_SESSION_TTL_S`), never past the machine's token.

- **Projects** — one row per project: entries, items current and replaced, open tasks,
  last capture, authors of the last 30 days, curation signals. The strip on top is the
  team's last 7 days, never per person.
- **A project** — `Current` (what stands today, by type; tick *Show replaced* to see what
  was reversed and by which item), `Timeline` (every entry with its served status) and
  `Curation` (items someone found stale or not applicable, with who said so, and the item
  link history).
- **An item** — its lineage, every link (revoked ones included), where it came from, and
  every feedback row with its author: the curation tab tells you whose agent consumed a
  stale item.
- **Usage** — the same totals as `loom stats`, over 7 days, 30 days or all time.
- **My machines** (D20) — one row per machine the person enrolled (enrolled, last renewed,
  expiry, state) with "Revoke" on each live one, and "Add a machine": a single-use setup
  code and its `/ui/join#code=…` link, shown once, for `loom enroll` on the new machine
  (10 minutes; §4 → "The issuer cascade").
- **Users** (admins only, D20) — invitations, roles, deactivation and any machine's
  revocation from the browser (§4 → "From the web").

**Sign out** (top right) ends that browser session only. The logbook itself cannot be
changed from the UI (no registration, feedback, links or curation); browsing it is not
counted as a recall.

### Curating (manual, one machine)

Curation links a newer decision to the older one it replaces or restates, so `loom log`
stops presenting the old one as current. It is **manual** (decision E7): no trigger, hook or
server job runs it. A model proposes the links and the command posts them **without asking you
to confirm each one**, so read the result after each pass.

Run it on **one machine only**, always the same one. The curation watermark lives in that
machine's `~/.loom/curation_state.json`, so a second machine would curate from zero again,
pay for the LLM calls a second time and could disagree. The lock is local to a machine too: it
does not stop a second one. Choose a cadence that fits the volume of entries; once a week is a
reasonable start:

```bash
~/.loom/venv/bin/loom curate example-project      # one batched LLM pass over the new entries
~/.loom/venv/bin/loom log example-project         # read the new "→ replaced by" notes
~/.loom/venv/bin/loom unlink 7 --reason "the gRPC switch only covered streaming"
```

`example-project`, `7` and the reason are examples: use your project, and the link id that
`loom log` or `loom curate` prints.

- An itemized entry (captured with a labelled prompt, `v2` or later, since D13) is judged **item by item**: a link
  hides ONE item (`17.2 → replaced by 21.1 on <date> (link 7)`), never its siblings.
  `loom curate` prints every item link it created with its id.
- A wrong link is taken back with `loom unlink <id> --reason "<one line>"`: the link stays
  on the server as history, with who revoked it and why, and it stops counting (the item
  is current again unless another link still replaces it — `loom log` shows which). No
  later `loom curate` posts it again: the watermark is past it, and a pass that was
  interrupted replays only the links it had not posted yet.
- An entry is only compared with entries of its own kind. Entries with no item ids
  (pre-D13 captures) are still linked to each other as whole entries (`superseded by
  #N`), and those links have no `unlink` (there is no `DELETE /api/links`). An itemized
  entry is never linked to one of them, in either direction: a whole-entry link would
  hide every item of an itemized entry, and an item cannot point at an entry.
- A pass that fails is counted (`loom status` shows `attempts=N`); after 3 the project is
  parked until `loom curate --reset`.
- **Limits of one pass.** It takes the 100 oldest entries above the watermark, and says how many
  remain: run it again until none do. With 500 or more entries above the watermark it can stop
  with `too_many_uncurated_entries`, because the listing cannot page below the newest 500. Then
  `loom curate --from <entry_id>` moves the watermark forward: that entry and the older ones are
  never judged as new ones.
- **What it can miss.** A new entry is compared only with the candidates that a word search
  finds. Two decisions about one subject with different words can stay unlinked, and both show
  as current.
- **Configuration options** (`curation` in `~/.loom/config.json`): `candidate_k` (default 8,
  candidates per new entry), `timeout_s` (default 900) and `digest_threshold` (default 15). When
  that many new current entries exist, the same command makes a second model call and stores a
  digest of the project as an entry.

### Re-summarizing entries under a newer prompt

Entries never change (D7). To have a project's entries under a newer prompt (v4 after
D15, say), summarize the same transcripts again and make each new entry **supersede**
its old one (D12): `loom log`, `/loom` and the UI then serve only the new ones, and the
old ones stay stored, reachable with `loom log --all`. It needs the transcripts, so it
runs on the machine that captured them.

1. Move the client to the new prompt first (§5) and check `loom doctor` names it. The
   new prompt version must be in `processor.LABELLED_PROMPT_VERSIONS`, or the new
   entries are posted untyped, which is permanent.
2. List the entries and their transcripts. The session id is the transcript's file
   name. Subagent transcripts live in `<session>/subagents/agent-*.jsonl` and are
   entries of their own.
3. **Holding the processor lock** (`~/.loom/lock`, `flock`; refuse if a pass holds
   it), back up `state.json`, delete the transcripts' keys from it, and queue one
   marker per transcript in `~/.loom/queue/<session_id>.json`:
   `{"session_id", "transcript_path", "cwd": <the repo>, "reason": "resummarize",
   "marked_at", "origin": "operator"}`. The capture cutoff (D9) still applies, so the
   new range is the old one, plus whatever an open session has appended since.
4. `~/.loom/venv/bin/loom process`. Expect one `posted` per marker. The new
   `prompt_version` changes `content_hash`, so nothing comes back as a duplicate.
5. For each pair, `POST /api/links {"from_entry": <new>, "to_entry": <old>, "kind":
   "supersedes", "rationale": "..."}` with the device token, then check that the old
   entries are served as `superseded`.

### What the periodic pass costs

Read this before you blame the timer for disk activity. A pass must know if a transcript has
grown, and the first answer is a full read that counts its lines. Later passes use the file's
`stat` instead. Files that are still live (mtime more recent than `sweep.settle_s`) and files
already queued are not read at all.

The cost of a pass depends on the number and size of the transcripts under
`sweep.transcripts_root`, on how many changed since the last pass, and on the cadence. It matters
most on a spinning disk, an encrypted volume, a network home directory or a metered cloud disk.
Measure it on your host with the counters below; do not use the figures of another machine.

**Configuration options:** `sweep.settle_s` in `~/.loom/config.json` (default 1800 s; a larger
value captures orphans later) and the cadence of the trigger itself
(`~/.config/systemd/user/loom-process.timer` or the cron line; install.sh writes its own value
again on the next run).

#### After the stat-skip (P2.F4)

Two records let the sweep skip the full read. Both hold only while the device, inode, mtime and
size of the file all match:

- **`state.json`**, for a transcript that was delivered: the `stat` of the read its pointer came
  from.
- **`~/.loom/coverage_cache.json`**, for any transcript that was read in full, delivered or not. It
  has no transcript content and no effect on delivery. If you delete it, the next passes read
  those files again, and nothing else changes.

So an unchanged transcript costs a `stat`, also when its project is not registered. Do not read
this as "the sweep no longer reads anything": a new or changed transcript is read in full, and a
read that fails is not recorded, so the next pass tries again.

**How to tell whether it works on a host.** Each pass writes one `sweep_pass` line in
`~/.loom/log/processor.log`, and the same counters in `~/.loom/sweep_last_run.json`:

| Counter | Means |
|---|---|
| `scanned` | transcripts this pass looked at |
| `enqueued` | sessions it queued; at most 10 per pass |
| `skipped` | the rest of `scanned`, for any reason |
| `stat_skips` | skipped by the `stat` in `state.json`, with no read |
| `cache_hits` | skipped by the coverage cache, with no read |
| `ineligible` | new content, but the project is not registered or not resolvable; it uses no queue slot |
| `not_scanned` | transcripts left for later passes, because this one reached its limit of 10 |

Only `stat_skips` and `cache_hits` establish that a transcript was skipped without
a read. An `ineligible` transcript may have been read again. If reads persist on a
settled tree, check whether file metadata stays stable across passes.

### Validating a build (phase 2)

Three steps, in this order, from `<repo>`. All of them run against temp homes/DBs/ports and
never touch the machine's own server, `~/.loom`, crontab or systemd. The gate of each phase is
named in `test/phase_gates/phase_N_e2e_config.json`; the block shows two of them.

```bash
# 1. Phase gate (the frozen end-to-end oracle; test/phase_gates/phase_N_e2e_config.json)
.venv/bin/python -m pytest test/waves/f/test_goal_e8_e2e.py -q     # phase-3 gate
.venv/bin/python -m pytest test/waves/c/test_goal_e4_e2e.py -q     # phase-2 gate

# 2. Full regression suite (unit + integration + the repo's own phase-2/phase-3 e2e)
.venv/bin/python -m pytest -q            # or: make test

# 3. Contract check against the installed Claude Code CLI
LOOM_SKIP_LIVE=1 .venv/bin/python contract/verify.py               # -> 0 failures
```

- The gate needs the **real `gitleaks`** (8.30.1, the pinned version) and
  `git`, `jq` and the `.venv`; without gitleaks the phase-2 e2e tests **skip** rather than
  fail, so read the skip count, not just the exit code. Since D16 the processor, doctor and
  redaction tests need it as well, and there its absence is a failure.
- The repo's own phase-2 e2e lives in `client/tests/e2e/test_phase2_e2e.py` and runs as part
  of step 2. It covers the same ground as the gate (swept-orphan capture across a server
  outage, planted-secret quarantine → `push-quarantine`, fresh install → green doctor) plus
  hook-vs-sweep entry equivalence, the entries' API shape, and no-duplication across repeated
  passes.
- `client/tests/e2e/test_phase3_e2e.py` is the phase-3 half, also part of step 2: a torn
  transcript (mid-line and mid-multi-byte) resumed and captured whole, an instrumented
  steady-state pass proving zero transcript reads, trigger-context scanner parity under a
  minimal PATH, and `--uninstall-trigger` leaving no crontab while a foreign entry survives
  byte-exact.
- **macOS:** the `regression_known_failures` of the phase-gate configs still allow one failure
  on darwin,
  `client/tests/integration/test_hook_install.py::test_hook_marks_transcript_and_kicks_processor`.
  That entry is from before the hook had its `python3` launcher (§5). The test now accepts that
  launcher, so on a Mac with a working `python3` investigate a failure instead of ignoring it.
  Anything else red is a real regression.
- **The automated tests deliberately shim `systemctl` and `crontab`**, so they prove the
  installer's *logic*, never that a host's scheduler accepted it. The live systemd branch
  (AC-2.2c) is verified by hand, once per install or update, with the block in **§2**
  ("Manual verification after installing/updating on a systemd host"). Do that before
  believing a build is deployed.

---

## 7. Pilot gate

Use this section to evaluate a trial of Loom with a team. The window, the thresholds and the
decision rule are **options**: agree on them before the trial starts, and keep the dated records
and the results in your private operations notes, not in this repository.

**Window:** starts when the team begins to capture real sessions. A review after 2–3 weeks is a
reasonable default.

Lightweight record-keeping: after **every** real review of the trial project, the reviewer
notes down (in a shared md or a team channel):

1. Did they consult `/loom` during the review?
2. Estimated minutes saved?
3. Any wrong, confabulated or noisy entry?
4. Was anything missing that the author's session did contain?

`loom stats` complements these records but does not replace them: it counts declared reads only
(§6 → "Usage metrics").

**Example decision rule at closing time:**

- **Continue** if ≥50 % of the reviews consulted the logbook, the perceived saving is net
  positive and there were **zero** trust incidents (a false entry taken as true).
- **Iterate the prompt** (not the infrastructure) if the problem is noise/vagueness.
- **Stop** if reviewers stop consulting it despite it being available.

### Gate-day checklist

Do these checks on each client host before you decide anything. Checks 1–7, 11 and 12 are the
machine's own evidence; 8–10 are the human signal the decision rule needs.

| # | Check | How | Pass looks like |
|---|---|---|---|
| 1 | Build is validated | §6 "Validating a build" — every step | gates and suite green, with the skips read and explained · contract 0 failures |
| 2 | Live trigger armed | systemd host: §2 manual verification block (AC-2.2c). Cron host: `crontab -l` and `loom doctor` | systemd: `enabled` · `active` · NEXT ≤ 15 min · a manual `start` exits 0. Cron: the `# loom-process` block is present |
| 3 | Environment healthy | `~/.loom/venv/bin/loom doctor` | exit 0; the trigger, sweep-age and scanner rows present, none a ✗ |
| 4 | Nothing stuck | `~/.loom/venv/bin/loom status` | `failed/` 0 · quarantine reviewed and empty · no marker older than a day, in particular no `[adapter_error]` (§6) |
| 5 | Capture is actually unattended | on the cron branch (§2): the `sweep_pass` timestamps in `~/.loom/log/processor.log`; on a timer host: `journalctl --user -u loom-process --since '-7 days'` | passes firing every 15 min; entries appearing without anyone running `loom process`. Two interleaved cadences mean two triggers are armed — see §2 |
| 6 | Orphan capture proven on real data | at least one entry whose session was killed / WSL-shut-down rather than closed cleanly | present; if there is none, the sweep is unproven on this host |
| 7 | Secret scanning proven on real data | `~/.loom/quarantine/` history, or the scanner row in `loom doctor` | either a real quarantine that was reviewed, or an explicit note that nothing triggered (do **not** read a green doctor as proof — §6) |
| 8 | Reviewer records collected | the shared md / channel notes, questions 1–4 above | one entry per real review of the trial project |
| 9 | Trust incidents | count of "a false entry taken as true" | **zero** — this one is a veto, not a percentage |
| 10 | Decision recorded | the decision rule above, written down with its evidence | continue / iterate the prompt / stop |
| 11 | Transient-I/O parking reviewed | after **several days** of real use: `ls ~/.loom/failed/` and read each parked marker's `adapter_error` | either empty, or every parked session has a *genuinely* corrupt transcript — **not** a transient I/O error (see below) |
| 12 | Trigger-context scanner parity | `loom doctor`'s trigger-parity row, then confirm it by hand: read the trigger's own environment (the `PATH=` line in `crontab -l` on a cron host, or `systemctl --user show -p Environment loom-process.service` on a timer host) and check that value resolves the scanner — `PATH=<that value> command -v gitleaks` | the row is `✓`, and the trigger's PATH resolves the **same gitleaks** (8.30.1, pin matched) that an interactive `command -v gitleaks` does. Since D16, with `~/.loom/bin/gitleaks` installed (the default) the row is `✓` by construction and the hand check is `~/.loom/bin/gitleaks version` → `8.30.1`. A `⚠`, or a `command -v` that finds nothing when there is no `~/.loom/bin/gitleaks`, means the unattended pass would pause capture |

Checks 1–4 and 12 are also the right thing to run after **any** `install.sh --update`,
independently of the gate. Check 11 is different: it needs days of elapsed use, so start early and
read it near the gate.

**Why check 12 exists.** A scheduler has its own minimal `PATH`. A gitleaks that your shell finds
can be invisible to the scheduled pass, and then an interactive `loom doctor` and that pass
answer about different environments (finding 1 below). install.sh carries a minimal `PATH` into the
trigger (a `PATH=` line in the crontab block, `Environment=PATH=` in the systemd unit; §2), and
since D16 it installs gitleaks in `~/.loom/bin`, which loom runs by absolute path. A pass with no
gitleaks pauses; it does not change to a weaker engine. `client/tests/e2e/test_phase3_e2e.py`
asserts this end to end, but a test can only prove the installer's logic, never that a machine's
scheduler kept the environment it was handed. Doctor's row is a configuration check (see the box
in §6): the hand check is what makes it evidence.

**Why check 11 exists.** Adapter-class failures are bounded — three attempts, then the session is
parked in `~/.loom/failed/` and skipped by the sweep until a human clears it. That bound treats
**`OSError` the same as a corrupt transcript**. Three transient errors on the same session
therefore park a healthy transcript: capture stops for that session, with a diagnostic that names
an I/O error (`transcript unreadable: … errno=N`) rather than corruption.

*How likely is that?* It depends on the file system, so check which one holds
`sweep.transcripts_root` (default `~/.claude/projects`, or the `projects` directory of
`claude_config_dir`). On a local disk, the WSL2 VM's own ext4 included, transient `EIO`/`ESTALE`
are unlikely. On a Windows drive under WSL2 (`/mnt/c/…`, 9p) or any network mount they are
realistic. A split by errno class is not implemented. If your parked sessions show transient I/O
errors, report it: that is the evidence such a change needs. To clear a false park, delete
`~/.loom/failed/<session-id>.json` — the next sweep re-enqueues the session.

### Deployment rehearsal findings

Rehearse the installation on each type of host you support, against its real scheduler: the tests
shim `systemctl` and `crontab`. Keep the dated records in your private operations notes. These are
the known behaviours to look for:

1. **Cron's minimal `PATH` can hide the scanner.** Under `PATH=/usr/bin:/bin` (cron's default) a
   Homebrew or per-user gitleaks is not found, while an interactive `loom doctor` reports
   `✓ gitleaks 8.30.1 (pin matched)`. The product handles it: see check 12 above. With
   `LOOM_SKIP_GITLEAKS=1` and gitleaks only on your `PATH`, do that check by hand.
2. **An installed-but-empty crontab.** `--uninstall-trigger` removes the crontab when loom's block
   was its only content (§8). A manual removal can leave an empty one; `crontab -r` removes it.
   Other entries, a `PATH=` line of your own included, must survive install and uninstall
   byte-exact: compare `crontab -l` before and after.
3. **Check the installer output on a re-run.** With `uv`, `install.sh --yes` reuses a
   working interpreter and reinstalls the package. Without `uv`, the fallback invokes
   `python3 -m venv` again. Use `install.sh --yes --update` for updates (§5).
4. **cron does not fire while a laptop sleeps.** No data is lost — the next pass after wake sweeps
   everything — but on such hosts "passes every 15 min" means *while awake*.
5. **`crontab(1)` writes on macOS can be intermittently very slow** (up to several minutes per
   invocation), and they can hang inside a sandbox. `install.sh` is correct but can look stuck at
   step 5 or during `--uninstall-trigger` — give it minutes before assuming failure.

**systemd hosts, WSL2 included: verify on the real host.** Before the gate, run
`install.sh --yes --update`, then the §2 manual verification block (AC-2.2c): timer
`enabled`/`active` on the real user manager, one full 15-min cycle observed via
`journalctl --user -u loom-process`, doctor green with the real `claude` summarizer. That run is
checklist item 2 above. No test, and no rehearsal on another platform, can substitute it.

---

## 8. Uninstalling

**Stopping one repository, not the client:** `loom disable` inside the repo (D9). From
then on this machine skips that project's sessions with `dropped_not_enabled`, and any
summary of it still waiting in `~/.loom/undelivered/` is deleted (§6 names two rare delays); nothing already uploaded
is touched (entries are append-only). `loom enable` captures again from then on.

Client: remove the periodic trigger **first**, while the checkout is still around — it
handles both branches (systemd units and/or the crontab block), backs the crontab up before
touching it, and shares the installer's filter so removal cannot drift from installation:

```bash
cd <repo> && bash client/install.sh --uninstall-trigger
crontab -l    # -> "no crontab for <user>" if loom's block was all there was
```

What it does with the crontab, in the three cases that actually occur:

| Crontab before | After `--uninstall-trigger` |
|---|---|
| only the loom block | the crontab is **removed** (`crontab -r`), not rewritten empty |
| loom block + your entries | rewritten with your entries **byte-exact**, in order; never removed |
| no crontab at all | clean no-op, exit 0 — nothing written, nothing backed up |

The first row is the point: installing the filtered (empty) content back would leave an
empty-but-registered crontab that `crontab -l` still reports and that some cron
implementations start mailing about (§7, finding 2).
A backup is taken **before** the removal too: `crontab -r` has no undo, so
`~/.loom/backup/crontab.<epoch>` is the only copy of what was there. Copy it out before
`rm -rf ~/.loom`.

Then follow `client/UNINSTALL.md` (restore `~/.claude/settings.json` from the
`settings.json.bak-<ts>` backup or delete just the loom entry with `jq`, then `rm -rf ~/.loom`
— note that this also deletes `~/.loom/backup/`, so copy out any crontab backup you still
want). By hand, if the checkout is already gone:

```bash
systemctl --user disable --now loom-process.timer
rm -f ~/.config/systemd/user/loom-process.{timer,service} && systemctl --user daemon-reload
# cron hosts (see the warning in §2 about the `grep -v -A1` idiom — it does nothing).
# The PATH pattern is anchored on OUR venv path on purpose: a bare `-e 'PATH='` would also
# delete an assignment of your own and change what every entry below it can run.
crontab -l > ~/crontab.bak && \
  grep -v -F -e '# loom-process' -e 'LOOM_HOME=' -e "PATH=$HOME/.loom/venv/bin" \
             -e '/venv/bin/loom process' ~/crontab.bak | crontab -
# If that leaves nothing but blank lines, remove the crontab instead of installing it empty:
crontab -r
```

Server:

```bash
systemctl --user disable --now loom-server
rm ~/.config/systemd/user/loom-server.service && systemctl --user daemon-reload
# same fix here: `grep -v -A1 'loom-server-backup'` re-adds what it removes (§2).
crontab -l > ~/crontab.bak && \
  grep -v -F -e '# loom-server-backup' -e 'server/backup.sh' ~/crontab.bak | crontab -
# The DB and the backups stay in ~/.loom-server/ (delete them by hand if appropriate).
```

---

## 9. TODO and known limits

**Behaviour of the unattended pass, and its limits** (procedures in §6):

- **Orphan sweep** (sessions not closed cleanly: crash/kill/WSL shutdown). It runs inside
  `loom process`, under the lock the processor already holds, and enqueues a synthetic marker
  (`origin: sweep`) for any settled transcript with unconsumed content. It adds at most 10
  markers per pass, so a large backlog drains over several passes, newest first.
- **Secret scanning.** gitleaks is mandatory and pinned (D16). `scanner.engine` accepts
  `gitleaks`, and `auto` as a legacy alias; `regex` is refused. Without gitleaks capture pauses,
  and the extract is redacted before the summarizer reads it. A scanner finds only what its rules
  know: do not treat a clean scan as proof that a text has no secret.
- **Torn transcripts.** An interior tear is skipped and counted. A trailing tear holds the pointer
  until the session resumes and finishes the line; if it never resumes, those last lines are not
  captured. Schema-invalid lines are bounded: three attempts, then `~/.loom/failed/` (§6, "Stuck
  marker").
- **Transient I/O errors** count as attempts, like a corrupt transcript (§7, check 11).
- **Sessions in a deleted worktree that ended without `SessionEnd`** cannot be attributed (§6,
  `sweep_unresolvable_cwd`).
- **Read cost of the steady-state sweep (post-fix, P2.F4 and the coverage cache).** On a settled
  tree where every transcript was already read, a pass opens **zero transcript files**: it answers
  from `stat`. The exceptions are new or changed transcripts, and reads that failed. A transcript
  of a project that is not registered is read once, not on each pass, and it uses no enqueue slot.
  §6 → "After the stat-skip" says how to check this on a host.

**Limits of curation and of the read log** are in §6: "Curating" and "Usage metrics".

**Not done:**

- **Web UI:** registration and merge of projects. The UI already has sign-in, browsing, the
  person's machines and, for admins, the users (§6, "Reading the logbook in a browser").
- **Path-based fallback** (`project_paths`) for repos with no git remote + merging paths into a
  logical project from the UI (today `loom register` without a remote exits with instructions and
  exit 1).
- **OKF export:** a `GET /api/projects/{id}/okf` endpoint that emits the project's bundle (entries
  are self-contained OKF concepts, D7/§5.1 of DESIGN.md) + Google's static HTML viewer as a
  read-only frontend with no backend. Our own UI covers what OKF does not: login, registration,
  merge, tokens.
- **Scheduled curation:** `loom curate` links decisions and builds the digest, but only when a
  person runs it (§6, "Curating").

**Exposure.** The server has no TLS of its own. Bind it to `127.0.0.1`, or put it behind a
topology that terminates TLS: Fly.io (§2), Docker Compose with Caddy or Kubernetes
(`docs/SERVER-GUIDE.md`).
