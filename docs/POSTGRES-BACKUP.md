# Backup and restore on PostgreSQL

This guide is for a server whose database is PostgreSQL 17. A server on a SQLite file keeps
its own procedure: [Server guide](SERVER-GUIDE.md) Part 2 §8.

`DESIGN.md` D8 says what a backup must be. This is how each point is met here:

| D8 asks for | Here |
|---|---|
| A copy outside the live volume | `loom-pg-backup` runs on **another machine** and keeps the dump there (§2) |
| RPO ≤ 24 h | You schedule it at least every 12 h; `loom-pg-check` fails when the newest dump is older than 24 h (§3) |
| Retention 14 days | Nothing here deletes a dump. `loom-pg-check` lists those older than 14 days, and you decide (§3) |
| Restore into a new volume | `loom-pg-restore` creates a **new database**, on another server, and cannot write into an existing one (§4) |
| A drill | Health, an authenticated read and a `?q=` search on the restored data (§5) |

Loom does not schedule, copy or delete these backups. You do, with your own tools.

A dump is the whole logbook, users and token hashes included. Keep it on an encrypted disk,
in a directory with mode 700, under an account that nobody else uses.

Loom keeps its tables in the schema `public`. That is the supported layout, and the scripts
require it: a backup without `public.entries` is refused.

A dump holds text as Loom stores it, with the characters U+0000 and U+0001 in another form
([DATABASE.md](DATABASE.md#text-on-postgresql)). Whoever reads the dump, or a restored database
with `psql`, sees that form. Do not convert it: the server does, when it reads. The table
`loom_schema` says which form it is, so back up and restore the whole database, never some of its
tables.

## 1. Set up the backup machine, once

Use a Linux machine that shares neither the disk nor the provider account of the database.
It needs `bash`, GNU coreutils and the **PostgreSQL 17 client** (`pg_dump`, `pg_restore`,
`psql`, `createdb`). `pg_dump` refuses a server newer than itself.

**A role that can only read.** Run this in the live database as an administrator. Then set
its password with `\password loom_backup` in `psql`, which sends only a hash: a password
inside an SQL statement can end in the server's log and in your history.

```sql
CREATE ROLE loom_backup LOGIN;
GRANT pg_read_all_data TO loom_backup;
```

**A role that owns restored databases.** Run this on the server that receives restores, not
on the live one, and set its password in the same way. The Loom server will connect to the
restored database as this role.

```sql
CREATE ROLE loom_restored LOGIN CREATEDB;
```

**The connections**, in `~/.pg_service.conf`. The scripts know only these two names. Give
the direct address of each server, not the address of a connection pooler.

```ini
[loom_live]
host=live-db.example.com
port=5432
dbname=loom
user=loom_backup
sslmode=verify-full
sslrootcert=system
connect_timeout=10

[loom_restore]
host=spare-db.example.com
port=5432
dbname=postgres
user=loom_restored
sslmode=verify-full
sslrootcert=system
connect_timeout=10
```

`sslrootcert=system` trusts the machine's public CAs. For a private CA, give the path of its
certificate.

**The passwords**, in `~/.pgpass` with mode 0600. Create the file with `umask 077` and write
it in an editor. Do not use `echo`, `PGPASSWORD` or a `postgresql://` URL on a command line:
they end in the shell history, in `ps` or in a log. libpq ignores the file when others can
read it. The `*` is needed because each restore creates a database with a new name.

```text
live-db.example.com:5432:loom:loom_backup:<password>
spare-db.example.com:5432:*:loom_restored:<password>
```

Save the three scripts of this guide in `~/bin` and make them executable.

**One directory for each database, with the name of the database.** For the database `loom`:
`mkdir -m 700 ~/loom-dumps ~/loom-dumps/loom`. `loom-pg-backup` refuses a directory with
another name. The dumps of two databases therefore never mix, and a recent dump of one cannot
hide that the other has none (§6).

## 2. Back up

```bash
#!/usr/bin/env bash
# loom-pg-backup DIRECTORY: one verified dump of the database in the service loom_live.
set -euo pipefail
umask 077
dir="$(cd -- "${1:?usage: loom-pg-backup DIRECTORY}" && pwd)"
name="$(date -u +loom-%Y%m%dT%H%M%SZ)"
work="$(mktemp -d "$dir/.loom-XXXXXXXX")"
trap 'rm -rf -- "$work"' EXIT
fail() { echo "loom-pg-backup: $*" >&2; exit 1; }

pg_dump --dbname="service=loom_live" --no-password --format=custom --no-owner --no-acl \
  --lock-wait-timeout=60s --file="$work/$name.dump"
# Read the whole archive back: --list alone does not notice a truncated one.
pg_restore --file=/dev/null "$work/$name.dump"
contents="$(pg_restore --list "$work/$name.dump")"
[[ "$contents" == *" TABLE DATA public entries "* ]] ||
  fail "no entries table in the dump: is loom_live the Loom database?"
database="$(sed -n 's/^; *dbname: //p' <<<"$contents")"
[ "$database" = "${dir##*/}" ] ||
  fail "loom_live is the database $database, and this directory is for ${dir##*/}"
(cd "$work" && sha256sum "$name.dump" >"$name.dump.sha256")
sync "$work/$name.dump" "$work/$name.dump.sha256" "$work"

# One rename publishes the dump and its checksum together, or nothing. mv -n does not replace
# what has the name already, and it can report success then: look at what it did.
mv --no-clobber --no-target-directory "$work" "$dir/$name"
[ ! -e "$work" ] || fail "$dir/$name: File exists"
sync "$dir"
echo "loom-pg-backup: wrote $dir/$name ($(stat -c %s "$dir/$name/$name.dump") bytes)" \
  "from the database $database"
```

```console
$ loom-pg-backup ~/loom-dumps/loom
loom-pg-backup: wrote /home/ops/loom-dumps/loom/loom-20270114T030000Z (48213 bytes) from the database loom
```

- `pg_dump` reads one consistent snapshot while the server keeps writing.
- A backup is one directory, `loom-<UTC time>`, with the dump and its checksum. Its mode is
  0700, and its files are 0600. Nothing changes it after it is published.
- The dump is made in a hidden directory. That directory gets its final name in one step,
  after the dump was read back. A `loom-*` directory is therefore always a complete backup,
  also when two runs finish at the same time.
- A failed run exits non-zero, writes the reason to stderr, removes its hidden directory and
  touches nothing else. A run stopped with `kill -9` or by a power cut can leave a `.loom-*`
  directory: it is not a backup, and you can remove it.
- A dump that waits more than 60 s for a table lock, for example behind a migration, fails.

Schedule it with your own scheduler, **at least every 12 h**: one failed run then still
leaves a dump younger than 24 h. Send a non-zero exit to a place that somebody reads.

## 3. Check, keep and rotate

A scheduler that stopped reports nothing. Run this check every day, from a scheduler that is
not the one of the backup, and alert on a non-zero exit:

```bash
#!/usr/bin/env bash
# loom-pg-check DIRECTORY: fail unless the newest dump is intact and younger than 24 hours.
set -euo pipefail
export LC_ALL=C
shopt -s nullglob
cd -- "${1:?usage: loom-pg-check DIRECTORY}"
name_at() { date -u -d "$1" +loom-%Y%m%dT%H%M%SZ; }
fail() { echo "loom-pg-check: $*" >&2; exit 1; }

backups=(loom-????????T??????Z)
[ "${#backups[@]}" -gt 0 ] || fail "no backup in $PWD"
newest="${backups[-1]}"
[[ ! "$newest" < "$(name_at '24 hours ago')" ]] ||
  fail "the newest backup, $newest is older than 24 hours"
[[ ! "$newest" > "$(name_at '1 hour')" ]] || fail "$newest is dated in the future"
# Hash this dump, and compare the whole line: `sha256sum --check` would hash whatever file
# the checksum file names.
recorded="$(cat -- "$newest/$newest.dump.sha256")"
actual="$(cd -- "$newest" && sha256sum -- "$newest.dump")"
[ "$actual" = "$recorded" ] || fail "$newest: the checksum did NOT match"

echo "loom-pg-check: ${#backups[@]} backup(s), oldest ${backups[0]}, newest $newest"
limit="$(name_at '14 days ago')"
for backup in "${backups[@]}"; do
  if [[ "$backup" < "$limit" ]]; then echo "older than 14 days: $backup"; fi
done
```

It reads the age from the name, so a copy that changes file times does not mislead it. A name
more than 1 h ahead fails too: a wrong clock would otherwise hide that the backups stopped.

**Rotation is yours.** Keep every backup of the last 14 days. After that, remove a listed
`loom-*` directory by hand or with your own tool, and only after the check passes: when
backups stop, an automatic rotation deletes the last good ones.

**A second copy.** If the backup machine shares a disk, a site or a provider account with
the database, pull the backups to a machine that does not, into a directory with the same
name. The tool must copy each `loom-*` directory whole, ignore the `.loom-*` ones, and never
replace or delete a file at the destination. Run `loom-pg-check` there too: that copy is the
one that survives. While a directory is only half copied, the check fails.

## 4. Restore: always into a new database

Use a server that is **not** the live one, on its own volume, with the same locale and
nothing that clients can reach. The live server is not needed, so the steps are the same
when it is lost.

```bash
#!/usr/bin/env bash
# loom-pg-restore FILE: restore one dump into a NEW database on the server in loom_restore.
set -euo pipefail
file="${1:?usage: loom-pg-restore FILE}"
# A damaged dump stops here, before any server is contacted. The whole line is compared, so
# the checksum has to be about this file and no other.
recorded="$(cat -- "$file.sha256")"
actual="$(cd -- "$(dirname -- "$file")" && sha256sum -- "$(basename -- "$file")")"
[ "$actual" = "$recorded" ] || {
  echo "loom-pg-restore: $file: the checksum did NOT match" >&2
  exit 1
}
pg_restore --file=/dev/null "$file"

# CREATE DATABASE fails when the name exists, and everything after it names this database.
db="loom_restored_$(date -u +%Y%m%dt%H%M%Sz)"
createdb --maintenance-db="service=loom_restore" --no-password \
  --template=template0 --encoding=UTF8 "$db"
trap 'echo "loom-pg-restore: failed; do not use $db" >&2' ERR
pg_restore --dbname="service=loom_restore dbname=$db" --no-password --no-owner --no-acl \
  --single-transaction --exit-on-error "$file"
psql --dbname="service=loom_restore dbname=$db" --no-password --no-psqlrc --quiet \
  --set=ON_ERROR_STOP=1 --command="ANALYZE"
counts="$(psql --dbname="service=loom_restore dbname=$db" --no-password --no-psqlrc \
  --set=ON_ERROR_STOP=1 --tuples-only --no-align --command="
    SELECT format('%s users, %s projects, %s entries', (SELECT count(*) FROM public.users),
      (SELECT count(*) FROM public.projects), (SELECT count(*) FROM public.entries))")"
echo "loom-pg-restore: restored $counts into $db"
```

```console
$ loom-pg-restore ~/loom-dumps/loom/loom-20270114T030000Z/loom-20270114T030000Z.dump
loom-pg-restore: restored 3 users, 2 projects, 41 entries into loom_restored_20270114t091500z
```

- The script never drops, cleans or renames anything. Do not add `--clean` or `--create` to
  its `pg_restore`: they make it act on the database that the dump came from.
- The load is one transaction. If it fails, the new database stays empty and the script
  names it. Correct the cause and run the script again: it creates another database.
- The dump has no roles, grants or database settings (`ALTER DATABASE … SET`). If the live
  database has any that you added, apply them to the new one.
- The dump keeps its text format, and a restore does not change it. Run a Loom version that knows
  that format: the server refuses a database whose format it does not know, or that records none.
  An unreleased build from before the text format does not refuse. Never run one on a restored
  database ([DATABASE.md](DATABASE.md#5-upgrading-and-going-back)).

## 5. The drill

A backup that was never restored is a hope. Do this once a month with the newest dump of the
**off-host** copy, and after every restore. A drill on an empty database proves only the
mechanics: use a dump with real entries.

1. Run `loom-pg-check` on the copy, then `loom-pg-restore`. Compare its counts with what you
   expect at the time in the backup's name. The live server can have more: it kept working.
2. Start a Loom server on the restored database, reachable only from this machine. Use the
   version that made the data: a newer one migrates the schema when it starts. Write its
   settings in `~/loom-drill.env` with `umask 077` and an editor. In a URL, the special
   characters of a password are percent-encoded.

   ```text
   LOOM_DATABASE_URL=postgresql://loom_restored:<password>@spare-db.example.com:5432/<new database>?sslmode=verify-full&sslrootcert=system
   ```

   ```console
   $ docker run --rm --name loom-drill --env-file ~/loom-drill.env -p 127.0.0.1:8099:8080 <server image>
   ```

   The URL alone selects PostgreSQL, which is the default. `LOOM_DB_BACKEND=postgresql` beside
   it is valid too. Do not set `LOOM_DB`: it selects a SQLite file, and the server stops on
   the conflict.

   `docker inspect` shows these settings while the container exists. If the image has no
   public CAs, mount the CA file and give its path in `sslrootcert`.
3. Write a device token that existed when the dump was made in `~/loom-drill.header`, in the
   same way, as the line `Authorization: Bearer <token>`. Then, in another terminal:

   ```console
   $ curl -fsS http://127.0.0.1:8099/api/health
   $ curl -fsS -H @$HOME/loom-drill.header http://127.0.0.1:8099/api/projects
   $ curl -fsS -H @$HOME/loom-drill.header 'http://127.0.0.1:8099/api/projects/<id>/entries?q=<word>'
   ```

   The drill passes when health is `ok`, the projects are yours, and the search returns the
   entry that you know contains the word. Health alone proves nothing about the data: it
   does not read the database.
4. Write down the date, the backup, the counts and the time it took. Stop the container and
   remove the two `loom-drill` files. Drop the drill's database by its full
   `loom_restored_…` name, on the spare server, when you no longer need it.

## 6. Put the restored database in service, and go back

Four settings name the database in service. They change **together**, and the same list is
valid in both directions:

| Setting | Value |
|---|---|
| `LOOM_DATABASE_URL`, where your deployment keeps its secrets | the database in service |
| `loom_live` in `~/.pg_service.conf`: `host`, `port`, `dbname` | the same database |
| The directory of every scheduled `loom-pg-backup` and `loom-pg-check`, and of the off-host copy | `~/loom-dumps/<that database>` |
| `loom_restore` in `~/.pg_service.conf` | a server that is **not** in service |

Prepare the new database once, before the change: create `loom_backup` on its server (§1),
**add** its line to `~/.pgpass`, and create `~/loom-dumps/<new database>` with mode 700. Keep
the old role, line and directory: they are what you need to go back.

**The change.** Do the steps in this order:

1. Pause the scheduled backup. **Stop the Loom server**: two servers on two databases split
   the logbook without a sign.
2. If the database that leaves service still answers, run `loom-pg-backup` with its own
   directory: no later backup includes its last entries. When you leave the original and its
   data is good, you can restore this dump, prepare that database and repeat the drill, so
   that nothing is lost. That database is then the new one in the next steps.
3. Change the four settings.
4. Run `loom-pg-backup` with the new directory. Read the database in its message: it must be
   the one in `LOOM_DATABASE_URL`. If only one of `loom_live` and the directory changed, the
   script refuses. If you forgot both, only this message shows it.
5. Start the server. Repeat the three requests of §5 against the public address.
6. Resume the scheduled backup. Run `loom-pg-check` with the new directory, pull the off-host
   copy and check it there. Until this passes, the RPO of 24 h is not met for the database in
   service, whatever the other directory holds.

**To go back**, do the same six steps with the old database as the new one, and restore
nothing in step 2. This works because nothing here changes the old database. Do not go back
with `LOOM_DATABASE_URL` alone: the backups would continue, with success, on the database
that you left. The newest dump in the old directory is from before the first change, so step
4 matters here too.

The two databases do not merge. Entries written after the dump are only in the old one, and
entries written after the change only in the new one. Keep the database and the directory
that left service until the drill passes on the other one and you no longer need them. Its
backups keep their 14 days.

## 7. A managed PostgreSQL

The provider's snapshots or point-in-time recovery can replace §2 to §4 when they meet the
same requirements:

- The newest recovery point is always younger than 24 h, and at least 14 days are kept.
  Check both in the provider's console: a default is often shorter.
- The restore creates a **new** instance. Never use a restore "in place".
- A failed or missing snapshot alerts somebody.
- You did the drill of §5 on an instance restored in that way.

Such snapshots are deleted with the provider account. Keep a dump of §2 outside it as well.

A restored instance usually keeps the name of the database. Its server is a different one, so
its dumps need a different directory: use another parent, for example
`~/loom-dumps/<new instance>/loom`. The message of step 4 in §6 cannot tell the two apart:
compare the `host` in `loom_live` with the one in `LOOM_DATABASE_URL`.

## 8. What is tested

`server/tests/test_postgres_backup.py` takes the scripts, the roles and the service file out
of this guide and runs them between two disposable PostgreSQL 17 servers with synthetic
data. It covers the restore on the second server, the failures described above, that the
original does not change, and the backups of §6 in both directions. Its databases have small
tables of the test, not Loom's own, so it does not cover the text format. It does not cover TLS,
your scheduler and off-host copy, §5 and §6 with a running Loom server, or any managed
provider.
