"""D26 — a server plugin may keep its own tables, in the server's one database file.

The plugins are installed as `test_plugins.py` installs them: a distribution on the path of
a fresh interpreter that imports `server.app`. The database is read back with `sqlite3`
directly, so what these tests see is what is in the file.
"""
import json
import os
import sqlite3
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from test_plugins import REPO_ROOT, _install, _site

# One server start, by the app's own lifespan. Each argument is `METHOD path`, sent with
# the bearer in LOOM_TEST_TOKEN; the status codes and bodies are printed as JSON.
SERVE = textwrap.dedent("""
    import json, logging, os, sys
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(name)s %(message)s")
    from fastapi.testclient import TestClient
    from server.app import app

    headers = {"Authorization": "Bearer " + os.environ.get("LOOM_TEST_TOKEN", "")}
    answers = []
    with TestClient(app, raise_server_exceptions=False) as client:
        for arg in sys.argv[1:]:
            method, path = arg.split(" ")
            answer = client.request(method, path, headers=headers)
            answers.append([answer.status_code, answer.json()])
    print(json.dumps(answers))
""")

EXAMPLE = """
import sqlite3, sys
from fastapi import Request
from server import db

print("example_plugin was imported", file=sys.stderr)

def ensure(conn):
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'example_notes'").fetchone():
        return
    conn.execute("CREATE TABLE example_notes (id INTEGER PRIMARY KEY, "
                 "user_id INTEGER NOT NULL REFERENCES users(id), "
                 "project_id INTEGER NOT NULL REFERENCES projects(id), body TEXT NOT NULL)")

def register(app):
    db.extend_schema(ensure)

    @app.post("/plugin/notes")
    def add(request: Request, project_id: int, user_id: int = 0):
        conn = db.connect()
        try:
            conn.execute("INSERT INTO example_notes (user_id, project_id, body) "
                         "VALUES (?, ?, 'kept')", (user_id or request.state.user_id, project_id))
            conn.commit()
        except sqlite3.IntegrityError as exc:
            return {"error": str(exc)}
        finally:
            conn.close()
        return {"error": None}

    @app.get("/plugin/notes")
    def notes():
        conn = db.connect()
        try:
            return [list(row) for row in conn.execute("SELECT * FROM example_notes")]
        finally:
            conn.close()
"""

REMOTE = "github.com/example/repo"


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("LOOM_")}
    return {**env, "PYTHONPATH": os.pathsep.join([str(tmp_path / "site"), str(REPO_ROOT)]),
            "LOOM_DB": str(tmp_path / "loom.db"), **extra}


def _start(tmp_path: Path, *requests: str, token: str = "") -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-c", SERVE, *requests], cwd=tmp_path,
                          env=_env(tmp_path, LOOM_TEST_TOKEN=token),
                          capture_output=True, text=True, timeout=60)


def _run(tmp_path: Path, script: str) -> object:
    """What ``script`` prints as JSON, in one interpreter with the plugins installed."""
    done = subprocess.run([sys.executable, "-c", "import json\n" + textwrap.dedent(script)],
                          cwd=tmp_path, env=_env(tmp_path), capture_output=True, text=True,
                          timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _query(tmp_path: Path, sql: str, name: str = "loom.db") -> list[tuple]:
    conn = sqlite3.connect(f"file:{tmp_path / name}?mode=ro", uri=True)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _admin(tmp_path: Path, *args: str) -> str:
    """`python -m server.admin`, with the plugins still installed on its path. No command
    may import one, whether or not it then calls `register`."""
    done = subprocess.run([sys.executable, "-m", "server.admin", *args], cwd=tmp_path,
                          env=_env(tmp_path), capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert "example_plugin was imported" not in done.stderr
    return done.stdout


def _add_user(tmp_path: Path) -> str:
    """Create user 1 on the command line; return the token it prints."""
    out = _admin(tmp_path, "adduser", "--name", "dev1", "--email", "dev1@example.com")
    return out.split("cannot be recovered):\n")[1].split()[0]


def _with_a_note(tmp_path: Path) -> str:
    """User 1, project 1 and one row of the plugin's that references both. Returns the
    user's token."""
    _install(_site(tmp_path), "example", EXAMPLE)
    token = _add_user(tmp_path)
    assert _start(tmp_path).returncode == 0
    conn = sqlite3.connect(tmp_path / "loom.db")
    conn.execute("INSERT INTO projects (canonical_remote, name, created_by, created_at) "
                 "VALUES (?, 'repo', 1, '2026-01-01T00:00:00Z')", (REMOTE,))
    conn.commit()
    conn.close()
    added = _start(tmp_path, "POST /plugin/notes?project_id=1", token=token)
    assert json.loads(added.stdout) == [[200, {"error": None}]], added.stderr
    return token


def _schema(tmp_path: Path, name: str = "loom.db") -> list[tuple]:
    return _query(tmp_path, "SELECT rowid, type, name, tbl_name, rootpage, sql "
                            "FROM sqlite_master ORDER BY rowid", name)


def test_a_plugins_table_exists_after_the_start(tmp_path):
    _install(_site(tmp_path), "example", EXAMPLE)

    started = _start(tmp_path)

    assert started.returncode == 0, started.stderr
    assert "uvicorn.error.loom.plugins server_plugins names=example" in started.stderr
    assert "example_plugin was imported" in started.stderr   # what `_admin` must not find
    assert _query(tmp_path, "SELECT name FROM pragma_table_info('example_notes')") == [
        ("id",), ("user_id",), ("project_id",), ("body",)]


def _serve(tmp_path: Path) -> subprocess.CompletedProcess:
    """The start as production makes it: uvicorn, which exits when the lifespan fails."""
    return subprocess.run([sys.executable, "-m", "uvicorn", "server.app:app", "--port", "0"],
                          cwd=tmp_path, env=_env(tmp_path), capture_output=True, text=True,
                          timeout=60)


def test_a_function_that_raises_stops_the_server_and_names_the_plugin(tmp_path):
    site = _site(tmp_path)
    _install(site, "example", EXAMPLE)
    _install(site, "faulty", """
        from server import db

        def ensure(conn):
            raise ValueError("no room")

        def register(app):
            db.extend_schema(ensure)
    """)

    started = _serve(tmp_path)

    assert started.returncode == 3, started.stderr
    assert "server plugin 'faulty' failed to extend the schema: no room" in started.stderr
    assert "Application startup failed. Exiting." in started.stderr


def test_a_function_that_leaves_a_transaction_open_stops_the_server(tmp_path):
    site = _site(tmp_path)
    _install(site, "example", EXAMPLE)
    _install(site, "open", """
        from server import db

        def ensure(conn):
            conn.execute("BEGIN")
            conn.execute("CREATE TABLE open_notes (id INTEGER PRIMARY KEY)")

        def register(app):
            db.extend_schema(ensure)
    """)

    started = _serve(tmp_path)

    assert started.returncode == 3, started.stderr
    assert ("server plugin 'open' failed to extend the schema: it left a transaction open"
            in started.stderr)
    assert _query(tmp_path, "SELECT name FROM sqlite_master WHERE name = 'open_notes'") == []


def test_a_function_that_leaves_a_write_unfinished_stops_the_server(tmp_path):
    """`sqlite3` reports no open transaction for this write: the statement starts with
    `WITH`, and its `RETURNING` row is still unread. `later` must not commit it."""
    site = _site(tmp_path)
    _install(site, "held", """
        from server import db

        kept = []

        def ensure(conn):
            conn.execute("CREATE TABLE IF NOT EXISTS held_notes (id INTEGER PRIMARY KEY)")
            kept.append(conn.execute(
                "WITH new(id) AS (VALUES (7)) "
                "INSERT INTO held_notes SELECT id FROM new RETURNING id"))
            assert not conn.in_transaction

        def register(app):
            db.extend_schema(ensure)
    """)
    _install(site, "later", """
        import held_plugin
        from server import db

        def ensure(conn):
            conn.execute("BEGIN")
            conn.execute("CREATE TABLE later_notes (id INTEGER PRIMARY KEY)")
            held_plugin.kept.pop().fetchall()
            conn.commit()

        def register(app):
            db.extend_schema(ensure)
    """)

    started = _start(tmp_path)

    assert started.returncode == 1, started.stderr
    assert ("server plugin 'held' failed to extend the schema: it left a write unfinished"
            in started.stderr)
    assert _query(tmp_path, "SELECT id FROM held_notes") == []
    assert _query(tmp_path, "SELECT name FROM sqlite_master WHERE name = 'later_notes'") == []


def test_a_refused_write_holds_no_lock(tmp_path):
    """The plugin still has its cursor, so closing the connection alone would not end it."""
    _install(_site(tmp_path), "held", """
        from server import db

        kept = []

        def ensure(conn):
            conn.execute("CREATE TABLE held_notes (id INTEGER PRIMARY KEY)")
            kept.append(conn.execute(
                "WITH new(id) AS (VALUES (7)) "
                "INSERT INTO held_notes SELECT id FROM new RETURNING id"))

        def register(app):
            db.extend_schema(ensure)
    """)

    assert _run(tmp_path, """
        import os, sqlite3
        from server import app, db

        try:
            db.init_db()
        except RuntimeError as exc:
            refused = str(exc)
        other = sqlite3.connect(os.environ["LOOM_DB"], timeout=0)
        other.execute("INSERT INTO held_notes VALUES (8)")
        other.commit()
        print(json.dumps([refused, other.execute("SELECT id FROM held_notes").fetchall()]))
    """) == ["server plugin 'held' failed to extend the schema: it left a write unfinished",
             [[8]]]


def test_a_function_may_leave_a_read_unfinished(tmp_path):
    _install(_site(tmp_path), "reader", """
        from server import db

        kept = []

        def ensure(conn):
            rows = conn.execute("VALUES (1), (2), (3)")
            kept.append((rows, rows.fetchone()[0]))

        def register(app):
            db.extend_schema(ensure)
    """)

    read = _run(tmp_path, """
        import reader_plugin
        from server import app, db

        conn = db.init_db()
        ((rows, first),) = reader_plugin.kept
        print(json.dumps([first, [row[0] for row in rows], conn.in_transaction]))
    """)

    assert read == [1, [2, 3], False]


def test_a_start_after_a_half_done_function_finishes_it(tmp_path):
    """Nothing undoes the first statement: each one outside a transaction is committed at
    once. The next start finds it there, which is why a function must be idempotent."""
    site = _site(tmp_path)
    source = """
        from server import db

        def ensure(conn):
            conn.execute("CREATE TABLE IF NOT EXISTS half_first (id INTEGER PRIMARY KEY)")
            {then}
            conn.execute("CREATE TABLE IF NOT EXISTS half_second (id INTEGER PRIMARY KEY)")

        def register(app):
            db.extend_schema(ensure)
    """
    tables = "SELECT name FROM sqlite_master WHERE name LIKE 'half%' ORDER BY name"
    _install(site, "half", source.format(then="raise ValueError('midway')"))

    stopped = _start(tmp_path)

    assert stopped.returncode == 1, stopped.stderr
    assert "server plugin 'half' failed to extend the schema: midway" in stopped.stderr
    assert _query(tmp_path, tables) == [("half_first",)]

    (site / "half_plugin.py").write_text(textwrap.dedent(source.format(then="pass  # repaired")))
    repaired = _start(tmp_path)

    assert repaired.returncode == 0, repaired.stderr
    assert _query(tmp_path, tables) == [("half_first",), ("half_second",)]


@pytest.mark.parametrize("pragma, complaint", [
    ("foreign_keys=OFF", "it changed foreign_keys from 1 to 0"),
    ("journal_mode=DELETE", "it changed journal_mode from wal to delete"),
])
def test_a_function_that_changes_a_connection_setting_stops_the_server(
        tmp_path, pragma, complaint):
    """The next plugin would run with the changed setting: `later` could then store a row
    that references no user."""
    site = _site(tmp_path)
    _install(site, "changer", f"""
        from server import db

        def ensure(conn):
            conn.execute("PRAGMA {pragma}")

        def register(app):
            db.extend_schema(ensure)
    """)
    _install(site, "later", """
        from server import db

        def ensure(conn):
            conn.execute("CREATE TABLE later_notes (user_id INTEGER REFERENCES users(id))")

        def register(app):
            db.extend_schema(ensure)
    """)

    started = _start(tmp_path)

    assert started.returncode == 1, started.stderr
    assert (f"server plugin 'changer' failed to extend the schema: {complaint}"
            in started.stderr)
    assert _query(tmp_path, "SELECT name FROM sqlite_master WHERE name = 'later_notes'") == []


def test_a_function_may_change_a_setting_and_put_it_back(tmp_path):
    _install(_site(tmp_path), "careful", """
        from server import db

        def ensure(conn):
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.execute("CREATE TABLE careful_notes (id INTEGER PRIMARY KEY)")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")

        def register(app):
            db.extend_schema(ensure)
    """)

    started = _start(tmp_path)

    assert started.returncode == 0, started.stderr
    assert _query(tmp_path, "SELECT name FROM pragma_table_info('careful_notes')") == [("id",)]


def test_each_function_starts_with_foreign_keys_on_and_the_write_ahead_log(tmp_path):
    site = _site(tmp_path)
    for name in ("alpha", "zeta"):
        _install(site, name, f"""
            from server import db

            def ensure(conn):
                conn.execute("CREATE TABLE {name}_seen AS SELECT * FROM "
                             "pragma_foreign_keys, pragma_journal_mode")

            def register(app):
                db.extend_schema(ensure)
        """)

    started = _start(tmp_path)

    assert started.returncode == 0, started.stderr
    assert _query(tmp_path, "SELECT * FROM alpha_seen") == [(1, "wal")]
    assert _query(tmp_path, "SELECT * FROM zeta_seen") == [(1, "wal")]


def test_an_in_memory_database_gets_the_plugins_table_too(tmp_path):
    """Its journal mode is `memory`, never `wal`, and that is no change."""
    _install(_site(tmp_path), "example", EXAMPLE)

    assert _run(tmp_path, """
        from server import app, db

        conn = db.init_db(":memory:")
        print(json.dumps([
            conn.execute("PRAGMA journal_mode").fetchone()[0],
            conn.execute("SELECT count(*) FROM example_notes").fetchone()[0]]))
    """) == ["memory", 0]


@pytest.mark.parametrize("function", [
    "async def ensure(conn):\n    conn.execute('CREATE TABLE waiting_notes (id INTEGER)')",
    "async def later(conn):\n    pass\n\ndef ensure(conn):\n    return later(conn)",
    "async def ensure(conn):\n    yield conn.execute('CREATE TABLE waiting_notes (id INTEGER)')",
], ids=["async function", "returned awaitable", "async generator"])
def test_an_asynchronous_function_stops_the_server(tmp_path, function):
    """Nothing awaits it, so its body would never run."""
    _install(_site(tmp_path), "waiting", f"""
from server import db

{function}

def register(app):
    db.extend_schema(ensure)
""")

    started = _start(tmp_path)

    assert started.returncode == 1, started.stderr
    assert ("server plugin 'waiting' failed to extend the schema: it is asynchronous, and "
            "nothing awaits it" in started.stderr)
    assert "was never awaited" not in started.stderr


# A schema function's first lines: its table, and a write that `sqlite3` opened no
# transaction for and whose row is unread.
_UNREAD = """conn.execute("CREATE TABLE IF NOT EXISTS held_notes (id INTEGER PRIMARY KEY)")
    {begin}
    cursor = conn.execute("WITH new(id) AS (VALUES (7)) "
                          "INSERT INTO held_notes SELECT id FROM new RETURNING id")"""


def _held(then: str, begin: str = "") -> str:
    return f"""
from server import db

kept = []

async def later(cursor):
    pass

def ensure(conn):
    {_UNREAD.format(begin=begin)}
    {then}

def register(app):
    db.extend_schema(ensure)
"""


@pytest.mark.parametrize("then, complaint", [
    ("return cursor", "it left a write unfinished"),
    ("return [cursor]", "it left a write unfinished"),
    ("return later(cursor)", "it is asynchronous, and nothing awaits it"),
    ("return (row for row in cursor)", "it is a generator, and nothing runs it"),
], ids=["cursor", "list", "coroutine", "generator"])
def test_a_function_that_returns_an_unfinished_write_stops_the_server(
        tmp_path, then, complaint):
    """What the function returns holds the only reference to the cursor. SQLite commits the
    row when the cursor goes, so it must not go before the write is rolled back."""
    _install(_site(tmp_path), "held", _held(then))

    started = _start(tmp_path)

    assert started.returncode == 1, started.stderr
    assert (f"server plugin 'held' failed to extend the schema: {complaint}"
            in started.stderr)
    assert "was never awaited" not in started.stderr
    assert _query(tmp_path, "SELECT id FROM held_notes") == []


@pytest.mark.parametrize("begin", ["", 'conn.execute("BEGIN")'], ids=["implicit", "explicit"])
@pytest.mark.parametrize("then, complaint", [
    ("kept.append(cursor); raise ValueError('midway')", "midway"),
    ("raise ValueError('midway')", "midway"),
], ids=["kept", "in the traceback"])
def test_a_function_that_raises_with_an_unfinished_write_leaves_no_lock_and_no_row(
        tmp_path, then, complaint, begin):
    """Another connection writes while the cursor still exists, then the cursor goes."""
    _install(_site(tmp_path), "held", _held(then, begin))

    assert _run(tmp_path, """
        import os, sqlite3
        import held_plugin
        from server import app, db

        try:
            db.init_db()
        except RuntimeError as exc:
            refused = exc
        other = sqlite3.connect(os.environ["LOOM_DB"], timeout=0)
        try:
            other.execute("INSERT INTO held_notes VALUES (8)")
            other.commit()
            locked = None
        except sqlite3.OperationalError as exc:
            locked = str(exc)
        message = str(refused)
        held_plugin.kept.clear()
        del refused
        rows = [row[0] for row in other.execute("SELECT id FROM held_notes")]
        print(json.dumps([message, locked, rows]))
    """) == [f"server plugin 'held' failed to extend the schema: {complaint}", None, [8]]


@pytest.mark.parametrize("then", [
    "kept.append(cursor); raise SystemExit(25)", "raise SystemExit(25)"],
    ids=["kept", "in the traceback"])
def test_a_function_that_asks_to_exit_leaves_no_row_either(tmp_path, then):
    """The exit request is passed on as it is, so the error does not name the plugin."""
    _install(_site(tmp_path), "held", _held(then))

    started = _serve(tmp_path)

    assert started.returncode == 3, started.stderr
    assert "SystemExit: 25" in started.stderr
    assert _query(tmp_path, "SELECT id FROM held_notes") == []


def test_a_function_that_closes_the_connection_and_raises_keeps_its_own_error(tmp_path):
    _install(_site(tmp_path), "closer", """
        from server import db

        def ensure(conn):
            conn.close()
            raise ValueError("midway")

        def register(app):
            db.extend_schema(ensure)
    """)

    started = _start(tmp_path)

    assert started.returncode == 1, started.stderr
    assert "server plugin 'closer' failed to extend the schema: midway" in started.stderr


def test_a_returned_read_is_let_go_before_the_next_function(tmp_path):
    """An unread `SELECT` would keep `later` from dropping a table."""
    site = _site(tmp_path)
    _install(site, "first", """
        from server import db

        def ensure(conn):
            conn.execute("CREATE TABLE first_notes (id INTEGER PRIMARY KEY)")
            return conn.execute("SELECT name FROM sqlite_master")

        def register(app):
            db.extend_schema(ensure)
    """)
    _install(site, "later", """
        from server import db

        def ensure(conn):
            conn.execute("CREATE TABLE later_old (id INTEGER PRIMARY KEY)")
            conn.execute("DROP TABLE later_old")

        def register(app):
            db.extend_schema(ensure)
    """)

    started = _start(tmp_path)

    assert started.returncode == 0, started.stderr
    assert _query(tmp_path, "SELECT name FROM sqlite_master WHERE name IN "
                            "('first_notes', 'later_old')") == [("first_notes",)]


def test_a_generator_function_stops_the_server_and_is_not_run(tmp_path):
    """Its body would never run. The core does not run it either: a generator may do its
    work in any number of steps."""
    _install(_site(tmp_path), "lazy", """
        from server import db

        def ensure(conn):
            yield conn.execute("CREATE TABLE lazy_notes (id INTEGER PRIMARY KEY)")

        def register(app):
            db.extend_schema(ensure)
    """)

    started = _start(tmp_path)

    assert started.returncode == 1, started.stderr
    assert ("server plugin 'lazy' failed to extend the schema: it is a generator, and "
            "nothing runs it" in started.stderr)
    assert _query(tmp_path, "SELECT name FROM sqlite_master WHERE name = 'lazy_notes'") == []


def test_every_initialisation_in_one_process_extends_its_own_database(tmp_path):
    _install(_site(tmp_path), "example", EXAMPLE)

    assert _run(tmp_path, """
        from server import app, db

        found = []
        for path in ("first.db", "second.db", "first.db"):
            conn = db.init_db(path)
            found.append(conn.execute("SELECT count(*) FROM sqlite_master "
                                      "WHERE name = 'example_notes'").fetchone()[0])
            conn.close()
        print(json.dumps(found))
    """) == [1, 1, 1]


def test_a_second_load_is_refused_once_a_plugin_extends_the_schema(tmp_path):
    """The functions belong to the process, not to an app: a second app, built here after
    the plugin was uninstalled, would get the table of a plugin it does not list."""
    _install(_site(tmp_path), "example", EXAMPLE)

    assert _run(tmp_path, """
        import sys
        from fastapi import FastAPI
        from server import app, db, plugins

        sys.path[:] = [entry for entry in sys.path if not entry.endswith("/site")]
        try:
            loaded = plugins.load(FastAPI())
        except RuntimeError as exc:
            loaded = str(exc)
        conn = db.init_db()
        tables = conn.execute("SELECT count(*) FROM sqlite_master "
                              "WHERE name = 'example_notes'").fetchone()[0]
        print(json.dumps([app.PLUGINS, loaded, tables]))
    """) == [["example"],
             "server plugins were already loaded in this process, and their schema functions "
             "cannot be undone (example): load them for one app in each process", 1]


def test_a_second_load_is_allowed_when_no_plugin_extends_the_schema(tmp_path):
    _install(_site(tmp_path), "plain", "def register(app):\n    pass\n")

    assert _run(tmp_path, """
        from fastapi import FastAPI
        from server import app, db, plugins

        db.init_db().close()
        print(json.dumps([app.PLUGINS, plugins.load(FastAPI())]))
    """) == [["plain"], ["plain"]]


def test_a_call_after_the_schema_was_initialised_raises(tmp_path):
    _install(_site(tmp_path), "late", """
        from server import db

        def register(app):
            @app.get("/plugin/late")
            def late():
                try:
                    db.extend_schema(print)
                except RuntimeError as exc:
                    return {"error": str(exc)}
                return {"error": None}
    """)
    token = _add_user(tmp_path)

    started = _start(tmp_path, "GET /plugin/late", token=token)

    assert started.returncode == 0, started.stderr
    assert json.loads(started.stdout) == [[200, {
        "error": "extend_schema was called after the schema was initialised, so its "
                 "function would never run: call it from register(app)"}]]


def test_a_call_outside_register_stops_the_server_and_names_the_plugin(tmp_path):
    _install(_site(tmp_path), "eager", """
        from server import db

        db.extend_schema(print)

        def register(app):
            pass
    """)

    started = _serve(tmp_path)

    assert started.returncode == 1, started.stderr
    assert ("server plugin 'eager' could not be loaded: extend_schema was called outside "
            "a plugin's register(app)") in started.stderr


def test_a_second_start_changes_nothing_and_the_row_survives(tmp_path):
    token = _with_a_note(tmp_path)
    schema = _schema(tmp_path)
    version = _query(tmp_path, "PRAGMA schema_version")

    again = _start(tmp_path, "GET /plugin/notes", token=token)

    assert again.returncode == 0, again.stderr
    assert json.loads(again.stdout) == [[200, [[1, 1, 1, "kept"]]]]
    assert _schema(tmp_path) == schema
    assert _query(tmp_path, "PRAGMA schema_version") == version


def test_the_foreign_keys_to_users_and_projects_hold(tmp_path):
    token = _with_a_note(tmp_path)

    refused = _start(tmp_path, "POST /plugin/notes?project_id=2",
                     "POST /plugin/notes?project_id=1&user_id=2", token=token)

    assert json.loads(refused.stdout) == [
        [200, {"error": "FOREIGN KEY constraint failed"}],
        [200, {"error": "FOREIGN KEY constraint failed"}]]
    assert _query(tmp_path, "SELECT * FROM example_notes") == [(1, 1, 1, "kept")]


def test_functions_run_in_load_order_after_the_core_with_no_transaction_open(tmp_path):
    """`zeta` is installed first and loads last. Each function writes down what it finds:
    the core's last table, `alpha`'s table, and whether a transaction is open."""
    site = _site(tmp_path)
    for name in ("zeta", "alpha"):
        _install(site, name, f"""
            from server import db

            def ensure(conn):
                in_transaction = conn.in_transaction
                found = [row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN "
                    "('entry_extracts', 'alpha_seen', 'zeta_seen') ORDER BY name")]
                conn.execute("CREATE TABLE {name}_seen (tables TEXT, in_transaction INTEGER)")
                conn.execute("INSERT INTO {name}_seen VALUES (?, ?)",
                             (",".join(found), in_transaction))
                conn.commit()

            def register(app):
                db.extend_schema(ensure)
        """)

    started = _start(tmp_path)

    assert started.returncode == 0, started.stderr
    assert "server_plugins names=alpha,zeta" in started.stderr
    assert _query(tmp_path, "SELECT * FROM alpha_seen") == [("entry_extracts", 0)]
    assert _query(tmp_path, "SELECT * FROM zeta_seen") == [("alpha_seen,entry_extracts", 0)]


def test_a_plugin_adds_only_its_own_objects_to_the_schema(tmp_path):
    """The schema of a server with no plugin is, row for row, the one a server with a
    plugin has before the plugin's own objects."""
    (tmp_path / "with").mkdir()
    (tmp_path / "without").mkdir()
    _install(_site(tmp_path / "with"), "example", EXAMPLE)

    assert _start(tmp_path / "with").returncode == 0
    assert _start(tmp_path / "without").returncode == 0

    core, extended = _schema(tmp_path / "without"), _schema(tmp_path / "with")
    assert "users" in [row[2] for row in core]
    assert extended[:len(core)] == core
    assert [row[1:4] for row in extended[len(core):]] == [
        ("table", "example_notes", "example_notes")]


def test_a_server_without_plugins_has_the_cores_tables_and_no_other(tmp_path):
    started = _start(tmp_path)

    assert started.returncode == 0, started.stderr
    assert "uvicorn.error.loom.plugins server_plugins names=none" in started.stderr
    assert _query(tmp_path, "SELECT name FROM pragma_table_list WHERE schema = 'main' AND "
                            "type IN ('table', 'virtual') AND name NOT LIKE 'sqlite_%' "
                            "ORDER BY name") == [
        ("access_requirement",),
        ("auth_events",), ("device_tokens",), ("enrolment_codes",), ("entries",),
        ("entries_fts",), ("entry_extracts",), ("entry_item_types",), ("entry_items",),
        ("entry_items_fts",), ("entry_links",), ("item_links",), ("project_paths",),
        ("projects",), ("recall_events",), ("recall_feedback",), ("ui_login_codes",),
        ("ui_sessions",), ("users",)]


# Every object of the schema of a server with no plugin, written down from the revision
# before `extend_schema` existed, and `access_requirement` (D27). Names only: a changed
# column, or a changed index or trigger body under the same name, is not seen here.
CORE_OBJECTS = {
    "table": """
        access_requirement auth_events device_tokens enrolment_codes entries entries_fts entries_fts_config
        entries_fts_data entries_fts_docsize entries_fts_idx entry_extracts entry_item_types
        entry_items entry_items_fts entry_items_fts_config entry_items_fts_data
        entry_items_fts_docsize entry_items_fts_idx entry_links item_links project_paths
        projects recall_events recall_feedback ui_login_codes ui_sessions users
    """,
    "index": """
        idx_auth_events_target idx_device_tokens_replaced_by idx_device_tokens_user
        idx_enrolment_codes_issuer idx_entries_project_date idx_entry_item_types_type
        idx_entry_links_to idx_item_links_active idx_item_links_to idx_ui_sessions_device
        sqlite_autoindex_device_tokens_1 sqlite_autoindex_enrolment_codes_1
        sqlite_autoindex_entries_1 sqlite_autoindex_entry_item_types_1
        sqlite_autoindex_entry_items_1 sqlite_autoindex_entry_links_1
        sqlite_autoindex_project_paths_1 sqlite_autoindex_projects_1
        sqlite_autoindex_recall_feedback_1 sqlite_autoindex_ui_login_codes_1
        sqlite_autoindex_ui_sessions_1 sqlite_autoindex_users_1
    """,
    "trigger": """
        entries_ai_fts entry_items_ai_fts
    """,
}


def test_a_server_without_plugins_has_the_cores_indexes_and_triggers_and_no_other(tmp_path):
    assert _start(tmp_path).returncode == 0

    assert _query(tmp_path, "SELECT type, name FROM sqlite_master ORDER BY type, name") == [
        (kind, name) for kind in sorted(CORE_OBJECTS)
        for name in sorted(CORE_OBJECTS[kind].split())]


def test_admin_commands_load_no_plugin(tmp_path):
    _install(_site(tmp_path), "example", EXAMPLE)

    _add_user(tmp_path)

    assert _query(tmp_path, "SELECT name FROM sqlite_master WHERE name LIKE 'example%'") == []


def test_admin_commands_work_on_a_database_with_a_plugins_table(tmp_path):
    """Every kind of write `server.admin` makes, on the rows the plugin's row references:
    the purge also rewrites the whole file (D22)."""
    _with_a_note(tmp_path)
    objects = sorted(map(str, (row[1:4] + row[5:] for row in _schema(tmp_path))))

    assert "dev1@example.com" in _admin(tmp_path, "listusers")
    _admin(tmp_path, "adduser", "--name", "dev2", "--email", "dev2@example.com")
    _admin(tmp_path, "promote", "--email", "dev2@example.com")
    _admin(tmp_path, "invite", "--email", "dev3@example.com", "--name", "dev3")
    _admin(tmp_path, "deactivate", "--email", "dev1@example.com")
    assert "Rewrote the database file" in _admin(
        tmp_path, "extracts", "--remote", REMOTE, "off", "--purge")

    assert _query(tmp_path, "SELECT * FROM example_notes") == [(1, 1, 1, "kept")]
    assert _query(tmp_path, "SELECT id, email FROM users ORDER BY id") == [
        (1, "dev1@example.com"), (2, "dev2@example.com"), (3, "dev3@example.com")]
    assert _query(tmp_path, "SELECT id, canonical_remote FROM projects") == [(1, REMOTE)]
    assert _query(tmp_path, "PRAGMA foreign_key_check") == []
    # The rewrite moves pages and rows of the schema table; no object may change.
    assert sorted(map(str, (row[1:4] + row[5:] for row in _schema(tmp_path)))) == objects


def test_a_backup_carries_the_plugins_table_and_its_rows(tmp_path):
    _with_a_note(tmp_path)
    backups = tmp_path / "backups"

    done = subprocess.run(
        ["bash", str(REPO_ROOT / "server" / "backup.sh")],
        env=_env(tmp_path, LOOM_BACKUP_DIR=str(backups), LOOM_SERVER_PY=sys.executable),
        capture_output=True, text=True, timeout=60)

    assert done.returncode == 0, done.stderr
    assert "integrity_check ok" in done.stdout
    (copy,) = backups.glob("loom-*.db")
    copy = str(copy.relative_to(tmp_path))
    assert _query(tmp_path, "SELECT * FROM example_notes", copy) == [(1, 1, 1, "kept")]
    assert [_query(tmp_path, f"SELECT count(*) FROM {table}", copy)
            for table in ("users", "projects", "entries")] == [[(1,)], [(1,)], [(0,)]]
    assert _query(tmp_path, "PRAGMA foreign_key_check", copy) == []
