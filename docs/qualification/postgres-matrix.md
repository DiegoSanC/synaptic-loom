# PostgreSQL 14, 15, 16 and 17: readiness matrix

**Checked on 2026-12-30 in local Docker, with synthetic data. PostgreSQL 17 stays the minimum and the
only tested version of the product ([DATABASE.md](../DATABASE.md)). This page does not support an
older version.**

- On 14, 15 and 16 the product refuses to start, and writes nothing.
- In an experiment with a lowered minimum, the server worked on 14, 15 and 16. One thing failed: the
  restore of the [backup guide](../POSTGRES-BACKUP.md), which uses the PostgreSQL 17 client.

## Run it again

```bash
PYTHONPATH="$PWD/client:$PWD" python tools/qualification/postgres_matrix.py
LOOM_PG_MATRIX=1 PYTHONPATH="$PWD/client:$PWD" python -m pytest tools/qualification/test_postgres_matrix.py
```

The second command also compares the report below with the run. Without the variable, no container
starts. The regression suite and CI do not collect these tests.

Exit code: 0 no failure, 1 a failure on 14, 15 or 16, 2 the run proves nothing. A failure on 17
gives 2: that version is the control. The result below gives 1.

It takes about 2 minutes, and longer when it has to pull an image. The Docker engine must have 3 GB of
free memory: the servers keep their data in memory. The storage tests therefore run one version at a time.

## Report

The header has the versions that ran. The images are the tags `postgres:14` to `postgres:17`, so a
later run can use a newer minor version.

<!-- report -->
| Check | 14.25 | 15.20 | 16.16 | 17.12 |
|---|---|---|---|---|
| start of the product, empty database | refused | refused | refused | starts |
| schema: created | pass | pass | pass | pass |
| schema: the same as on 17 | pass | pass | pass | pass |
| inserts and duplicates | pass | pass | pass | pass |
| schema: repeated and migrated | pass | pass | pass | pass |
| search and exact text | pass | pass | pass | pass |
| start of the product, database with rows | refused | refused | refused | starts |
| recovery, client of the same version | pass | pass | pass | pass |
| recovery, client 17 (the guide) | **fail** | **fail** | **fail** | pass |
| repository tests: processes | pass | pass | pass | pass |
| repository tests: storage | pass | pass | pass | pass |
| repository tests: search and text | pass | pass | pass | pass |
<!-- /report -->

## The product, as it is

`server.admin` and the server ran as an operator starts them. On 14, 15 and 16:

- `server.admin` exits 1 and the server exits 3, with `PostgreSQL 17 or later is needed`.
- **Nothing was written.** PostgreSQL gives a transaction id to each transaction that writes. The next
  id was the same before and after. The list of relations was also the same.
- The result is the same on an empty database and on one that already has the tables and rows of Loom.

## The experiment

**Only for this check, and never for a deployment.** Each server process of the experiment gets a lower
minimum in its own memory (`OVERRIDE` in the script). It connects only to a container of the same run.
No file of the product changes, and there is no setting that does this. On 17 there is no override.

| Check | What ran |
|---|---|
| schema: created, the same as on 17 | the columns, constraints and indexes, compared as PostgreSQL prints them |
| schema: repeated and migrated | a repeated start uses no transaction id. The step from version 1 to 2 gives the same schema and keeps the rows |
| inserts and duplicates | a project, entries, an item, an extract and a link. Each repeat is a `409`, also with 8 equal writes at the same time |
| search and exact text | 8 queries (word, accent, prefix, phrase, `NOT`, `OR`, `NEAR`, no result), an item search, a malformed query, and a text with U+0000 |
| recovery | the scripts of the backup guide as printed: a backup, and a restore into a new database on a second server. Then the server reads, searches, refuses a duplicate and writes there |
| repository tests | `test_storage_parity.py` without its SQLite tests, `test_storage_core_pg.py`, `test_pg_search.py` and `test_pg_text.py`: 491 tests on 14, 15 and 16, and 492 on 17 |

The one test that runs only on 17 asserts that the disposable server is a 17.

## The incompatibility

**The PostgreSQL 17 client cannot restore into 14, 15 or 16 with the guide's script.** `pg_restore` 17
sends `SET transaction_timeout = 0`. The older servers do not know that setting:

```text
pg_restore: error: could not execute query: ERROR: unrecognized configuration parameter "transaction_timeout"
```

The script stops at the first error, so the new database stays empty. The live database does not change.
The backup with the 17 client works. With the client of the server's own version, backup and restore work.

The check stops at this error. It does not show whether a later statement would fail too.

## Not checked

- Real data, large databases, speed, and memory use.
- Managed services, TLS, connection poolers, replicas, and other processors than the one that ran this
  (arm64).
- Recovery from a crash or a full disk. The servers ran with `fsync=off` and with data in memory.
- An upgrade of a server between major versions, or a restore from one major version into another.
- Extensions, server plugins, and the Compose and Fly.io deployments.

A lower minimum needs a decision of the owner, a guide for the older clients, and these versions in the
regression suite.

## Cleanup

Each container has the label `loom.postgres-matrix=<run>`, and its port is on `127.0.0.1` only. The run
creates no network and no volume. At the end it looks for its label, and it removes each image that it
had to pull. It uses `docker rm` and `docker rmi` only on what it created.

After a run that was killed: `docker ps -a --filter label=loom.postgres-matrix`.
