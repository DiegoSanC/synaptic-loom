"""D26 on PostgreSQL — a server plugin keeps its own tables in the database Loom uses.

The plugins are installed as `test_plugins.py` installs them, and the server is a fresh
interpreter on a real PostgreSQL 17 (`pg_support.postgres`). The database is read back with
psycopg directly, so what these tests see is what was committed. `test_plugin_tables.py`
holds what is the same on SQLite.
"""
import json
import os
import subprocess
import sys
import textwrap
from itertools import count
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest

from server.tests.pg_support import Secret, postgres
from test_plugin_tables import SERVE
from test_plugins import REPO_ROOT, _install, _site

_NUMBERS = count(1)

# One source for both databases: only the type of the id is chosen by the database.
PORTABLE = """
from fastapi import Request
from server import db, storage

def ensure(conn):
    number = ("BIGINT GENERATED ALWAYS AS IDENTITY" if storage.is_postgres(conn)
              else "INTEGER")
    storage.begin_write(conn)
    try:
        conn.execute(f"CREATE TABLE IF NOT EXISTS example_notes (id {number} PRIMARY KEY, "
                     "user_id BIGINT NOT NULL REFERENCES users(id), "
                     "project_id BIGINT NOT NULL REFERENCES projects(id), body TEXT NOT NULL)")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise

def register(app):
    db.extend_schema(ensure)

    @app.post("/plugin/notes")
    def add(request: Request, project_id: int):
        conn = db.connect()
        try:
            conn.execute("INSERT INTO example_notes (user_id, project_id, body) "
                         "VALUES (?, ?, 'kept')", (request.state.user_id, project_id))
            conn.commit()
        except storage.INTEGRITY_ERRORS:
            return {"stored": False}
        finally:
            conn.close()
        return {"stored": True}

    @app.get("/plugin/notes")
    def notes():
        conn = db.connect()
        try:
            return [list(row) for row in conn.execute("SELECT * FROM example_notes")]
        finally:
            conn.close()
"""


@pytest.fixture(scope="module")
def cluster():
    with postgres() as url:
        yield url


@pytest.fixture
def url(cluster):
    """An empty database of its own."""
    import psycopg

    name = f"plugin{next(_NUMBERS)}"
    with psycopg.connect(cluster, autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {name} TEMPLATE template0 LOCALE 'en_US.utf8'")
    return Secret(urlunsplit(urlsplit(cluster)._replace(path=f"/{name}")))


def _python(tmp_path: Path, url: str, *args: str, token: str = "",
            **selected: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("LOOM_")}
    env |= {"PYTHONPATH": os.pathsep.join([str(tmp_path / "site"), str(REPO_ROOT)]),
            "LOOM_TEST_TOKEN": token, **(selected or {"LOOM_DATABASE_URL": url})}
    return subprocess.run([sys.executable, *args], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=60)


def _start(tmp_path: Path, url: str, *requests: str, **more) -> subprocess.CompletedProcess:
    return _python(tmp_path, url, "-c", SERVE, *requests, **more)


def _run(tmp_path: Path, url: str, script: str) -> object:
    """What ``script`` prints as JSON, in one interpreter with the plugins installed."""
    done = _python(tmp_path, url, "-c", "import json\n" + textwrap.dedent(script))
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _query(url: str, sql: str) -> list[tuple]:
    import psycopg

    with psycopg.connect(url, autocommit=True) as conn:
        return conn.execute(sql).fetchall()


def _tables(url: str, *names: str) -> list[str]:
    listed = ", ".join(f"'{name}'" for name in names)
    return [row[0] for row in _query(
        url, "SELECT relname::text FROM pg_class WHERE relkind = 'r' "
             f"AND relname IN ({listed}) ORDER BY relname")]


def _plugin(body: str) -> str:
    """A plugin whose schema function has ``body``."""
    return ("from server import db, storage\n\nkept = []\n\ndef ensure(conn):\n"
            + textwrap.indent(textwrap.dedent(body).strip(), "    ")
            + "\n\ndef register(app):\n    db.extend_schema(ensure)\n")


def _creates(table: str, then: str = "conn.commit()") -> str:
    return _plugin(f"storage.begin_write(conn)\n"
                   f"conn.execute('CREATE TABLE IF NOT EXISTS {table} (id BIGINT)')\n{then}")


@pytest.mark.parametrize("backend", ["sqlite", "postgresql"])
def test_one_plugin_source_keeps_its_table_and_rows_on_either_store(tmp_path, url, backend):
    """The start creates the table, its keys to the core's tables hold, and a second start
    keeps the row."""
    selected = {"LOOM_DB": str(tmp_path / "loom.db")} if backend == "sqlite" else {}
    _install(_site(tmp_path), "example", PORTABLE)
    added = _python(tmp_path, url, "-m", "server.admin", "adduser", "--name", "dev1",
                    "--email", "dev1@example.test", **selected)
    assert added.returncode == 0, added.stderr
    token = added.stdout.split("cannot be recovered):\n")[1].split()[0]

    first = _start(tmp_path, url, "POST /plugin/notes?project_id=1", token=token, **selected)
    assert first.returncode == 0, first.stderr
    assert f"backend={backend}" in first.stderr
    assert json.loads(first.stdout) == [[200, {"stored": False}]]      # no such project
    _python(tmp_path, url, "-c", textwrap.dedent("""
        from server import db
        conn = db.connect()
        conn.execute("INSERT INTO projects (canonical_remote, name, created_by, created_at) "
                     "VALUES ('github.com/example/repo', 'repo', 1, '2026-01-01T00:00:00Z')")
        conn.commit()
    """), **selected).check_returncode()
    stored = _start(tmp_path, url, "POST /plugin/notes?project_id=1", token=token, **selected)
    assert json.loads(stored.stdout) == [[200, {"stored": True}]], stored.stderr

    again = _start(tmp_path, url, "GET /plugin/notes", token=token, **selected)

    assert again.returncode == 0, again.stderr
    ((status, rows),) = json.loads(again.stdout)
    assert status == 200
    assert [row[1:] for row in rows] == [[1, 1, "kept"]]


def test_functions_run_in_load_order_after_the_core_with_no_transaction_open(tmp_path, url):
    """`zeta` is installed first and loads last."""
    site = _site(tmp_path)
    for name in ("zeta", "alpha"):
        _install(site, name, _plugin(f"""
            in_transaction = conn.in_transaction
            found = [row[0] for row in conn.execute(
                "SELECT relname::text FROM pg_class WHERE relkind = 'r' AND relname IN "
                "('entry_extracts', 'alpha_seen', 'zeta_seen') ORDER BY relname")]
            storage.begin_write(conn)
            conn.execute("CREATE TABLE {name}_seen (tables TEXT, in_transaction TEXT)")
            conn.execute("INSERT INTO {name}_seen VALUES (?, ?)",
                         (",".join(found), str(in_transaction)))
            conn.commit()
        """))

    started = _start(tmp_path, url)

    assert started.returncode == 0, started.stderr
    assert "server_plugins names=alpha,zeta" in started.stderr
    assert _query(url, "SELECT * FROM alpha_seen") == [("entry_extracts", "False")]
    assert _query(url, "SELECT * FROM zeta_seen") == [("alpha_seen,entry_extracts", "False")]


def test_every_initialisation_runs_the_functions_also_when_the_core_is_complete(tmp_path, url):
    """The second one finds a complete core schema, for which `pg_schema.ensure` returns
    early."""
    _install(_site(tmp_path), "counting", _plugin("""
        storage.begin_write(conn)
        conn.execute("CREATE TABLE IF NOT EXISTS counting_runs (run BIGINT)")
        conn.execute("INSERT INTO counting_runs VALUES (1)")
        conn.commit()
    """))

    assert _run(tmp_path, url, """
        from server import app, db

        open_after = []
        for _ in range(2):
            conn = db.init_db()
            open_after.append(conn.in_transaction)
            conn.close()
        print(json.dumps(open_after))
    """) == [False, False]
    assert _query(url, "SELECT count(*) FROM counting_runs") == [(2,)]


def test_simultaneous_initialisations_create_the_table_once(tmp_path, url):
    _install(_site(tmp_path), "example", PORTABLE)

    assert _run(tmp_path, url, """
        from concurrent.futures import ThreadPoolExecutor
        from server import app, db

        with ThreadPoolExecutor(4) as pool:
            for conn in pool.map(lambda _: db.init_db(), range(4)):
                conn.close()
        print(json.dumps("done"))
    """) == "done"
    assert _tables(url, "users", "example_notes") == ["example_notes", "users"]


def test_a_plugin_is_added_to_a_database_that_had_none(tmp_path, url):
    site = _site(tmp_path)
    assert _start(tmp_path, url).returncode == 0
    assert _tables(url, "users", "example_notes") == ["users"]
    _install(site, "example", PORTABLE)

    started = _start(tmp_path, url)

    assert started.returncode == 0, started.stderr
    assert _tables(url, "users", "example_notes") == ["example_notes", "users"]


def test_a_function_that_raises_stops_the_server_and_names_the_plugin(tmp_path, url):
    """`alpha` committed before it, `zeta` never runs, and the core's schema stays."""
    site = _site(tmp_path)
    _install(site, "alpha", _creates("alpha_notes"))
    _install(site, "faulty", _creates("faulty_notes", "raise ValueError('no room')"))
    _install(site, "zeta", _creates("zeta_notes"))

    started = _python(tmp_path, url, "-m", "uvicorn", "server.app:app", "--port", "0")

    assert started.returncode == 3, started.stderr
    assert "server plugin 'faulty' failed to extend the schema: no room" in started.stderr
    assert "Application startup failed. Exiting." in started.stderr
    assert _tables(url, "users", "alpha_notes", "faulty_notes", "zeta_notes") == [
        "alpha_notes", "users"]


@pytest.mark.parametrize("body", [
    "storage.begin_write(conn)\nconn.execute('CREATE TABLE open_notes (id BIGINT)')",
    "conn.execute(\"INSERT INTO projects (name, created_at) VALUES ('open', 'now')\")",
    """
    storage.begin_write(conn)
    conn.execute('CREATE TABLE open_notes (id BIGINT)')
    try:
        conn.execute('SELECT * FROM open_missing')
    except storage.ERRORS:
        pass
    """,
], ids=["begun", "begun by its write", "failed"])
def test_a_function_that_leaves_a_transaction_open_stops_the_server(tmp_path, url, body):
    """`later` must not commit what `held` left, nor run."""
    site = _site(tmp_path)
    _install(site, "held", _plugin(body))
    _install(site, "later", _creates("later_notes"))

    started = _start(tmp_path, url)

    assert started.returncode == 1, started.stderr
    assert ("server plugin 'held' failed to extend the schema: it left a transaction open"
            in started.stderr)
    assert _tables(url, "open_notes", "later_notes") == []
    assert _query(url, "SELECT count(*) FROM projects") == [(0,)]


@pytest.mark.parametrize("then, complaint", [
    ("", "it left a transaction open"),
    ("raise ValueError('midway')", "midway"),
], ids=["left open", "raised"])
def test_a_refused_function_holds_no_lock_and_no_connection(tmp_path, url, then, complaint):
    """The plugin keeps the connection and a cursor, and the process goes on: another
    connection writes at once, and the database counts no session of the failed start."""
    _install(_site(tmp_path), "held", _creates(
        "held_notes", f"kept.append((conn, conn.execute('SELECT 1')))\n{then}"))

    assert _run(tmp_path, url, """
        import held_plugin
        from server import app, db

        try:
            db.init_db()
        except RuntimeError as exc:
            refused = str(exc)
        other = db.connect()
        other.begin(wait_ms=1000)
        other.rollback()
        print(json.dumps([refused, held_plugin.kept[0][0].raw.closed]))
    """) == [f"server plugin 'held' failed to extend the schema: {complaint}", True]
    assert _tables(url, "held_notes") == []


def test_a_function_that_asks_to_exit_leaves_nothing_and_goes_on_as_it_is(tmp_path, url):
    _install(_site(tmp_path), "leaving", _creates("leaving_notes", "raise SystemExit(25)"))

    assert _run(tmp_path, url, """
        from server import app, db

        try:
            db.init_db()
        except SystemExit as exc:
            print(json.dumps(exc.code))
    """) == 25
    assert _tables(url, "leaving_notes") == []


@pytest.mark.parametrize("then, complaint", [
    ("raise ValueError('midway')", "midway"),
    ("", "it left the connection closed"),
], ids=["raises", "returns"])
def test_a_function_that_closes_the_connection_stops_the_server(tmp_path, url, then, complaint):
    _install(_site(tmp_path), "closer", _plugin(f"conn.close()\n{then}"))

    started = _start(tmp_path, url)

    assert started.returncode == 1, started.stderr
    assert (f"server plugin 'closer' failed to extend the schema: {complaint}"
            in started.stderr)


@pytest.mark.parametrize("function, complaint", [
    ("async def ensure(conn):\n    pass", "it is asynchronous, and nothing awaits it"),
    ("def ensure(conn):\n    yield conn", "it is a generator, and nothing runs it"),
], ids=["async function", "generator"])
def test_a_function_whose_body_would_not_run_stops_the_server(
        tmp_path, url, function, complaint):
    _install(_site(tmp_path), "lazy", f"""
from server import db

{function}

def register(app):
    db.extend_schema(ensure)
""")

    started = _start(tmp_path, url)

    assert started.returncode == 1, started.stderr
    assert (f"server plugin 'lazy' failed to extend the schema: {complaint}"
            in started.stderr)
    assert "was never awaited" not in started.stderr


def test_a_change_outside_a_transaction_is_refused_as_the_cores_own_would_be(tmp_path, url):
    """Only `storage.begin_write` opens a transaction that can change the schema."""
    _install(_site(tmp_path), "hasty", _plugin(
        "conn.execute('CREATE TABLE hasty_notes (id BIGINT)')"))

    started = _start(tmp_path, url)

    assert started.returncode == 1, started.stderr
    assert "server plugin 'hasty' failed to extend the schema: PostgreSQL: " in started.stderr
    assert _tables(url, "hasty_notes") == []


def test_admin_commands_load_no_plugin_and_work_next_to_its_table(tmp_path, url):
    _install(_site(tmp_path), "example", PORTABLE)
    listed = _python(tmp_path, url, "-m", "server.admin", "listusers")
    assert listed.returncode == 0, listed.stderr
    assert _tables(url, "users", "example_notes") == ["users"]
    assert _start(tmp_path, url).returncode == 0

    added = _python(tmp_path, url, "-m", "server.admin", "adduser", "--name", "dev1",
                    "--email", "dev1@example.test")

    assert added.returncode == 0, added.stderr
    assert _tables(url, "users", "example_notes") == ["example_notes", "users"]


def test_the_cores_schema_removes_no_user_and_no_project_and_gives_no_id_twice(tmp_path, url):
    """What `test_permanent_rows.py` asks of SQLite's schema: no key of `users` or
    `projects` cascades, no trigger or rule exists, and the database alone gives the ids."""
    assert _start(tmp_path, url).returncode == 0

    assert _query(url, "SELECT conname FROM pg_constraint WHERE contype = 'f' AND confdeltype "
                       "= 'c' AND conrelid IN ('users'::regclass, 'projects'::regclass)") == []
    assert _query(url, "SELECT tgname FROM pg_trigger WHERE NOT tgisinternal") == []
    assert _query(url, "SELECT rulename FROM pg_rules WHERE schemaname = 'public'") == []
    assert _query(url, "SELECT table_name::text, identity_generation::text, "
                       "identity_cycle::text FROM information_schema.columns WHERE "
                       "table_schema = 'public' AND column_name = 'id' AND "
                       "table_name IN ('users', 'projects') ORDER BY table_name") == [
        ("projects", "ALWAYS", "NO"), ("users", "ALWAYS", "NO")]
