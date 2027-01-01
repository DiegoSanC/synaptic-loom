# Synaptic Loom — standing up a server

For whoever deploys a **new** instance. Operating a server that already runs is
`docs/RUNBOOK.md`; installing a client is `docs/USER-GUIDE.md`; local development quickstart
is `server/README.md`.

**Start with the database.** A new deployment uses PostgreSQL unless you choose SQLite, and
`docs/DATABASE.md` is the whole procedure for PostgreSQL. **Parts 1, 2 and 3 of this guide
deploy on SQLite**, each with its own backups.

Names, addresses and identifiers in this guide are placeholders or examples: `<your-app-name>`,
`loom.example.com`, `dev@example.com`, and the times and counts in sample output. Put your own
values in their place.

## Verification status

The repository's tests run part of this guide. You check the rest on your own server: the steps
print the output to expect, and the known surprises are written where they occur.

| Part | What a test runs | Goal wave |
|---|---|---|
| 1, Fly.io | The image, on a local Docker host, and the values in `fly.toml`. **No test creates a Fly resource.** | `m` |
| 2, Docker Compose + Caddy | The real `deploy/compose` files on a local Docker host, with Caddy's internal CA in place of the public one. | `r` |
| 2 §8, backups and restore | The same files, on one Docker host. | `s` |
| 3, Kubernetes | The real `deploy/kubernetes` files on a throwaway k3s cluster with its own ingress controller, network policies and local storage: one node, and a second one for the restores. | `u` |

To repeat a run from a clone, with Docker and the environment that `AGENTS.md` describes:

```bash
LOOM_GATE=1 .venv/bin/python -m pytest test/waves/r -q     # or m, s, u
```

With `LOOM_GATE=1` a missing tool is a failure, not a skip. What the tests do not cover, and how
to check it on your server, is listed at the end. Before you deploy a server that a team will
use, you can rehearse the whole part with a throwaway name and then tear it down.

---

## What you are building

| Topology | Database | Where |
|---|---|---|
| One host with Docker Compose, behind your TLS proxy | your PostgreSQL | `docs/DATABASE.md` §2 |
| Fly.io | SQLite on a volume | Part 1, below |
| One host with Docker Compose + Caddy | SQLite on a volume | Part 2 |
| Kubernetes | SQLite on a volume | Part 3 |

The three SQLite topologies are `DESIGN.md` §6.2's, D17's and D24's. Part 1:

One Fly app · one Machine · one volume · one region. SQLite on the volume, no ORM, no
second process. The single-Machine shape is not a simplification for the guide: a Fly
volume attaches to one Machine at a time, and `fly.toml`'s `[mounts]` block suppresses
Fly's default two-Machine redundancy for exactly that reason. `DESIGN.md §6.2` is the
normative contract.

## Before you start (Part 1)

| | |
|---|---|
| `flyctl` | `fly auth whoami` must print your email. |
| A Fly organization | This guide uses `personal`. All apps in one org share one bill. |
| `git` | You deploy from a clone. |
| `docker` | Only for the development section (Part 4), and only if you want it. |

No secrets are needed: `LOOM_DB` travels in `[env]` inside `fly.toml`, so there is no
secret-setting step in Parts 1 and 2 and you should be suspicious of any version that adds
one. To check it after the deploy, run `fly secrets list -a <your-app-name>`: expect no
secrets, unless you added a plugin that needs one. (PostgreSQL does have a secret, its URL:
`docs/DATABASE.md`.) Keep that `[env]` line: the image has no default database, and without it
the server refuses to start.

---

# Part 1 — Hosted on Fly.io

## 1. Clone, and work from the clone

```bash
git clone <repo-url> loom-deploy && cd loom-deploy
```

## 2. Change the app name BEFORE running any `fly` command

This is the single most dangerous moment in the whole procedure.

```toml
# fly.toml, near the top
app = "your-loom-app"
```

**Every `fly` command run from a repo root without `-a` targets whatever that line says.**
A forgotten flag on `fly deploy` deploys to that app; on `fly secrets set` it overwrites
its secrets. Edit the line first, so the default at the root is already yours:

```bash
# Set app = "<your-app-name>" in fly.toml with your editor.
grep -n '^app = ' fly.toml          # confirm before going further
```

Pass `-a <your-app-name>` on every command anyway. The two protections are cheap and
independent; rely on either alone and one slip reaches someone else's data.

> **Fly rejects some names.** A name that contains a word such as `verify` can be refused with
> `Name blocked by abuse filter. verify is a common phishing target`. If `fly apps create`
> fails with that message, pick another word.

Optionally also rename the volume in `[mounts]`. It is namespaced to the app, so it does
not have to change. A name of its own only makes the volumes of a rehearsal easy to tell apart.

## 3. Create the app

```bash
fly apps create <your-app-name> -o personal
fly apps list | grep <your-app-name>          # STATUS is `pending` — nothing deployed yet
```

## 4. Deploy

```bash
fly deploy --ha=false -a <your-app-name>
```

`--ha=false` is not optional. Without it Fly provisions a second Machine, which cannot
attach to the same volume. For the same reason the `bluegreen` deploy strategy is not
available to this app; use the default `rolling`, or `immediate`.

The deploy creates the volume declared in `[mounts]` (1 GB) and launches one Machine.
A volume created this way picks up `snapshot_retention = 14` from `fly.toml`. Check it: take
the id from `fly volumes list -a <your-app-name>`, and expect `fly volumes show <id>` to print
`Snapshot retention: 14` and `Scheduled snapshots: true`. The setting applies **only** to
volumes `fly deploy` creates; one made by hand or by `fly machine clone` needs
`fly volumes update <id> --snapshot-retention 14`.

## 5. Allocate IP addresses — the step the deploy does not do for you

**Read this even if the deploy said it succeeded.**

`fly deploy` can exit `0`, create the Machine and the volume, print
`Visit your newly deployed app at https://<app>.fly.dev/` — and leave the app with **no IP
addresses at all, unreachable**. Look for this in its output, and run `fly ips list` below
even if you do not see it:

```
Failed to provision IP addresses. Use `fly ips` commands to remediate it.
ERROR: error allocating ipv6 after detecting first deploy and presence of services:
       failed to add ip to app: org_slug is only supported with private_v6 type
```

Check the address list first.

```bash
fly ips list -a <your-app-name>
```

Run only the allocation command for each missing address, then check again.

```bash
fly ips allocate-v4 --shared -a <your-app-name>     # shared v4 is free; a dedicated one bills
fly ips allocate-v6 -a <your-app-name>
fly ips list -a <your-app-name>                     # expect one v6 and one v4 row
```

`--shared` matters for the bill. A shared IPv4 routes by SNI and costs nothing; a dedicated
IPv4 is a monthly line item you did not ask for.

## 6. Prove it is reachable — and do not trust the first failure

```bash
curl -sS https://<your-app-name>.fly.dev/api/health
# -> {"status":"ok","version":"0.1.0"}
```

If that fails, **the deployment is probably fine and DNS is not ready yet**. A new name can
take several minutes to appear, and the failure can be actively misleading: some resolvers
append a search domain and get a wildcard answer such as `127.0.0.1` for
`<app>.fly.dev.<search-domain>`, a name that does not exist. The symptom is then
`Couldn't connect to server`, which reads like a dead app rather than an absent DNS record.
`dig +short <your-app-name>.fly.dev` shows what the name itself resolves to: no output means
that the record is not there yet.

Separate the two questions before concluding anything:

```bash
# Is the SERVER alive? Ask it by IP, letting SNI route the shared v4:
curl -sS --resolve <your-app-name>.fly.dev:443:<your-shared-v4> \
     https://<your-app-name>.fly.dev/api/health

# Is the MACHINE running?
fly status -a <your-app-name>          # STATE should be `started`
```

If the `--resolve` form returns the health JSON while the plain hostname still fails, the server
is fine and only DNS is missing: wait a few minutes and try the hostname again. If both fail,
read `fly logs -a <your-app-name>` and check the addresses of §5.

## 7. Create the first user and the first enrolment code

This is the point where the deployment becomes usable.

`server/admin.py` must run **inside the Machine**, against the volume. Running it locally
against a copy creates a second, divergent set of `token_hash` values with nothing to
surface the divergence.

```bash
fly machine start <machine-id> -a <your-app-name>   # only if stopped; ssh will NOT wake it
fly ssh console -a <your-app-name> -u app -C "python -m server.admin listusers"
# -> (no users)

fly ssh console -a <your-app-name> -u app \
    -C "python -m server.admin invite --email dev@example.com --name dev"
```

`-u app` matters: `fly ssh console` is root by default, and a root-created WAL sidecar in
`/data` is a file the server process then cannot write.

`invite` prints a single-use **enrolment code**, valid 24 h by default (`--ttl 30m|24h|3d`).
The code is the only thing that travels; send it over the team's channel. The engineer
redeems it with `loom enroll` and **their** machine mints its own 90-day device token,
which never leaves that machine and renews itself.

When the server knows its public URL, `invite` also prints an **invitation link** as its
last line, `https://<your-app-name>.fly.dev/ui/join#code=…`. Send the link rather than the
bare code: it carries the server's address as well, it opens a static page with the
install steps, and the engineer pastes the whole link into `loom enroll`. The code rides
in the link's fragment, which a browser never sends to the server. The URL comes from
`LOOM_PUBLIC_URL`; on Fly it defaults to `https://$FLY_APP_NAME.fly.dev`, so set it (in
`fly.toml [env]`) only if the server is reached under another name. `invite --public-url
https://…` overrides both for one invitation. With no URL known, `invite` prints the code
alone and says on stderr how to set one. **No test covers this on Fly** (listed at the end):
whether `FLY_APP_NAME` reaches a command run through `fly ssh console -C`; if the link line
is missing, the stderr hint says so, and `--public-url` is the answer.

Every user starts as a `member`. Once your own machine has enrolled (§8), make yourself
the first **admin** (D20):

```bash
fly ssh console -a <your-app-name> -u app -C "python -m server.admin promote --email dev@example.com"
# -> User dev@example.com promoted to admin.
```

From then on `demote` and `deactivate` refuse the last active admin (`last_admin`, exit
1): promote a successor first. `listusers` shows each user's role; the rest of user
administration is in `docs/RUNBOOK.md` §4. As an admin you can also invite, deactivate and change
roles from the browser: `loom ui` → *Users*. Every write in the browser (these, *My
machines*, Sign out) needs the public URL above and must come from its origin; with none,
startup logs a `public_url_unset` WARNING. That setting, `LOOM_SETUP_CODE_TTL_S` and
`LOOM_AUTH_EVENTS_RETENTION_DAYS` are in `docs/RUNBOOK.md` §4 → "Settings for the web's
writes".

`adduser` also exists and prints a permanent token. It is the break-glass path only — see
`server/README.md`.

## 8. Prove the round trip

Do this from a scratch `LOOM_HOME` so you do not repoint your real client at the new
server:

```bash
export LOOM_HOME=/tmp/loom-check && mkdir -p "$LOOM_HOME"
~/.loom/venv/bin/loom enroll --server-url=https://<your-app-name>.fly.dev \
                             --device-name=deploy-check
# paste the code at the hidden prompt
# -> Server reachable ✓ / Enrolled ✓ / Config written to $LOOM_HOME/config.json (600)

mkdir -p /tmp/loom-check-repo && cd /tmp/loom-check-repo && git init -q
git remote add origin git@github.com:example/check.git
~/.loom/venv/bin/loom register
# -> Registered ✓  github.com/example/check (id 1)

~/.loom/venv/bin/loom log        # reads it back through the client
```

These commands prove enrolment, registration and an authenticated read; a new project has no
entries yet. The round trip is complete when a first entry is stored (`POST /api/entries`
answers `201` with the entry's `id` and, since D22, `"extract_stored"`) and `loom log` reads it
back with its "UNVERIFIED DATA" framing line intact.

When you are done, `rm -rf "$LOOM_HOME"` and unset it. Your real client lives in `~/.loom`
and this exercise must never touch it.

## 9. What it costs, plainly

All apps in one organization share one bill. A deployment is one 1 GB volume plus a
`shared-cpu-1x`/256 MB Machine that stops when idle (`auto_stop_machines = "stop"`,
`min_machines_running = 0`).

**A volume bills continuously even while the Machine is stopped.** Stopping the Machine
does not stop the volume. If you create an instance to try something, destroying the app
is not enough on its own — check the volume is gone too (§10).

Nothing in this configuration sets a **spend cap or a billing alert**. Do not expect Fly to stop
you or to warn you: read the organization's bill in the Fly dashboard after the first full
billing cycle and then every month, and compare it with your own budget. `docs/RUNBOOK.md` §2
has the cost audit.

## 10. Tearing down an instance you no longer want

```bash
fly apps destroy <your-app-name> --yes
fly apps list    | grep <your-app-name>    # expect no row
fly volumes list -a <your-app-name>        # expect the app not to exist
```

Verify both. The app disappearing is not proof the volume did.

## 11. Day two

**What the server keeps (D22).** Each entry arrives with the redacted conversation it was
summarized from, and the server keeps it next to the entry, compressed and never searched.
This is on for every project by default; turn it off per project with the `extracts`
admin command, run inside the Machine like the others (§7) — `docs/RUNBOOK.md` →
"Deploying stored extracts (D22)" has the exact lines. `docs/USER-GUIDE.md` → "What
actually leaves your machine" has the details.

Everything after "it is running and people can enrol" is `docs/RUNBOOK.md`: deploys and
what to watch afterwards, backups and the restore drill (§3a), rollback (§3), adding and
removing machines (§4), curation (§6). Read §0 first and use the Fly column
for your hosted server. If the server stops at start with
`this database requires the access policy …`, that is §2 → "A database that requires an
access policy (D27)".

---

# Part 2 — One host with Docker Compose + Caddy

For a team that runs its own Linux host (a VPS) instead of Fly. Supported and tested
(`DESIGN.md` D17): goal wave `r` brings up exactly the files below with
`docker compose up --build` and drives them from client containers; goal wave `s` does the
same for the backups and the restore (D18, §8).

```
internet ──80/443──▶ caddy ──backend (internal network)──▶ loom:8080 ──▶ volume /data
                                          backup (no network) ──reads /data──▶ volume /backups
another machine ──SSH, pulls──▶ the backups (§8)
```

Caddy is the **only** published service. It terminates TLS for your domain with automatic
HTTPS and forwards to the server, which has no host port and sits on a network with no
route to the outside — so the server is reachable through Caddy alone. Same single-process
shape as on Fly: one Uvicorn worker, SQLite on one volume.

## 1. Before you start

| | |
|---|---|
| A Linux host | Public IPv4, inbound **80 and 443** open — Caddy needs both to obtain and renew the certificate. IPv4 only: see §2. |
| Docker Engine 25+ with the Compose v2 plugin | `docker compose version`. The server's healthcheck uses `start_interval`, which older engines ignore. The database volume's name is built from `COMPOSE_PROJECT_NAME`, which Compose must set for interpolation (verified with Compose v5.5.1); a Compose that does not stops with an error naming it rather than start on an empty volume. |
| A DNS name | `loom.example.com` in this guide. |
| `git` | You deploy from a clone. |
| The subnet `10.217.17.0/24` free on the host | It is the server's private network (see §6). If it collides, change the subnet, its `ip_range`, Caddy's `ipv4_address` and `FORWARDED_ALLOW_IPS` together in `deploy/compose/docker-compose.yml`. |

## 2. Point the DNS name at the host

Create an `A` record for `loom.example.com` pointing at the host's public IPv4 address, and
check it resolves **before** the first start:

```bash
dig +short loom.example.com      # -> the host's public address
dig +short AAAA loom.example.com # -> nothing
```

**Do not publish an `AAAA` record.** The Compose networks are IPv4-only, so an IPv6
connection to a published port is relayed by Docker's userland proxy, and Caddy sees the
network's gateway instead of the client: every IPv6 client would share one rate-limit
bucket and one audit address. Supporting IPv6 means enabling it on the `edge` network,
which this topology does not do and wave `r` does not test.

Caddy retries a failed issuance, but the public CA rate-limits failures; starting before
DNS is right only buys a wait.

## 3. Clone and configure

```bash
git clone <repo-url> loom && cd loom/deploy/compose
cp .env.example .env
$EDITOR .env                     # LOOM_DOMAIN=loom.example.com -> your name
```

`LOOM_DOMAIN` is the only setting. `.env` is gitignored; without it, `docker compose`
refuses to start and names the missing variable.

## 4. Start it

```bash
docker compose up -d --build --wait
docker compose ps                # loom (healthy), backup and caddy, nothing else
curl -sS https://loom.example.com/api/health
# -> {"status":"ok","version":"0.1.0"}
```

`--wait` returns once the server's own healthcheck passes; Caddy starts after it. The
first certificate is usually issued within seconds — `docker compose logs caddy` shows the
ACME exchange if the `curl` fails with a TLS error.

## 5. Create the first user and the first enrolment code

Exactly Part 1 §7, with `docker compose exec` in place of `fly ssh console`, from
`deploy/compose/`:

```bash
docker compose exec -u app loom python -m server.admin listusers
# -> (no users)
docker compose exec -u app loom python -m server.admin invite --email dev@example.com --name dev
```

`-u app` for the same reason as on Fly: `exec` is root by default, and a root-created WAL
sidecar in `/data` is a file the server process then cannot write. Then prove the round
trip as in Part 1 §8, with `--server-url=https://loom.example.com`.

`docker-compose.yml` sets `LOOM_PUBLIC_URL=https://${LOOM_DOMAIN}` for the server, so
`invite` ends with the invitation link, `https://loom.example.com/ui/join#code=…` (Part 1
§7); `LOOM_DOMAIN` stays the only setting you write.

## 6. Check that the server sees each client's own address

The client address keys the failed-authentication limit (10 per minute), the health limit
and the security-audit line (`DESIGN.md §6.2`). Getting it wrong either puts every client
in one bucket — one caller's typos lock everybody out — or lets a client name its own
address. Check it once after the first start:

```bash
docker compose logs loom | grep client_ip_source
# -> ... client_ip_source mode=peer        (and no WARNING line next to it)
```

Then, **from another machine** (not the host itself), send one disposable bad token with a
forged header, and read the audit line:

```bash
curl -sS -o /dev/null -w '%{http_code}\n' -H 'Authorization: Bearer not-a-real-token' \
     -H 'X-Forwarded-For: 192.0.2.1' https://loom.example.com/api/projects
# -> 401
docker compose logs loom | grep 'outcome=invalid_token' | tail -1
# -> ... client_ip=<the address that machine connects from>
```

| `client_ip=` shows | Means |
|---|---|
| the other machine's address | Correct. |
| `10.217.17.2` | The server does not trust Caddy: `FORWARDED_ALLOW_IPS` is not Caddy's address. Every client shares one bucket. |
| `192.0.2.1` | Both layers believe the client's own header: `trusted_proxies` in the Caddyfile covers the client, **and** `FORWARDED_ALLOW_IPS` is wider than Caddy's address (e.g. `*`). Fix before going further. |
| a Docker gateway address (`172.x.x.1`) | The request reached Caddy through Docker's userland proxy: a test from the host itself, or over IPv6 (see §2). Retry from another machine, over IPv4. |

How it works, so the table above can be reasoned about rather than memorised:

- The server runs with `LOOM_CLIENT_IP_SOURCE=peer`: the client address is the TCP peer
  as uvicorn leaves it. uvicorn **0.52.4** (pinned in `uv.lock`) has proxy-header
  handling **on by default** and the Dockerfile `CMD` does not change it
  (no `--proxy-headers`/`--forwarded-allow-ips` flags); it reads `FORWARDED_ALLOW_IPS`
  from the environment (default `127.0.0.1,::1`) and rewrites the peer from
  `X-Forwarded-For` **only** when the connection comes from an address in that list.
  The Compose file sets it to Caddy's fixed address, `10.217.17.2`, and nothing else.
- Caddy (2.11.7, pinned by digest) has no `trusted_proxies` configured, so it treats
  every client as untrusted: it **replaces** whatever `X-Forwarded-For` the client sent
  with the address the connection came from. Other headers pass through untouched —
  `Fly-Client-IP` included, which is why `fly-client-ip` is the wrong mode here (the
  server warns at startup if it is set without `FLY_APP_NAME`). Wave `r` asserts the
  consequence of both behaviours — a client-sent `X-Forwarded-For` or `Fly-Client-IP`
  neither resets a failure window nor reaches the audit line — and, separately, that a peer
  on the server's network which is not Caddy cannot name its own address with
  `X-Forwarded-For`.

> ### Never set `FORWARDED_ALLOW_IPS=*`
>
> It makes uvicorn believe `X-Forwarded-For` from **any** peer. Anyone who can reach the
> server without going through Caddy — another container on the network, a port someone
> later publishes for debugging — can then name any address they like: a fresh rate-limit
> bucket per request, and whatever they want written into the audit log. Name Caddy's
> address, and only Caddy's.

Another proxy in front of Caddy (a CDN, a load balancer) changes the picture: the TCP peer
Caddy sees is then that proxy. `LOOM_CLIENT_IP_SOURCE=header:<name>` reads one
single-valued header such a proxy sets (`header:cf-connecting-ip`), and is only sound if
the origin accepts connections from that proxy alone. This guide does not cover it, and
wave `r` does not test it.

## 7. Day two

```bash
git pull && docker compose up -d --build --wait     # deploy a new version
docker compose stop                                 # drains up to 25 s; SIGKILL at 30 s
docker compose down                                 # removes containers, KEEPS the volumes
```

The database is the named volume `loom_loom_data` (project `loom`, volume `loom_data`; after
a restore, the volume `LOOM_DATA_VOLUME` names in `.env`, §8b), and the backups are
`loom_loom_backups`. `docker compose down -v` **deletes both**, together with Caddy's
certificates — never run it on a server whose logbook you want.

Take a backup before deploying a new version: the server migrates its schema when it
starts, and a rollback needs a copy from just before that.

```bash
docker compose exec backup /app/server/backup.sh   # -> backup.sh: wrote /backups/loom-….db (…)
```

## 8. Backups and restore (`DESIGN.md` D8, D18)

The `backup` service copies the database into a volume of its own, and **another machine
pulls those copies off the host**. Nothing on the server holds a credential for anywhere
else.

| | |
|---|---|
| What runs | The `backup` service: the server's image, user `app`, no network, no port. It runs `server/backup.sh` once when it starts and then every `LOOM_BACKUP_INTERVAL`. |
| A backup | SQLite's online backup API (consistent while the server writes), renamed into place only when `PRAGMA integrity_check` is `ok` and the tables `users`, `projects` and `entries` are there: `loom-<UTC time>.db`, mode 0600, in the volume `loom_loom_backups`. A database file that is intact but has no Loom tables is a failed backup (`has no table …`). |
| Interval | `LOOM_BACKUP_INTERVAL` in `.env`, default `6h`. |
| Kept on the host | `LOOM_BACKUP_KEEP`, default 56: 14 days at 6 h (D8). Longer history is the off-host copy's. A backup made with `backup.sh --hold` stays besides those until you delete its `.hold` file. |
| RPO | Database volume lost or damaged: **≤ the interval** (6 h). Whole host lost: **≤ the interval + the pull schedule** (≤ 12 h with the 6-hourly pull below). D8 asks for ≤ 24 h. |
| A failed backup | The copy is deleted, no older backup is purged, and the service exits non-zero: Docker restarts it, which retries the backup, and `docker compose ps` shows `backup` restarting. Nothing alerts you — the check below is the only oracle. |

**Check it**, from `deploy/compose/`, weekly and after every deploy:

```bash
docker compose ps backup             # running — "Restarting" means backups are failing
docker compose logs --tail 4 backup
# -> backup.sh: wrote /backups/loom-20261017T120000.123456Z.db (… bytes, integrity_check ok)
```

### 8a. The off-host copy

Run this **on another machine** — one that shares neither the server's disk nor its
provider account — with SSH access to the server as a user allowed to run `docker`. Save
it as `~/bin/loom-pull`:

```bash
#!/usr/bin/env bash
# Copy the server's new backups into ~/loom-offsite. A file already here is never replaced.
set -euo pipefail
dest=~/loom-offsite
mkdir -p "$dest" && chmod 700 "$dest"
# Next to the copies: from another file system `mv` would copy, and a full disk would cut it.
staging="$(mktemp -d "$dest/.pull.XXXXXX")"; trap 'rm -rf "$staging"' EXIT
ssh loom-host 'cd ~/loom/deploy/compose && docker compose exec -T backup /app/server/backup.sh --export' \
  | tar -C "$staging" -xmf -
for f in "$staging"/loom-*.db; do
  [ -e "$f" ] || continue
  [ -e "$dest/${f##*/}" ] || mv "$f" "$dest/"
done
find "$dest" -name 'loom-*.db' -mtime +30 -delete    # the puller's own retention: 30 days
```

and schedule it every 6 h, away from the backup's own moment: `15 */6 * * * $HOME/bin/loom-pull`.

`--export` writes the server's current backups to stdout as one tar stream. It opens them
under the lock every backup takes, so a pull never catches a half-written file or one that
retention is deleting, and it lets go before streaming, so a slow or stalled pull never
holds up a backup. The script is written so that **the server cannot damage what the
puller already has**: an interrupted pull moves nothing (`pipefail` stops the script before
the loop), a name already present is never overwritten, and `-m` stamps each file with its
arrival time, so the 30-day pruning cannot be steered by a file time the server sends. It
uses `exec`, not `run`: a one-off container's output is also written to its Docker log on
the server's disk, every byte of the logbook included. `exec` needs the `backup` service
running; when it is not (§8's check), the pull fails too, which cron reports.

- **Restrict the key.** Being allowed to run `docker` is being root on that host. Give the
  puller a key of its own and pin it to this one command in the server's
  `~/.ssh/authorized_keys`: `command="cd ~/loom/deploy/compose && docker compose exec -T
  backup /app/server/backup.sh --export",restrict ssh-ed25519 AAAA… loom-pull`.
- **The copies are the whole logbook.** Keep the puller's directory as you keep the server:
  encrypted disk, mode 700, nobody else's account.
- **Provider disk snapshots** of the server are a good complement (they also cover the
  host's configuration), not a substitute: they are crash-consistent images nobody
  integrity-checks, kept in the same provider account as the server.

### 8b. Restore — always into a new volume

```bash
cd ~/loom/deploy/compose
# 1. Pick a backup. From the host's backups volume:
docker compose exec -T backup /app/server/backup.sh --export | tar -tvf -
mkdir -p ~/restore && chmod 700 ~/restore
docker compose exec -T backup /app/server/backup.sh --export \
  | tar -C ~/restore -xf - loom-20261017T120000.123456Z.db
#    …or copy one back from the off-host machine when the host's volume is gone.

# 2. Restore it.
./restore.sh ~/restore/loom-20261017T120000.123456Z.db
# -> restore.sh: restored 3 users, 2 projects, 41 entries
# -> restore.sh: the server runs on loom_loom_data_restored_20261017T130000Z, recorded as LOOM_DATA_VOLUME in .env; health ok
# -> restore.sh: loom_loom_data is untouched; remove it with `docker volume rm loom_loom_data` once the drill passes
```

`restore.sh` streams the file into a **new** volume through a one-off container and checks
it there with `PRAGMA integrity_check`: a bad file is refused while the server keeps
running, and the half-made volume is removed. Only then does it record the new volume as
`LOOM_DATA_VOLUME` in `.env` — so every later `docker compose` command uses it — recreate
`loom` and `backup` on it, and check that the running server's `/data` is that volume. The
volume the server ran on before is never mounted, written or deleted. Entries written after
the backup was taken are not in the restore; they are still on the old volume, which is one
reason it stays until you remove it.

**To go back**, pause writes and account for any changes made since the restore.
Check the latest `# restore.sh` comment in `.env` for “the volume before was” and
verify the previous volume still exists. If it is unknown, stop. Set
`LOOM_DATA_VOLUME` to that exact name, then run
`docker compose up -d --wait --force-recreate loom backup` and verify the mount.

**On a new host**, when the old one is gone: §3 (clone, `.env`), `docker compose build`,
`./restore.sh` with the newest off-host copy, then `docker compose up -d --wait` for Caddy.

### 8c. The drill

A backup that was never restored is a hope. Right after the restore, and once a month,
prove the restored server answers **with the data**, from a client machine:

```bash
curl -sS https://loom.example.com/api/health          # {"status":"ok",…}
~/.loom/venv/bin/loom log <project>                   # an authenticated read
~/.loom/venv/bin/loom log <project> --grep "<a word you know is in an entry>"   # ?q= search
```

The monthly drill is a restore of the newest **off-host** copy on a second Docker machine,
following "on a new host" above, so the copy that survives a lost host is the one proven.
Without DNS there, make the same three checks from inside the server container:

```bash
# TOKEN: a device token, e.g. `token` in a client's ~/.loom/config.json.
TOKEN='<device token>' docker compose exec -T -u app -e TOKEN loom python -c '
import json, os, urllib.request
def get(path):
    request = urllib.request.Request("http://127.0.0.1:8080" + path,
                                     headers={"Authorization": "Bearer " + os.environ["TOKEN"]})
    return json.load(urllib.request.urlopen(request, timeout=10))
print(get("/api/health"))
projects = get("/api/projects")["projects"]
print([p["name"] for p in projects])
print(len(get("/api/projects/%d/entries?q=WORD" % projects[0]["id"])["entries"]))'
```

You judge the result: the last line is the number of entries found and must not be `0`. These
checks do not tell the restored data from the data of the server you left. `restore.sh` has
already done that part: it checks that `/data` of the running server is the new volume.

## 9. Tearing it down

```bash
docker compose down -v --rmi local     # containers, images, AND every volume: data and backups gone
```

A volume a restore replaced (§8b) is no longer part of the stack, so `down -v` leaves it:
`docker volume ls` and `docker volume rm` it by name.

---

# Part 3 — Kubernetes

For a team that already runs a Kubernetes cluster. Supported and tested (`DESIGN.md` D24):
goal wave `u` applies exactly the files below to a real cluster in containers, drives the
server through a real ingress controller, and restores with a second node present. If you have
no cluster, do not make one for this: Part 1 and Part 2 are less work.

```
internet ──443──▶ your ingress controller ──▶ Service loom ──▶ pod loom-0
                                                 ├─ loom    ──▶ claim loom-data    (/data)
                                                 └─ backup  ──▶ claim loom-backups (/backups)
another machine ── kubectl exec, pulls ──▶ the backups (§8)
```

It is the same shape as on Fly: one Uvicorn worker, SQLite on one volume. One pod is the
limit, not a starting point. SQLite has one writer and the rate limits live in the process,
so never raise `replicas`. A StatefulSet creates `loom-0` again only after the old `loom-0`
is gone, also when its node is drained or the pod is deleted. **Never delete the pod with
`--force`**: that does not wait for the old process, and two servers can then write to one
database. `docs/RUNBOOK.md` §3c says what to do when a node is lost.

**These files run the server on SQLite only.** `LOOM_DB` in the ConfigMap `loom-config` selects
it. Do not add `LOOM_DATABASE_URL` to the ConfigMap or to `loom-secrets`: with both set, the
server exits 78 and the pod does not become ready. There is no Kubernetes example for
PostgreSQL: the backups and the restore of this part are for the SQLite file.
`docs/DATABASE.md` has the settings and the PostgreSQL deployment.

On macOS, or with zsh anywhere, run `setopt interactivecomments` once in the terminal before
you paste a block of this guide that has `#` comments.

## 1. Before you start

| | |
|---|---|
| A cluster, and `kubectl` with rights on one namespace | Kubernetes 1.31 or later, for the `kubectl wait` commands below. |
| A storage class backed by a block or a local disk | **Never a network file system** (NFS, SMB and the like). SQLite's WAL mode needs shared memory and file locks that those do not provide, and the database can be corrupted. With more than one node or zone, its `volumeBindingMode` must be `WaitForFirstConsumer`: the server needs two volumes in one place, and only that mode makes a volume where the pod can run. |
| An ingress controller, and a DNS name | `loom.example.com` in this guide. The controller must see each client's own address (§6). |
| A network plugin that enforces `NetworkPolicy` | The server trusts the client address that the pods of a range report. The policy lets only the controller's pods connect (§6). |
| A registry the cluster can pull from, and `docker` | No image is published: you build yours. |

## 2. Build and push the image

```bash
git clone <repo-url> loom && cd loom
docker build --platform linux/amd64 -t registry.example.com/loom-server:0.1.0 .
docker push registry.example.com/loom-server:0.1.0
```

`--platform` is the architecture of your nodes. Give every build a tag of its own: a node
that already has a tag does not pull it again.

**An image with server plugins** (`DESIGN.md` D21) is an image derived from that one. The
manifests do not change; you name your image in §3.

```dockerfile
FROM registry.example.com/loom-server:0.1.0
COPY *.whl /tmp/
RUN /usr/local/bin/python -m pip --python /app/.venv/bin/python install --no-cache-dir /tmp/*.whl \
 && rm /tmp/*.whl
```

The virtual environment has no `pip` of its own, so the image's Python installs into it. Do
not change the user, the entrypoint or the command. The startup line `server_plugins names=…`
says what was loaded.

## 3. Configure, in a directory of your own

The files in `deploy/kubernetes/` stay as they are. Your settings live next to the clone:

```bash
cd ..                                       # the directory that holds loom/
mkdir loom-site && cd loom-site
k=../loom/deploy/kubernetes
cp $k/overlay.example.yaml       kustomization.yaml
cp $k/ingress.example.yaml       ingress.yaml
cp $k/networkpolicy.example.yaml networkpolicy.yaml
cp $k/backup-puller.example.yaml backup-puller.yaml
```

| File | Edit |
|---|---|
| `kustomization.yaml` | `newName` and `newTag`: your image. `LOOM_PUBLIC_URL`: your URL. `FORWARDED_ALLOW_IPS`: the addresses your ingress controller connects from (below). `resources`: the path of the clone, if it is not `../loom`. |
| `ingress.yaml` | `ingressClassName`, and the host name (twice). |
| `networkpolicy.yaml` | The namespace your ingress controller runs in, and a label that only its pods carry there: `kubectl -n <ingress-namespace> get pods --show-labels`. Keep both selectors in the same `from` item. |
| `backup-puller.yaml` | Nothing. It is the account of §8a. |

Keep `loom-site/` under version control: it is the whole configuration of your server.

**`FORWARDED_ALLOW_IPS`** is usually the pod range of the cluster, because a controller's pod
gets a new address each time it starts. To find it:

```bash
kubectl -n <ingress-namespace> get pods -o wide                   # the controller's address…
kubectl get nodes -o jsonpath='{.items[*].spec.podCIDR}{"\n"}'    # …and the ranges it comes from
```

Not every network plugin fills in the second one; your cluster's own configuration has it
too. If the controller runs on the host network or outside the cluster, name the addresses it
connects from, and use the same ones in an `ipBlock` in `networkpolicy.yaml`: a pod
selector does not match them.

The other settings are in `deploy/kubernetes/configmap.yaml`, each with its default. To
change one, add its line to the ConfigMap patch in your `kustomization.yaml`. On SQLite the server
reads no secret. If a plugin needs a credential, `secret.example.yaml` shows the Secret
(`loom-secrets`) whose keys the server's container gets as environment variables. For another
storage class or size, add a patch for the claim **before** the first start.

## 4. Start it

```bash
kubectl create namespace loom
kubectl label namespace loom pod-security.kubernetes.io/enforce=restricted   # optional; it fits
kubectl -n loom create secret tls loom-tls --cert=<fullchain.pem> --key=<key.pem>
kubectl apply -k .
kubectl -n loom wait --for=create pod/loom-0 --timeout=60s
kubectl -n loom wait --for=condition=Ready pod/loom-0 --timeout=300s
curl -sS https://loom.example.com/api/health
# -> {"status":"ok","version":"0.1.0"}
```

Skip the third line if something in your cluster issues certificates for an Ingress. On the
first start the `backup` container can log a `BACKUP FAILED`: it looked for the database before
the server had created it. It tries again after 60 s.

If the pod does not start, `kubectl -n loom describe pod loom-0` says why: a claim that stays
`Pending` has no usable storage class, and `ImagePullBackOff` is a wrong image name or a
registry that needs credentials (`imagePullSecrets`, a patch for the StatefulSet).

## 5. Create the first user and the first enrolment code

Exactly Part 1 §7, with `kubectl exec` in place of `fly ssh console`:

```bash
kubectl -n loom exec loom-0 -c loom -- python -m server.admin listusers
# -> (no users)
kubectl -n loom exec loom-0 -c loom -- python -m server.admin invite --email dev@example.com --name dev
```

The container runs as `app` and `exec` does too, so there is no `-u app` here. Then prove the
round trip as in Part 1 §8, with `--server-url=https://loom.example.com`.

## 6. Check that the server sees each client's own address

Why it matters is in Part 2 §6. Check it once after the first start:

```bash
kubectl -n loom logs loom-0 -c loom | grep client_ip_source
# -> ... client_ip_source mode=peer        (and no WARNING line next to it)
```

Then, **from a machine outside the cluster**, send one disposable bad token with a forged
header, and read the audit line:

```bash
curl -sS -o /dev/null -w '%{http_code}\n' -H 'Authorization: Bearer not-a-real-token' \
     -H 'X-Forwarded-For: 192.0.2.1' https://loom.example.com/api/projects
# -> 401
kubectl -n loom logs loom-0 -c loom | grep 'outcome=invalid_token' | tail -1
# -> ... client_ip=<the address that machine connects from>
```

| `client_ip=` shows | Means |
|---|---|
| the other machine's address | Correct. |
| the ingress controller's address | The server does not trust the controller: `FORWARDED_ALLOW_IPS` does not contain it. Every client shares one bucket. |
| a node's address, or another address of the cluster | The controller itself does not see the client: the load balancer in front of it replaces the address. Clients share a bucket, and one of them can use it up for the others. Set `externalTrafficPolicy: Local` on the controller's Service, or use the PROXY protocol. |
| `192.0.2.1` | The client named its own address. The controller passes the client's header on, and `FORWARDED_ALLOW_IPS` covers what the controller added. Fix it before you go further. |

How it works: the server runs with `LOOM_CLIENT_IP_SOURCE=peer`, and uvicorn replaces the TCP
peer with an address from `X-Forwarded-For` only when the peer is in `FORWARDED_ALLOW_IPS`. It
reads that header from the right and takes the first address that is **not** in the list. So
it is correct with a controller that replaces the header. With one that appends to it, it is
correct only for clients whose own address is outside the list: for a client inside it (a pod,
or a machine whose network overlaps the range) uvicorn skips the true address and takes the
one before it, which the client wrote. Make such a controller replace the header.
`header:<name>` would be correct only for a controller that always overwrites that header.

The health probes run inside the server's container, over loopback. So they do not share their
allowance on `/api/health` with a client whose address the server sees as it is, nor with one
that arrives with a node's address. Two ways to share it remain. `kubectl port-forward` reaches
the server from `127.0.0.1`. And with a controller that appends to the header, a client inside
the trusted range can write `127.0.0.1` there. Either one can take the server out of service
while it sends more than about 100 health requests a minute.

> ### Never set `FORWARDED_ALLOW_IPS=*`
>
> It makes uvicorn believe the header from any peer (Part 2 §6). A pod range is wider than one
> address too: every pod in it is believed. `networkpolicy.yaml` leaves only the controller's
> pods able to connect, so do not leave it out. A pod that someone gives the controller's label
> in the controller's namespace passes too: whoever can create pods there is trusted. Check
> that your cluster enforces it, once from `default` and once from the controller's namespace:
>
> ```bash
> kubectl -n default run loom-probe --rm -i --restart=Never --image=busybox:1.37 -- sh -c '
>   out=$(wget -T 5 -qO- http://loom.loom.svc.cluster.local/api/health 2>&1) && echo "OPEN: $out" && exit
>   case "$out" in *"timed out"*|*refused*) echo "BLOCKED: $out" ;; *) echo "NO RESULT: $out" ;; esac'
> ```
>
> `BLOCKED` is right, whether the plugin drops the connection (`timed out`) or rejects it
> (`refused`). `OPEN` means that the policy is not enforced, or that its label also matches
> other pods. `NO RESULT` (a DNS error, for example) says nothing about the policy. It counts
> only while `curl` from outside (§4) answers: a server that is down refuses everybody.

## 7. Day two

**Upgrade.** The server migrates its schema when it starts, and a rollback needs a copy from
before that. So the backup comes first, before the cluster knows the new version. `--hold`
keeps that copy out of the rotation, whatever `LOOM_BACKUP_KEEP` is. After the
`apply`, anything that replaces the pod starts the new version: your delete, but also a node
drain or an eviction. Build and push a new tag (§2), put it in `newTag`, then run this as one
command. It stops at the first step that fails:

```bash
kubectl -n loom exec loom-0 -c backup -- /app/server/backup.sh --hold &&
kubectl apply -k . &&
kubectl -n loom delete pod loom-0 &&
kubectl -n loom wait --for=create pod/loom-0 --timeout=60s &&
kubectl -n loom wait --for=condition=Ready pod/loom-0 --timeout=300s
```

The first line of the output names the copy: `backup.sh: wrote /backups/loom/loom-….db`. Write
that name down: a rollback needs it. If you see `backup.sh:` with an error instead, nothing was
applied and the old version still runs: repair the backups first (`docs/RUNBOOK.md` §3c). An
entry stored between the backup and the delete is not in that copy.

The held copy stays in the cluster until you release it. When you are sure that you will not go
back, delete its marker, and the rotation treats it like the others again:

```bash
kubectl -n loom exec loom-0 -c backup -- rm /backups/loom/loom-<UTC time>.db.hold
```

`kubectl apply` alone does not restart the server (`updateStrategy: OnDelete`), so an `apply`
for something else does not upgrade it at a moment you did not choose. The server is down from
the delete until the new pod is ready, usually a few seconds. `kubectl rollout status` does
not work with `OnDelete`; use the `wait` above.

**Change a setting.** Edit `kustomization.yaml`, `kubectl apply -k .`, delete the pod
(`kubectl -n loom delete pod loom-0`).

**Stop it.** `kubectl -n loom scale statefulset/loom --replicas=0`. It drains up to 25 s, and
is killed at 30 s. The volumes stay. The next `kubectl apply -k .` starts it again.

**Roll back.** `docs/RUNBOOK.md` §3c.

## 8. Backups and restore (`DESIGN.md` D8, D24)

The `backup` container copies the database into a volume of its own, and **another machine
pulls those copies out of the cluster**. Nothing in the cluster holds a credential for
anywhere else.

| | |
|---|---|
| What runs | The `backup` container of `loom-0`: the server's image, running `server/backup.sh` (D18) once when it starts and then every `LOOM_BACKUP_INTERVAL`. It is in the server's pod because a `ReadWriteOnce` volume can only be mounted on one node. |
| A backup | The one of Part 2 §8: consistent, kept only when `PRAGMA integrity_check` is `ok` and the Loom tables are there, `loom-<UTC time>.db`, mode 0600, in `/backups/loom` on the claim `loom-backups`. |
| Interval | `LOOM_BACKUP_INTERVAL`, default `6h`, counted from the end of one backup to the start of the next. |
| Kept in the cluster | The newest `LOOM_BACKUP_KEEP` copies, default 56. That is 14 days (D8) of scheduled backups at 6 h; each restart of the pod and each backup by hand adds a copy and so shortens it. Held copies (§7) stay besides those. The claim must hold that many copies, plus one, plus the held ones: 10 Gi is enough while the database is smaller than about 180 MB. |
| RPO, while backups and pulls succeed | Database volume lost or damaged: the interval plus the time one backup takes (**about 6 h**). Whole cluster lost: that plus the time between two pulls (**about 12 h** with the 6-hourly pull below). D8 asks for ≤ 24 h. While they fail, the loss grows until someone acts on the alert of §8a. |
| A failed backup | The copy is deleted, no older backup is purged, and the container logs `BACKUP FAILED` and tries again after 60 s. **The pod stays `2/2 Running`**: a container that stopped would take the server out of its Service. The check below and the pull (§8a) are what tells you. |

**Check it**, weekly and after every upgrade:

```bash
kubectl -n loom logs loom-0 -c backup --tail=4
# -> backup.sh: wrote /backups/loom/loom-20261222T120000.123456Z.db (… bytes, integrity_check ok)
```

The time in the last `wrote` line is the backup's, in UTC. It must be less than one interval old.

### 8a. The off-cluster copy

Run this **on another machine** — one that shares neither the cluster's storage nor its
provider account. It uses the account of `backup-puller.yaml`, which can run commands in
`loom-0` and nothing else in the cluster. Make its kubeconfig once, from your own, in bash or
zsh:

```bash
umask 077
server=$(kubectl config view --minify --raw --flatten -o jsonpath='{.clusters[0].cluster.server}')
kubectl config view --minify --raw --flatten \
  -o jsonpath='{.clusters[0].cluster.certificate-authority-data}' | base64 -d > ca.pem
token=$(kubectl -n loom create token loom-pull --duration=2160h)
pull_config() { kubectl config --kubeconfig=loom-pull.kubeconfig "$@"; }
pull_config set-cluster loom --server="$server" --certificate-authority=ca.pem --embed-certs
pull_config set-credentials loom-pull --token="$token"
pull_config set-context loom --cluster=loom --user=loom-pull --namespace=loom
pull_config use-context loom
```

An empty `ca.pem` means that your own kubeconfig names no CA, because the cluster's
certificate is a publicly trusted one: leave the two certificate options out then. The token
lasts 90 days, or less if the cluster limits it. Make a new one before it expires, or the pull
starts to fail.

The script is a file of the clone, `deploy/kubernetes/pull.sh`. The other machine needs that
file, the kubeconfig, `kubectl` and `bash`. Copy the two files there, and copy the script again
when you update the clone:

```bash
scp loom-pull.kubeconfig ../loom/deploy/kubernetes/pull.sh <the other machine>:
```

On that machine, put them in place and run the pull once by hand:

```bash
mkdir -p ~/.kube ~/bin && mv loom-pull.kubeconfig ~/.kube/ && mv pull.sh ~/bin/loom-pull &&
chmod +x ~/bin/loom-pull && ~/bin/loom-pull
```

Then schedule it every 6 h, away from the backup's own moment:

```cron
15 */6 * * * $HOME/bin/loom-pull
```

The copies go into `~/loom-offsite`, or into the directory you name as its argument. The script
fetches only the backups that are not there yet, so the first run takes the longest. A copy gets
its name only when its size and checksum are the server's and it is a whole SQLite file. **The
server cannot damage what is already here**: a good copy is never replaced. A damaged one is.

**The alert.** The script fails, with a line that cron can mail, in each of these cases:

- `NO NEW BACKUP`: the newest backup *on the server* is older than 13 h. It reads the age in the
  backup's name, which is the server's UTC time. So nothing that happens on this machine silences
  it. A name more than one hour in the future does not count.
- The server does not answer, or one run waits for it longer than an hour (`LOOM_PULL_TIMEOUT_S`).
  What arrived stays, and the next run continues.
- A copy is damaged.
- The directory cannot be made or used.
- Something else is where a backup must go: a directory, a link, or a file that appeared while the
  backup arrived. On a disk that ignores the case (macOS), a copy renamed to `loom-…t…z.db` also
  has the name of the backup `loom-…T…Z.db`. The script leaves it as it is, and deletes no old
  copy until you give it another name.

It deletes copies older than 30 days (`LOOM_PULL_KEEP_DAYS`), only when a recent one is here,
and never the newest. To keep a copy for longer, rename it, for example to
`loom-before-upgrade.db`: the script does not delete or check a file whose name is not exactly
one that `backup.sh` gives. Do that while no pull runs: the script looks at a name just before
it stores a backup there, but not in the same instant. One other form of name is reserved for
the script's own unfinished copies: `.loom-pull.` with exactly six letters or digits after it.
It deletes such a file after a day, in the directory itself and not below it.

The alert proves that a recent backup arrived whole. That it can be restored is what the drill
proves (§8c).

cron sends what a job prints by mail. Check once that this mail reaches you: run the line with
`LOOM_PULL_MAX_AGE_H=0` in front of the command. If you change `LOOM_BACKUP_INTERVAL` or the
schedule, set `LOOM_PULL_MAX_AGE_H` there to the sum of the two and 1: with one backup a day and
this schedule it is 24 + 6 + 1 = 31.

- **The puller's token is as sensitive as the database.** Kubernetes can limit an account to
  one pod, but not to one command or one container. Whoever has the token can read and change
  the logbook, delete the backups that are in the cluster, and read the environment of the
  server's container, with every credential of `loom-secrets`. They cannot reach the copies on
  this machine. To revoke it, delete the ServiceAccount `loom-pull`; `kubectl apply -k .`
  makes a new one. If you have a `loom-secrets`, change its credentials too.
- **The copies are the whole logbook.** Keep that directory as you keep the server: encrypted
  disk, mode 700, nobody else's account.
- **Volume snapshots** of your storage provider are a good complement, not a substitute: they
  are crash-consistent images nobody integrity-checks, in the same account as the cluster.

### 8b. Restore — always into a new volume

```bash
# 1. Pick a backup. From the cluster:
kubectl -n loom exec loom-0 -c backup -- /app/server/backup.sh --export | tar -tvf -
mkdir -p ~/restore && chmod 700 ~/restore
kubectl -n loom exec loom-0 -c backup -- /app/server/backup.sh --export \
  | tar -C ~/restore -xf - loom-20261222T120000.123456Z.db
#    …or copy one back from the off-cluster machine.

# 2. Restore it into a new claim. The server keeps running.
../loom/deploy/kubernetes/restore.sh loom ~/restore/loom-20261222T120000.123456Z.db
# -> restore.sh: restored 3 users, 2 projects, 41 entries
# -> restore.sh: loom-data-restored-20261222t130000z-4f1c09ab7e is ready. …
```

```bash
# 3. Put the server on it: in kustomization.yaml, the name it printed as `claimName`. Then:
kubectl apply -k . &&
kubectl -n loom delete pod loom-0 --ignore-not-found &&
kubectl -n loom wait --for=create pod/loom-0 --timeout=60s &&
kubectl -n loom wait --for=condition=Ready pod/loom-0 --timeout=300s
```

`restore.sh` needs `kubectl` alone. It makes a **new** claim with the size and storage class of
the current one, sends the file to a one-off pod that mounts it, and checks it there with
`PRAGMA integrity_check`. That pod also mounts `loom-backups`, read-only, and runs on the
server's node while there is one: the server needs both volumes at once, so the new one must be
made where the backups are. If the file is bad, or anything else fails, the script removes the
pod and the claim. It says what it could not remove, and also when the claim's volume still
exists: a storage class with `reclaimPolicy: Retain` keeps the disk, with the logbook on it. After
a change of the scheduling rules, replace the pod before you restore: the script follows the node
that the running pod is on, and not the rules you applied since. It does not switch the
server: your `kustomization.yaml` names the volume, and a switch made anywhere else would be
undone, without a word, by your next `kubectl apply -k .`.

The volume the server ran on before is never mounted by the restore, written or deleted.
Entries written after the backup was taken are not in the restore; they are still on the old
volume. **To go back**, put the old claim name in `claimName` and repeat step 3. Delete the old
claim only when the drill has passed: with most storage classes that deletes the disk too.

**In a new cluster**, when the old one is gone, and for the monthly drill:

1. Follow §2 to §4 with your saved `loom-site/`, up to `kubectl apply -k .`. If its
   `claimName` is still `loom-data`, the server starts on an empty database. If it names a claim
   of an earlier restore (`loom-data-restored-…`), that claim does not exist here: `loom-0`
   stays `Pending`, so do not wait for it. Both are fine.
2. Run steps 2 and 3 above with the newest off-cluster copy. `restore.sh` takes the size and
   storage class from the claim `loom-data`, which the `apply` always makes.

If the old server ran on a claim larger than the `loom-data` of your files, first put that
size in your patch for `loom-data`.

### 8c. The drill

Right after the restore, and once a month, prove that the restored server answers **with the
restored data**. The data of the server you left looks the same, so health, a read and a
search are not enough: the drill also checks which claim the pod mounts, and that an entry
written after the backup is **not** there. The commands are in `docs/RUNBOOK.md` §3c, "Restore,
and the drill". They ask the pod itself, so they need no DNS name and work in any cluster.

Then check the way in, from a client machine:

```bash
curl -sS https://loom.example.com/api/health          # {"status":"ok",…}
~/.loom/venv/bin/loom log <project> --grep "<a word you know is in an entry>"
```

`loom` always asks the server that this machine is enrolled in. So it proves nothing about a
drill in another cluster: use the runbook's commands alone there.

The monthly drill restores the newest **off-cluster** copy in another cluster, or in a
throwaway one, so that the copy that survives a lost cluster is the one proven.

## 9. Tearing it down

```bash
kubectl delete -k .                    # the server AND both volumes: data and backups gone
kubectl -n loom get pvc                # a claim a restore made is not in the files: delete it by name
kubectl delete namespace loom
```

---

# Part 4 — Running it locally

> ### Development and testing only
>
> **Do not point a working client at a local server.** **Two live servers on two independent
> SQLite files split the logbook silently.** Entries go to whichever server the client's
> `config.json` names, with no error and no warning, and the team simply stops seeing each
> other's work.
>
> A machine running a local server must not also run a client pointed at the hosted one.
> If you need both, use a separate `LOOM_HOME` as in Part 1 §8 and never edit `~/.loom/config.json`.

Two ways.

**The real image** — what Fly actually runs, so it catches image-level breakage:

```bash
docker build -t loom-local .
mkdir -p ./loom-data
docker run -d --name loom-local -p 8099:8080 \
       -e LOOM_DB=/data/loom.db -v "$PWD/loom-data:/data" loom-local
curl -sS http://127.0.0.1:8099/api/health
# -> {"status":"ok","version":"0.1.0"}

docker exec -u app loom-local python -m server.admin listusers
```

Expect `loom.db` in `./loom-data` on the host, and `(no users)` from the admin CLI. `LOOM_DB` is
required here: with no database setting the container exits 78 (`docs/DATABASE.md` §1).

**Or straight from the source tree**, when you are changing server code:

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[server,dev]"
export LOOM_DB=./loom.db
.venv/bin/python -m uvicorn server.app:app --port 8765      # or `make serve`
```

`server/README.md` covers this path, the admin CLI and the smoke curls. Neither run sets
`LOOM_PUBLIC_URL`, so startup logs a `public_url_unset` WARNING and the web UI's writes
answer `403 public_url_unset` (`docs/RUNBOOK.md` §4 → "Settings for the web's writes").

---

## What the tests do not cover

Stated so nobody mistakes the rest for equally solid. Where a check is given, run it on your own
server.

- **PostgreSQL.** This guide covers SQLite; `docs/DATABASE.md` §6 lists what was run on
  PostgreSQL and what was not.

**Part 1, on Fly.io.** No test creates a Fly resource, so every Fly step rests on the check
printed next to it. These have none there:

- **Restoring from a snapshot.** `fly volumes show` proves that snapshots are scheduled, not that
  one can be restored. Do the restore drill of `docs/RUNBOOK.md` §3a once, and again after a
  change to the Machine, the volume or the image's storage layout.
- **Whether the Machine actually stops when idle.** Send no requests for some minutes, then run
  `fly status -a <your-app-name>`: STATE should be `stopped`. If you add health checks, repeat it:
  the comments in `fly.toml` say why they could keep the Machine awake.
- **Custom domains and certificates.** Everything here uses the `*.fly.dev` hostname and
  Fly's platform TLS.
- **The region you choose.** No test covers `primary_region`. A second Machine is out of scope by
  design.
- **The invitation link on Fly (§7, D19).** The test suite exercises `invite`'s link line and
  `/ui/join` against a local server, not on a Fly Machine. The default public URL relies on
  `FLY_APP_NAME` being set inside `fly ssh console -C`. To check it:
  `fly ssh console -a <your-app-name> -u app -C "printenv FLY_APP_NAME"` must print the app's name.

**Part 2, on a real host.**

- **A public DNS name and a public CA.** Wave `r` runs the real Compose files with
  `LOOM_DOMAIN=loom.localhost`, which Caddy serves from its internal CA. On your host, **from
  another machine**, check that:
  - `curl -sS https://loom.example.com/api/health` answers with no certificate error;
  - `curl -sSI http://loom.example.com/api/health` answers with a redirect to `https://`;
  - `curl -sS -m 5 http://loom.example.com:8080/api/health` fails: port 8080 is not published;
  - the audit line shows that machine's own address, with a forged `X-Forwarded-For` too (§6).
- **A reboot of the host.** Reboot it once before the team depends on it. Then
  `docker compose ps` must show the same three services, and `loom log <project>` the same entries.
- **Certificate renewal over time.** Read the expiry date now, and again when a quarter of the
  certificate's life is left. The date must have moved:
  `openssl s_client -connect loom.example.com:443 -servername loom.example.com </dev/null | openssl x509 -noout -enddate`.
- **IPv6**, out of scope by design (§2).
- **The off-host pull over SSH from a real second machine (§8a).** Wave `s` runs the
  `--export` stream the pull carries (through `exec`, as there) and unpacks it, on one Docker
  host. It does not run the SSH hop, the restricted key, the `loom-pull` script or its cron line.
  Run the script once by hand, then check that cron's next run adds a file to `~/loom-offsite`.
- **The monthly drill on a second machine (§8c).** Wave `s` restores on the same host
  and makes the drill's checks (health, an authenticated read, a `?q=` search) against the
  restored server from inside its container. It does not run `loom log` against a restored server.

**Part 3, on your cluster.**

- **A hosted cluster.** Wave `u` runs k3s in containers: one node, and a second one for
  the restores. Not covered: network disks and disks that belong to one zone, a node that is
  lost or drained, nodes with SELinux, a cloud load balancer in front of the controller, an
  ingress controller other than Traefik (one that appends to `X-Forwarded-For` included), a
  restore after a change of the scheduling rules that the running pod does not have yet, a
  registry that needs credentials, and nodes of another architecture than the machine that built
  the image. The checks of §4 and §6 and the drill of §8c are the ones to run on yours.
- **The pull from a real second machine (§8a).** Wave `u` runs the printed set-up and
  `pull.sh` from a container next to the cluster, in bash and zsh, and the command of the cron
  line with cron's short environment. Not covered: `scp`, cron itself and its mail, a slow
  network, and the renewal of the token.
- **The drill in a second cluster (§8c).** Wave `u` runs the printed drill on a restored
  server, and once more in a new namespace that stands for the other cluster. It does not run
  `loom log` against a restored server.
- **The rollback on a schema that a newer version changed.** Wave `u` checks that the held
  copy outlives the rotation. It does not run an older image.
