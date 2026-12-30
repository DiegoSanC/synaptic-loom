# Choosing and running the database

For whoever deploys the server. Loom keeps the logbook in **PostgreSQL**, the default for a
new deployment, or in **SQLite**, one file on a volume. The image, the commands, the API and
the clients are the same on both (`DESIGN.md` D28).

| | PostgreSQL | SQLite |
|---|---|---|
| Choose it when | You already run PostgreSQL, or buy it as a service | One small host, and no second service to run |
| You supply | A database and its URL | A volume |
| Backups | Yours, with PostgreSQL's tools: [POSTGRES-BACKUP.md](POSTGRES-BACKUP.md) | On Compose, the `backup` service: [SERVER-GUIDE.md](SERVER-GUIDE.md) Part 2 §8. On Kubernetes, the `backup` container: Part 3 §8. On Fly, volume snapshots |
| Deploy with | `deploy/compose/compose.postgresql.yml`: [§2](#2-deploy-on-postgresql) | `deploy/compose/docker-compose.yml`, `deploy/kubernetes/` or `fly.toml`: [§3](#3-deploy-on-sqlite) |

Run **one** server process on either database: the rate limits live in the process.

## 1. The settings

The server and `python -m server.admin` read the same three environment variables.

| Variable | Meaning |
|---|---|
| `LOOM_DATABASE_URL` | Selects PostgreSQL. `postgresql://user:password@host:5432/database`, or `postgres://…`. **It is a secret.** |
| `LOOM_DB` | Selects SQLite. In a container: the absolute path of a file on a volume, e.g. `/data/loom.db`. |
| `LOOM_DB_BACKEND` | Optional: `postgresql` or `sqlite`, in lower case. It must agree with the variable you set. |

Set exactly one of the first two. The image sets neither, and no database ever stands in for
another:

| You set | A container of the image |
|---|---|
| `LOOM_DATABASE_URL` | runs on PostgreSQL and never touches `/data` |
| `LOOM_DB=/data/loom.db` | runs on SQLite, in that file |
| nothing | exits 78 |
| both, or a variable with a blank value | exits 78 |
| `LOOM_DB_BACKEND=sqlite` with no `LOOM_DB` | exits 78 |
| `LOOM_DB` with a relative path, a `..`, a directory, or a URL anywhere in it | exits 78 |

Exit 78 means that the configuration is wrong. The log names the variable and never prints
its value. Nothing was created. With a restart policy the container tries again until you
correct the setting, so read `docker compose logs loom`.

Outside a container, `LOOM_DB_BACKEND=sqlite` alone uses `./loom.db`.

## 2. Deploy on PostgreSQL

You need a Linux host with Docker Engine 25+ and the Compose v2 plugin, `git`, and a
PostgreSQL server that the host can reach. **PostgreSQL 17 is the tested version.** Loom does
not create, run or upgrade that server.

### 2a. Create the database

Give Loom a database of its own. The encoding must be `UTF8`. The role owns the database and
needs no superuser right. As an administrator, in `psql`:

```sql
CREATE ROLE loom LOGIN;
\password loom
CREATE DATABASE loom OWNER loom ENCODING 'UTF8' TEMPLATE template0;
```

`\password` asks for the password, so it stays out of the shell history and the server's log.
`openssl rand -hex 24` makes one with no special characters. In a URL, any other special
character must be percent-encoded.

### 2b. Configure

Use a clone of its own. A clone that already runs the SQLite stack has a `.env` for that one.

```bash
git clone <repo-url> loom && cd loom/deploy/compose
install -m 600 /dev/null .env
$EDITOR .env
```

```bash
# .env
COMPOSE_FILE=compose.postgresql.yml
LOOM_DATABASE_URL='<your PostgreSQL URL>'
LOOM_PUBLIC_URL=https://loom.example.com
LOOM_CLIENT_IP_SOURCE=header:x-real-ip
```

- **`COMPOSE_FILE`** makes every `docker compose` command in this directory use the
  PostgreSQL file. Without it, Compose reads `docker-compose.yml`, the SQLite stack.
- **The single quotes** keep Compose from reading a `$` in the password as a variable.
- **`localhost` in the URL is the container itself.** Use a host name or address that the
  container can reach, also when PostgreSQL runs on the same host.
- **A PostgreSQL on another host needs TLS**, and the container needs a CA certificate to check
  it: see below.
- **`LOOM_PORT`** changes the port on this host, 8080 by default.

`.env` is gitignored. The server receives the URL in the container's environment, so
`docker inspect` and `docker compose config` print it. Do not share their output. `docker
compose config --quiet` checks the file and prints nothing.

**TLS to the database.** `sslmode=verify-full` checks that a CA you trust signed the server's
certificate, and that the certificate is for the host in the URL. `require` encrypts, but do
not rely on it to check who answers
([PostgreSQL 17, SSL support](https://www.postgresql.org/docs/17/libpq-ssl.html)). The image
trusts no CA for this, so you supply the root certificate of the one that signed your
server's. Your provider or your database administrator has it. It is a public file, not a key.

1. Save it on this host, outside the clone, readable by everybody. The server reads it as the
   user `app`:

   ```bash
   sudo install -D -m 644 <downloaded-ca.crt> /etc/loom/postgresql-ca.crt
   ```

2. In `.env`, name the file on this host, and in the URL its path **in the container**, which
   is always `/etc/loom/postgresql-ca.crt`:

   ```bash
   LOOM_DATABASE_CA_FILE=/etc/loom/postgresql-ca.crt
   LOOM_DATABASE_URL='postgresql://<user>:<password>@<host>:5432/loom?sslmode=verify-full&sslrootcert=/etc/loom/postgresql-ca.crt'
   ```

Compose mounts the file read-only. `<host>` must be a name in the server's certificate. The
first command of [§2d](#2d-start-and-check) that connects, `listusers`, is the check: it
answers `(no users)` only if the verification passed. When it fails:

| The error ends in | Look at |
|---|---|
| `TLS certificate problem` | `LOOM_DATABASE_CA_FILE` is not set or names another CA, or the host in the URL is not in the certificate. |
| `the role or the database does not exist` | The role and the database, and also `sslrootcert`: a path that is not in the container gives this error too. |
| Compose says that the bind source path does not exist | `LOOM_DATABASE_CA_FILE` names a file that is not on this host. |

### 2c. Put TLS in front

The server listens on `127.0.0.1:8080` in plain HTTP, and every request carries a token. Do
not publish that port. Put a TLS proxy on the same host in front of it. With Caddy:

```
loom.example.com {
	reverse_proxy 127.0.0.1:8080 {
		header_up X-Real-IP {remote_host}
	}
}
```

The server sees Docker's gateway as the peer of every request, so the proxy must state the
client's address. The rate limits and the audit line use it. The proxy must **replace** the
header, as `header_up` does. If it passes on what the client sent, a client can choose its own
address. With no proxy yet, leave `LOOM_CLIENT_IP_SOURCE` out: all clients then share one
address.

### 2d. Start and check

```bash
docker compose config --quiet                                          # no output: the file is complete
docker compose run --rm --build loom python -m server.admin listusers  # -> (no users)
docker compose up -d --build --wait
curl -sS http://127.0.0.1:8080/api/health                              # -> {"status":"ok","version":"0.1.0"}
docker compose logs loom | grep client_ip_source                       # -> … mode=header:x-real-ip
```

`listusers` is the real test of the database: it connects, creates the tables and reads one.
**`/api/health` does not read the database.** A server that starts has reached it once, and
health stays `ok` if the database goes away later. Monitor PostgreSQL itself.

Then create the first user and the first admin, as in SERVER-GUIDE Part 2 §5:

```bash
docker compose exec -u app loom python -m server.admin invite --email dev@example.com --name dev
docker compose exec -u app loom python -m server.admin promote --email dev@example.com
```

Last, set up the backup and do the drill once: [POSTGRES-BACKUP.md](POSTGRES-BACKUP.md).
Nothing in this stack makes a backup for you.

## 3. Deploy on SQLite

These deployments set `LOOM_DB=/data/loom.db` themselves, so they need no new setting:

- **One host with Docker Compose + Caddy**, with backups: SERVER-GUIDE Part 2.
- **Fly.io:** SERVER-GUIDE Part 1.
- **Kubernetes**, with backups: SERVER-GUIDE Part 3. There is no Kubernetes example for PostgreSQL.

With plain `docker run`, state the path and mount a volume on its directory:

```bash
docker run -d --name loom -p 127.0.0.1:8080:8080 \
       -e LOOM_DB=/data/loom.db -v loom-data:/data <image>
```

The entrypoint gives that whole directory to the user `app`, so it must hold nothing else.

`server/start.sh`, `server/backup.sh`, and the `restore.sh` of `deploy/compose/` and of
`deploy/kubernetes/` are for SQLite only.

## 4. Changing from one database to the other

**Loom has no command that copies a logbook from one database to the other, in either
direction.** Changing the setting starts a second, empty logbook:

- Users, machines, projects and entries stay in the first one. Everybody enrols again.
- Clients do not send old sessions again. They already marked them as delivered.
- The first database is not read, changed or deleted.

Keep the first one, and its backups, for as long as somebody needs what it holds. Do not run
two servers for one team: each entry goes to the server that the client's configuration
names, and nobody is told that the logbook is split.

### Retire the SQLite backup schedule

A SQLite schedule that stays keeps copying the old file and keeps reporting success, while
nothing backs up PostgreSQL. When a team moves off SQLite:

1. Start the PostgreSQL backups first, and check one: [POSTGRES-BACKUP.md](POSTGRES-BACKUP.md).
2. Stop the old server, then take a last backup. On Compose, in the old clone:

   ```bash
   docker compose stop caddy loom
   docker compose exec backup /app/server/backup.sh
   ```

   On Kubernetes the backups run in the server's pod, so take the backup first. An entry stored
   after it is only on the claim `loom-data`. Stop the pod after step 3, in step 4:

   ```bash
   kubectl -n loom exec loom-0 -c backup -- /app/server/backup.sh
   ```

3. Copy that backup off the host, to a directory that no retention rule prunes.
4. Remove every schedule that copies the old database. Look for all of these:
   - the Compose `backup` service: `docker compose stop` in the old clone. Not `down -v`, which
     deletes the database and its backups;
   - the Kubernetes `backup` container: `kubectl -n loom scale statefulset/loom --replicas=0`. Not
     `kubectl delete -k`, which deletes both claims. The next `kubectl apply -k .` starts it again;
   - the off-host pull, `loom-pull`, in the crontab of the machine that runs it;
   - a crontab entry that runs `server/backup.sh` on a host without Compose.

Fly takes its volume snapshots itself, so there is no schedule of yours to remove there. Keep
the old volume for as long as somebody needs the old logbook.

## 5. Upgrading and going back

Take a backup before every upgrade. The server completes its tables when it starts, and it
only adds to them.

| Your deployment | On upgrade to the image with PostgreSQL support | Going back |
|---|---|---|
| Sets `LOOM_DB` (`fly.toml`, `docker-compose.yml`, the ConfigMap of `deploy/kubernetes/`) | Nothing changes. | Run the previous checkout or image on the same volume. |
| `docker run` that relied on the image's own `LOOM_DB` | Exits 78. Add `-e LOOM_DB=/data/loom.db`, the path the image used to set. | As above. |
| New, on PostgreSQL | Starts on an empty database. | Only to an image that knows the [text format](#text-on-postgresql) of your database. Or restore a backup, and run an image that knows the backup's. |

> **Never run an image from before PostgreSQL support in a PostgreSQL deployment.** That image
> does not know `LOOM_DATABASE_URL`. It sets `LOOM_DB` itself, starts on a new, empty SQLite
> file inside the container and answers health with `ok`. What people write there is lost
> with the container.

> **Never run an unreleased PostgreSQL build from before the text format on this database**, or on
> a copy restored from it. That build does not read `loom_schema.text_format`, so it does not stop:
> it starts, shows some texts wrong and can write texts that later images cannot read correctly.
> Nothing repairs them. If it ran, stop it and restore a backup from before that.

> **Never open a database that requires an access policy with an image from before access
> policies**, on PostgreSQL or on SQLite, nor a copy restored from it. That image does not read the
> table `access_requirement`, so it does not stop: it starts, and every user reads every project.
> Before you go back to an older image, run `python -m server.admin access-requirement` with the
> current one. RUNBOOK §2, "A database that requires an access policy (D27)", explains the record
> and when it can be missing.

If you moved a team from SQLite to PostgreSQL and want to go back, start the previous
checkout with its own `.env` and volume. Entries written to PostgreSQL in the meantime stay
there.

## 6. What was tested, and what was not

Run on 2026-12-25 on one Docker host, with synthetic data and PostgreSQL 17:

- The settings table of §1, against the real image (`test/waves/m`).
- §2 with a role that is not a superuser: the checks of §2d, `invite`, `promote`, and the proxy
  header with Caddy 2.11, where a client's own `X-Real-IP` was replaced. The proxy ran in a
  container beside the server, not on the host.
- A logbook that outlives its container on PostgreSQL (`test/waves/m`).
- TLS to the database with the recipe of §2b and a CA made for the test. The server starts with
  the right CA file. It stops with another CA, with no file, and with a host name that is not in
  the certificate (`test/waves/m`).

Not run: a PostgreSQL on another host or from a provider, with its own CA, a connection
pooler, another PostgreSQL version, and PostgreSQL on Fly.io, for which there is no example.
These runs are from before the text format of §7, so they say nothing about it.

## 7. What is different on PostgreSQL

### Text on PostgreSQL

The API takes and returns the same text on both databases, and PostgreSQL adds no limit to the
length of a unique key, such as an e-mail or a git remote. PostgreSQL cannot hold the character
U+0000, so Loom stores two control characters in another form:

| Character | In the database |
|---|---|
| U+0000 | U+0001 U+0001 |
| U+0001 | U+0001 U+0002 |

Every other character is stored as it is, so most texts look the same.

- **Who sees the stored form:** everybody who reads the database without Loom, with `psql`, a
  reporting tool or a dump. SQL functions such as `length` and `LIKE` work on that form too. To
  read the original text, use the API.
- **Do not write to Loom's tables yourself.** Loom does not support it. A text with U+0001 that
  Loom did not write can fail to be read, or read back as another text.
- **The database records its text format**, in `loom_schema.text_format`. The format above is `1`.
  Do not edit it. Loom stops at the start, and changes nothing, in two cases:

| `loom_schema` has | Do this |
|---|---|
| a format that this image does not know | Run an image that knows it, such as the one that created this database. |
| no format | An unreleased build made this database. Give Loom an empty one. No command converts the old one, and Loom does not change or delete it. |

### Search on PostgreSQL

The order of the results, their `rank` and their snippets can differ from SQLite's. A snippet near
a U+0000 is an example. For a user whose access policy gives less than every project, `rank` is the
position of the hit on both: `-1`, `-0.5`, and so on.

**Open limit:** for characters that Unicode added or changed after version 6.1, and for a query
nested deeper than 32 levels, PostgreSQL can also find other entries than SQLite, or
answer `422` where SQLite does not, or the reverse. This limit is not accepted as final.

### Deleting stored extracts

This has two steps, and one command does both:

```bash
docker compose exec -u app loom python -m server.admin extracts --remote <repo> off --purge
```

1. It turns extracts off for the project and deletes the stored ones. This holds even if
   step 2 fails: the server no longer returns them and keeps no new ones.
2. It rewrites their table, so that its files no longer hold the deleted bytes. Another
   transaction holds this step back if it has a lock on that table, or if it began before step 1 and
   can still see the deleted extracts. A running `pg_dump` is an example. A transaction with
   neither need not hold it back, however long it is open. When the step is held back, the command
   says so and exits 1. When that transaction has ended, run the same command again. Only exit 0
   confirms the rewrite.

Exit 0 is about the files of that table only. The write-ahead log, its archive, replicas and
earlier backups keep the extracts until their own retention removes them. The dumps of
[POSTGRES-BACKUP.md](POSTGRES-BACKUP.md) stay until you delete them. If you restore a backup from
before the purge, the extracts come back: run the command again.
