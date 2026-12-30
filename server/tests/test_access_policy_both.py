"""D27 on both stores — an installed policy, next to a plugin's own tables (D26), on SQLite
and on PostgreSQL (D28).

Each behaviour is one test with a SQLite leg and a PostgreSQL leg, over HTTP to an
application that a fresh interpreter started. Expected values are literals, never the other
store's answer. `test_access_policy.py` holds the cases that one store is enough for; its
corpus and its plugin sources are used here.
"""
import json
import os
import re
import subprocess
import sys
import textwrap
from contextlib import closing
from itertools import count
from urllib.parse import urlsplit, urlunsplit

import pytest
from test_access_policy import (ASK, BLUE, CONFIRMATION, CORPUS, EXAMPLE, NONE,
                                NOT_AVAILABLE, ONE_OF_EACH, RED, _entry, _hits, _policy)
from test_plugins import REPO_ROOT, _install

from server import access, db, storage
from server.tests.pg_support import Secret, postgres

_NUMBERS = count(1)
FAULT = (500, {"error": "internal_error",
               "detail": "The server could not complete the request."})


@pytest.fixture(scope="module")
def cluster():
    with postgres() as url:
        yield url


class Store:
    """One database, selected in this process and in the ones it starts."""

    def __init__(self, root, name: str, value: str):
        self.root, self.selected = root, {name: value}
        self.postgresql = name == storage.URL_ENV
        (root / "site").mkdir()

    def install(self, source: str, name: str = "example") -> None:
        _install(self.root / "site", name, source)

    def write(self, sql: str) -> None:
        """Run statements written for SQLite, each one ended by `;` and a new line."""
        with closing(db.init_db()) as conn:
            storage.begin_write(conn)
            for statement in filter(str.strip, re.split(r";\s*(?:\n|$)", sql)):
                if self.postgresql:    # the ids are given, and a blob is spelled otherwise
                    statement = statement.replace(") VALUES", ") OVERRIDING SYSTEM VALUE VALUES")
                    statement = re.sub(r"\bx('[0-9a-f]+')", r"decode(\1, 'hex')", statement)
                conn.execute(statement)
            if self.postgresql:        # and the next id follows them, as on SQLite
                for table in ("users", "projects", "entries", "entry_items", "item_links",
                              "project_paths"):
                    conn.execute(f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), "
                                 f"(SELECT coalesce(max(id), 0) + 1 FROM {table}), false)")
            conn.commit()

    def query(self, sql: str) -> list[tuple]:
        with closing(db.connect()) as conn:
            return [tuple(row) for row in conn.execute(sql).fetchall()]

    def count(self, table: str) -> int:
        return self.query(f"SELECT count(*) FROM {table}")[0][0]

    def python(self, *args: str, stdin: str = "", **more: str) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items() if not k.startswith("LOOM_")}
        env |= {"PYTHONPATH": os.pathsep.join([str(self.root / "site"), str(REPO_ROOT)]),
                **self.selected, **more}
        return subprocess.run([sys.executable, *args], cwd=self.root, env=env, input=stdin,
                              capture_output=True, text=True, timeout=60)

    def run(self, *requests: tuple) -> subprocess.CompletedProcess:
        return self.python("-c", ASK, stdin=json.dumps(
            [[*request, None][:4] for request in requests]))

    def ask(self, *requests: tuple) -> list[tuple]:
        """One start of the server; the (status, body) of each request, in order."""
        done = self.run(*requests)
        assert done.returncode == 0, done.stderr
        return [(status, body) for status, _, body in json.loads(done.stdout)]

    def admin(self, *args: str) -> str:
        done = self.python("-m", "server.admin", *args)
        assert done.returncode == 0, done.stderr
        return done.stdout


@pytest.fixture(params=["sqlite", "postgresql"])
def store(request, tmp_path, monkeypatch):
    for name in (storage.BACKEND_ENV, storage.URL_ENV, storage.FILE_ENV):
        monkeypatch.delenv(name, raising=False)
    if request.param == "sqlite":
        name, value = storage.FILE_ENV, str(tmp_path / "loom.db")
    else:
        import psycopg

        cluster = request.getfixturevalue("cluster")
        database = f"policy{next(_NUMBERS)}"
        with psycopg.connect(cluster, autocommit=True) as conn:
            conn.execute(f"CREATE DATABASE {database} TEMPLATE template0 LOCALE 'en_US.utf8'")
        name = storage.URL_ENV
        value = Secret(urlunsplit(urlsplit(cluster)._replace(path=f"/{database}")))
    monkeypatch.setenv(name, value)
    return Store(tmp_path, name, value)


@pytest.fixture
def server(store):
    """A database with the corpus, and the plugin of `EXAMPLE`: dev1 reaches project 1, dev2
    project 2 and dev3 none."""
    store.install(EXAMPLE)
    store.write(CORPUS)
    return store


# --------------------------------------------------------------------------- #
# Reads, writes, pages and search under a policy                               #
# --------------------------------------------------------------------------- #
def test_each_user_lists_and_finds_the_projects_of_the_policy(server):
    answers = server.ask(*[(user, "GET", "/api/projects") for user in ("dev1", "dev2", "dev3")],
                         ("dev1", "GET", f"/api/projects?remote={RED}"),
                         ("dev1", "GET", f"/api/projects?remote={BLUE}"),
                         ("dev1", "GET", f"/api/projects?remote={NONE}"),
                         ("dev1", "GET", "/plugin/entries"), ("dev3", "GET", "/plugin/entries"))

    assert [[project["id"] for project in body["projects"]] for _, body in answers[:3]] == [
        [1], [2], []]
    assert (answers[3][0], answers[3][1]["project"]["id"]) == (200, 1)
    hidden, missing = answers[4:6]
    assert hidden[0] == missing[0] == 404
    assert hidden[1]["detail"].replace(BLUE, NONE) == missing[1]["detail"]
    assert [body for _, body in answers[6:]] == [[2, 1], []]


def test_every_project_route_accepts_its_request_when_the_policy_gives_everything(store):
    store.install(_policy())
    store.write(CORPUS)

    statuses = [status for status, _ in store.ask(*ONE_OF_EACH)]
    assert statuses.pop(CONFIRMATION) == 412
    assert set(statuses) == {200, 201}


def test_a_policy_that_raises_is_a_500_on_every_project_route_and_writes_nothing(store):
    store.install(_policy(answer="1 / 0"))
    store.write(CORPUS)

    *failed, health = store.ask(*ONE_OF_EACH, ("dev1", "GET", "/api/health"))

    assert failed == 18 * [FAULT]
    assert health[0] == 200
    assert [store.count(table) for table in ("projects", "entries", "item_links")] == [2, 4, 2]


WRITES_TO_BLUE = [
    ("dev1", "POST", "/api/entries", _entry(BLUE, "new")),
    ("dev1", "POST", "/api/links", {"from_entry": 4, "to_entry": 3, "kind": "duplicates"}),
    ("dev1", "POST", "/api/item-links/2/revoke", {"reason": "wrong"}),
    ("dev1", "POST", "/api/item-links", {"from": "4.1", "to": "3.1", "kind": "duplicates"}),
    ("dev1", "POST", "/api/feedback", {"project_id": 2, "item": "3.1", "verdict": "useful",
                                       "note": "n"}),
]


def test_a_user_writes_to_the_project_in_scope_and_to_no_other(server):
    own = [("dev2", *request[1:]) for request in WRITES_TO_BLUE]
    tables = ("entries", "entry_links", "item_links", "recall_feedback")

    refused = server.ask(*WRITES_TO_BLUE, ("dev1", "GET", "/api/entries/3/extract"))
    assert [status for status, _ in refused] == [404] * 6
    assert [server.count(table) for table in tables] == [4, 0, 2, 3]
    assert server.query("SELECT count(*) FROM item_links WHERE revoked_at IS NOT NULL") == [(0,)]

    allowed = server.ask(*own, ("dev2", "GET", "/api/entries/3/extract"),
                         ("dev2", "GET", "/api/projects/2/entries"))
    assert [status for status, _ in allowed] == [201, 201, 200, 201, 201, 200, 200]
    assert [server.count(table) for table in tables] == [5, 1, 3, 4]
    assert [entry["id"] for entry in allowed[-1][1]["entries"]] == [5, 4, 3]


def test_the_totals_count_the_projects_in_scope(server):
    red, blue, none = (body for _, body in server.ask(
        *[(user, "GET", "/api/stats") for user in ("dev1", "dev2", "dev3")]))

    assert [(body["recalls"], body["feedback"]) for body in (red, blue, none)] == [
        ({"skill": 2, "cli": 0}, {"useful": 1, "not_applicable": 0, "stale": 1}),
        ({"skill": 0, "cli": 1}, {"useful": 1, "not_applicable": 0, "stale": 0}),
        ({"skill": 0, "cli": 0}, {"useful": 0, "not_applicable": 0, "stale": 0})]


def test_a_page_is_cut_after_the_scope_and_a_hidden_project_adds_nothing_to_it(server):
    pages = server.ask(*[
        (user, "GET", f"/api/projects/{project}/entries?{query}")
        for user, project, query in [
            ("dev1", 1, "limit=1"), ("dev1", 1, "limit=2"), ("dev1", 2, "limit=1"),
            ("dev1", 1, "q=webhook+OR+queue&limit=1"), ("dev1", 1, "q=webhook+OR+queue&limit=2"),
            ("dev1", 1, "q=proxy"), ("dev1", 2, "q=proxy"), ("dev2", 2, "q=proxy&limit=1")]])

    assert [status for status, _ in pages] == [200, 200, 404, 200, 200, 200, 404, 200]
    assert [([entry["id"] for entry in body["entries"]], body["has_more"])
            for status, body in pages if status == 200] == [
        ([2], True), ([2, 1], False), ([2], True), ([2, 1], False), ([], False), ([4], True)]


def test_rank_is_the_position_whatever_other_projects_hold(server):
    search = [("dev1", "GET", f"/api/projects/1/entries?q={q}") for q in (
        "webhook", "webhook+OR+queue+OR+deadline", "webhook+queue+deadline&fallback=any_term")]
    before = server.ask(*search)
    server.write("".join(
        "INSERT INTO entries (id, project_id, user_id, session_id, content_md, content_hash, "
        f"created_at) VALUES ({n}, 2, 2, 's{n}', 'webhook', 'h{n}', '2026-02-05T00:00:00Z');\n"
        for n in range(10, 20)))
    after = server.ask(*search)

    assert before[0] == after[0]
    for one, strict, loose in (before, after):
        assert _hits((one[0], None, one[1])) == [(1, -1.0)]
        assert _hits((strict[0], None, strict[1])) == [(2, -1.0), (1, -0.5)]
        assert _hits((loose[0], None, loose[1])) == [(2, -1.0), (1, -0.5)]


def test_rank_is_not_the_position_while_every_project_is_in_scope(store):
    """Entries 3 and 4 match alike, so their ranks are equal, as two positions never are."""
    store.install(_policy())
    store.write(CORPUS)

    [(status, body)] = store.ask(("dev2", "GET", "/api/projects/2/entries?q=proxy"))

    ranks = [rank for _, rank in _hits((status, None, body))]
    assert len(ranks) == 2 and ranks[0] == ranks[1] < 0


# --------------------------------------------------------------------------- #
# A remote or a path that a hidden project has                                 #
# --------------------------------------------------------------------------- #
PATH = {"path": "/src/notes", "hostname": "laptop"}


def test_a_hidden_remote_or_path_is_not_available_and_nothing_is_created(server):
    server.write("""
        INSERT INTO projects (id, name, created_by, created_at) VALUES
          (3, 'notes', 1, '2026-01-03T00:00:00Z');
        INSERT INTO project_paths (project_id, user_id, path, hostname, created_at) VALUES
          (3, 1, '/src/notes', 'laptop', '2026-01-03T00:00:00Z');
    """)

    answers = server.ask(("dev1", "POST", "/api/projects", {"remote_url": BLUE}),
                         ("dev1", "POST", "/api/projects", PATH),
                         ("dev1", "POST", "/api/projects", {"remote_url": RED}),
                         ("dev1", "POST", "/api/projects", {"remote_url": NONE}))

    assert answers[:2] == [(422, NOT_AVAILABLE)] * 2
    assert (answers[2][0], answers[2][1]["project"]["id"]) == (409, 1)
    assert answers[3][0] == 201
    assert server.query("SELECT canonical_remote FROM projects WHERE canonical_remote IS NOT "
                        "NULL ORDER BY id") == [(RED,), (BLUE,), (NONE,)]
    assert (server.count("projects"), server.count("project_paths")) == (4, 1)


# The same unique key, violated by a value that the request did not send.
STORES_ANOTHER = {
    "projects": "INSERT INTO projects (canonical_remote, name, created_at) "
                f"VALUES ('{BLUE}', 'x', 't')",
    "project_paths": "INSERT INTO project_paths (project_id, user_id, path, hostname, "
                     "created_at) VALUES (1, 1, '/src/taken', 'laptop', 't')",
}


@pytest.mark.parametrize("table, body", [
    ("projects", {"remote_url": NONE}), ("project_paths", PATH)], ids=["remote", "path"])
def test_the_same_key_violated_by_another_value_is_a_500(server, table, body):
    server.write("INSERT INTO project_paths (project_id, user_id, path, hostname, created_at) "
                 "VALUES (2, 1, '/src/taken', 'laptop', '2026-01-03T00:00:00Z');")
    write = STORES_ANOTHER[table]
    with closing(db.connect()) as conn:
        storage.begin_write(conn)
        if server.postgresql:
            conn.execute("CREATE FUNCTION another() RETURNS trigger LANGUAGE plpgsql AS "
                         f"$$ BEGIN {write}; RETURN NEW; END $$")
            conn.execute(f"CREATE TRIGGER another BEFORE INSERT ON {table} FOR EACH ROW "
                         "WHEN (pg_trigger_depth() = 0) EXECUTE FUNCTION another()")
        else:
            conn.execute(f"CREATE TRIGGER another BEFORE INSERT ON {table} BEGIN {write}; END")
        conn.commit()

    assert server.ask(("dev1", "POST", "/api/projects", body)) == [FAULT]
    assert (server.count("projects"), server.count("project_paths")) == (2, 1)


# --------------------------------------------------------------------------- #
# One decision, one state of the rules, next to the plugin's own table         #
# --------------------------------------------------------------------------- #
# The rules are in the plugin's table, and a decision reads them with two queries for each
# action: what is granted, less what is blocked. After the read that `CHANGE_AFTER` names,
# another connection commits, once, the rules of the state `next`.
RULES = """
from contextlib import closing
from fastapi import Request
from server import access, db, storage

CHANGE_AFTER = {change_after!r}

def ensure(conn):
    storage.begin_write(conn)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS example_rules (state TEXT, action TEXT, "
                     "kind TEXT, project_id BIGINT REFERENCES projects(id))")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise

class Example:
    name, version = "example", 1

    def read(self, conn, action, kind):
        found = {{row[0] for row in conn.execute(
            "SELECT project_id FROM example_rules WHERE state = 'now' AND action = ? "
            "AND kind = ?", (action, kind))}}
        if (action, kind) == CHANGE_AFTER:
            with closing(db.connect()) as other:
                storage.begin_write(other)
                if other.execute("SELECT 1 FROM example_rules WHERE state = 'next'").fetchone():
                    other.execute("DELETE FROM example_rules WHERE state = 'now'")
                    other.execute("UPDATE example_rules SET state = 'now'")
                other.commit()
        return found

    def scope(self, conn, user_id, action):
        return access.only(self.read(conn, action, "grant") - self.read(conn, action, "block"))

def register(app):
    {order}

    @app.get("/plugin/rules")
    def rules():
        with closing(db.connect()) as conn:
            return sorted([*row] for row in conn.execute("SELECT * FROM example_rules"))

    @app.post("/plugin/limit")
    def limit(request: Request, commit: bool):
        with closing(db.connect()) as conn:
            storage.begin_write(conn)
            conn.execute("INSERT INTO example_rules VALUES ('now', 'see', 'grant', 1)")
            access.require(conn, "example", 1)
            (conn.commit if commit else conn.rollback)()
        return {{}}
"""
TABLES_FIRST = "db.extend_schema(ensure); access.use(Example())"
POLICY_FIRST = "access.use(Example()); db.extend_schema(ensure)"


def _rules(store: Store, change_after: tuple = (), now: tuple = (), after: tuple = (),
           order: str = TABLES_FIRST) -> None:
    """Install `RULES`, start once so that the plugin makes its table, and fill it. The last
    row of `after` makes the change visible whatever its rules are."""
    store.install(RULES.format(change_after=change_after, order=order))
    store.write(CORPUS)
    store.ask()
    with closing(db.connect()) as conn:
        storage.begin_write(conn)
        conn.executemany("INSERT INTO example_rules VALUES (?, ?, ?, ?)",
                         [("now", *rule) for rule in now]
                         + [("next", *rule) for rule in [*after, ("changed", "grant", 2)]])
        conn.commit()


CHANGED = ["now", "changed", "grant", 2]
LIST_1 = ("dev1", "GET", "/api/projects/1/entries")
UPLOAD_1 = ("dev1", "POST", "/api/entries", _entry(RED, "new"))
SHOW = ("dev1", "GET", "/plugin/rules")


@pytest.mark.parametrize("action, request_", [
    ("read", LIST_1), ("write", UPLOAD_1),
    ("read_extract", ("dev1", "GET", "/api/entries/1/extract"))], ids=["read", "write", "extract"])
def test_a_change_between_two_actions_opens_nothing_that_both_states_deny(
        store, action, request_):
    """Before it the user sees project 1 and may not act on it; after it, the reverse."""
    _rules(store, ("see", "block"), now=[("see", "grant", 1)], after=[(action, "grant", 1)])

    before, during, changed, after = store.ask(SHOW, request_, SHOW, request_)

    assert CHANGED not in before[1] and CHANGED in changed[1]
    assert (during[0], after[0]) == (404, 404)
    assert store.count("entries") == 4


def test_a_change_between_two_queries_of_one_answer_opens_nothing_either(store):
    """Project 1 is granted and blocked before the change, and neither after it."""
    _rules(store, ("see", "grant"), now=[("see", "grant", 1), ("see", "block", 1)])

    before, during, changed, after = store.ask(
        SHOW, ("dev1", "GET", "/api/projects"), SHOW, ("dev1", "GET", "/api/projects"))

    assert CHANGED not in before[1] and CHANGED in changed[1]
    assert during == after == (200, {"projects": []})


def test_a_request_is_judged_by_the_rules_it_began_with_and_the_next_by_the_new_ones(store):
    """The upload also shows that the decision left no transaction open that cannot write."""
    _rules(store, ("see", "block"),
           now=[(action, "grant", 1) for action in ("see", "read", "write")])

    during, changed, after = store.ask(UPLOAD_1, SHOW, UPLOAD_1)

    assert CHANGED in changed[1]
    assert (during[0], after[0]) == (201, 404)
    assert store.count("entries") == 5


# A route that asks for a scope on a connection of its own, as a plugin's route may.
CALLER = """
from contextlib import closing
from fastapi import Request
from server import access, db, storage

NOTE = "INSERT INTO recall_events (user_id, project_id, source, result_count, created_at) " \\
       "VALUES (1, 1, 'cli', 0, '{day}')"

class Example:
    name, version = "example", 1

    def scope(self, conn, user_id, action):
        {body}

def register(app):
    access.use(Example())

    def ask(conn, request):
        try:
            return sorted(access.scope(conn, request, access.READ).project_ids)
        except RuntimeError:
            return "failed"

    @app.get("/plugin/inside")
    def inside(request: Request, commit: bool):
        "The scope is asked for inside a transaction that holds a write."
        with closing(db.connect()) as conn:
            conn.execute(NOTE.format(day="2026-04-01"))
            told = [ask(conn, request), conn.in_transaction]
            conn.execute(NOTE.format(day="2026-04-02"))
            (conn.commit if commit else conn.rollback)()
            return told

    @app.get("/plugin/outside")
    def outside(request: Request):
        "Then another connection commits, and this one writes."
        with closing(db.connect()) as conn, closing(db.connect()) as other:
            told = [ask(conn, request), conn.in_transaction]
            for each in (other, conn):
                each.execute(NOTE.format(day="2026-04-02"))
                each.commit()
            return told
"""
NOTES = "SELECT created_at FROM recall_events WHERE created_at > '2026-04' ORDER BY created_at"
READS = "return access.only(row[0] for row in conn.execute('SELECT id FROM projects'))"
RAISES = "conn.execute('SELECT id FROM projects').fetchall(); raise ValueError('no rules')"
BAD_SQL = "conn.execute('SELECT nothing FROM nowhere')"
WRITES = "conn.execute(NOTE.format(day='2026-04-03')); return access.only({1})"
COMMITS = "conn.commit(); return access.EVERYTHING"
REPLACES = "conn.rollback(); conn.execute('BEGIN'); return access.EVERYTHING"


@pytest.mark.parametrize("body, answer", [
    (READS, [1, 2]), (RAISES, "failed"), (BAD_SQL, "failed"), (WRITES, [1])],
    ids=["reads", "raises", "bad SQL", "writes"])
@pytest.mark.parametrize("commit, stored", [("true", ["2026-04-01", "2026-04-02"]),
                                            ("false", [])])
def test_a_transaction_that_was_open_stays_the_callers(store, body, answer, commit, stored):
    """It is neither ended nor replaced nor left failed: the caller writes in it afterwards,
    and it holds what the caller wrote and no more."""
    store.install(CALLER.replace("{body}", body))
    store.write(CORPUS)

    assert store.ask(("dev1", "GET", f"/plugin/inside?commit={commit}")) == [
        (200, [answer, True])]
    assert store.query(NOTES) == [(day,) for day in stored]


@pytest.mark.parametrize("body, answer", [
    (READS, [1, 2]), (RAISES, "failed"), (BAD_SQL, "failed"), (COMMITS, "failed"),
    (REPLACES, "failed")], ids=["reads", "raises", "bad SQL", "commits", "replaces"])
def test_a_decision_leaves_no_transaction_open_and_a_later_write_succeeds(store, body, answer):
    store.install(CALLER.replace("{body}", body))
    store.write(CORPUS)

    assert store.ask(("dev1", "GET", "/plugin/outside")) == [(200, [answer, False])]
    assert store.query(NOTES) == [("2026-04-02",)] * 2


def test_a_policy_cannot_keep_a_write_of_its_decision(store):
    """On SQLite the write is undone and the answer stands. PostgreSQL refuses it, because
    the decision's transaction there is a read-only one."""
    store.install(CALLER.replace("{body}", WRITES))
    store.write(CORPUS)

    [(status, told)] = store.ask(("dev1", "GET", "/plugin/outside"))

    assert (status, told) == (200, ["failed" if store.postgresql else [1], False])
    assert store.query(NOTES) == [("2026-04-02",)] * 2


# --------------------------------------------------------------------------- #
# The record in the database, and the start                                    #
# --------------------------------------------------------------------------- #
MARKER = "SELECT id, policy, min_version FROM access_requirement"


def _require(*calls: tuple[str, int]) -> None:
    with closing(db.connect()) as conn:
        for name, version in calls:
            storage.begin_write(conn)
            access.require(conn, name, version)
            conn.commit()


def test_the_record_is_kept_raised_and_never_lowered_or_replaced(store):
    store.write(CORPUS)
    with closing(db.connect()) as conn, pytest.raises(RuntimeError, match="transaction"):
        access.require(conn, "example", 1)
    assert store.query(MARKER) == []

    _require(("example", 2), ("example", 1))
    assert store.query(MARKER) == [(1, "example", 2)]
    _require(("example", 3))
    with pytest.raises(RuntimeError, match="requires the access policy 'example'.*'other'"):
        _require(("other", 9))
    assert store.query(MARKER) == [(1, "example", 3)]
    [(since,)] = store.query("SELECT set_at FROM access_requirement")
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", since)


@pytest.mark.parametrize("plugin, in_use", [
    (None, "none"), (_policy("other", 1), "'other', version 1"),
    (_policy("example", 1), "'example', version 1"), (_policy("example", 2), None),
    (_policy("example", 3), None)], ids=["no plugin", "another", "older", "same", "newer"])
def test_a_marked_database_starts_only_with_its_policy(store, plugin, in_use):
    if plugin is not None:
        store.install(plugin)
    store.write(CORPUS)
    _require(("example", 2))

    started = store.run(("dev1", "GET", "/api/health"))

    assert (started.returncode == 0) == (in_use is None), started.stderr
    if in_use is not None:
        assert ("this database requires the access policy 'example', version 2 or later; the "
                f"policy in use is {in_use}") in started.stderr


def test_the_admin_command_prints_the_record_and_clears_it(store):
    store.write(CORPUS)
    none = "No access policy is required to start a server on this database.\n"
    assert store.admin("access-requirement") == none

    _require(("example", 2))
    [(since,)] = store.query("SELECT set_at FROM access_requirement")
    line = ("A server starts on this database only with the access policy 'example', "
            f"version 2 or later (since {since}).\n")
    assert store.admin("access-requirement") == line
    assert "dev1@example.test" in store.admin("listusers")
    assert store.run().returncode != 0

    assert store.admin("access-requirement", "--clear") == (
        line + "Without that policy, every user of this server will read every project.\n"
               "Requirement removed: a server without the policy starts on this database.\n")
    assert store.admin("access-requirement") == none
    assert store.run().returncode == 0


@pytest.mark.parametrize("order", [TABLES_FIRST, POLICY_FIRST], ids=["tables first",
                                                                     "policy first"])
def test_a_rule_and_the_record_are_stored_together_and_outlive_a_restart(store, order):
    """One plugin keeps the table and gives the policy that reads it, whichever it hands over
    first. The rule and the record are in one transaction, on one connection."""
    _rules(store, order=order)

    dropped = store.ask(("dev1", "POST", "/plugin/limit?commit=false"),
                        ("dev1", "GET", "/api/projects"))
    assert [status for status, _ in dropped] == [200, 200]
    assert dropped[1][1] == {"projects": []}
    assert store.query(MARKER) == []

    store.ask(("dev1", "POST", "/plugin/limit?commit=true"))
    [(status, listing)] = store.ask(("dev1", "GET", "/api/projects"))    # another start
    assert (status, [project["id"] for project in listing["projects"]]) == (200, [1])
    assert store.query(MARKER) == [(1, "example", 1)]


@pytest.mark.parametrize("store", ["postgresql"], indirect=True)
def test_a_database_from_before_the_record_gains_it_and_keeps_its_rows(store, monkeypatch):
    """A step of `pg_schema.MIGRATIONS`. `test_an_older_sqlite_database_gains_the_record` is
    its SQLite twin, where the table is made by an idempotent step."""
    from server import pg_schema

    with monkeypatch.context() as before:
        before.setattr(pg_schema, "MIGRATIONS", pg_schema.MIGRATIONS[:1])
        store.write(CORPUS)
    assert store.query("SELECT version FROM loom_schema") == [(1,)]
    assert store.query("SELECT to_regclass('access_requirement')::text") == [(None,)]

    assert store.run().returncode == 0

    assert store.query("SELECT version, text_format FROM loom_schema") == [(2, 1)]
    assert store.query(MARKER) == []
    assert [store.count(table) for table in ("users", "projects", "entries")] == [3, 2, 4]


@pytest.mark.parametrize("store", ["sqlite"], indirect=True)
def test_an_older_sqlite_database_gains_the_record(store):
    store.write(CORPUS + "DROP TABLE access_requirement;\n")

    for _ in range(2):
        assert store.run().returncode == 0

    assert store.query(MARKER) == []
    assert [store.count(table) for table in ("users", "projects", "entries")] == [3, 2, 4]


# --------------------------------------------------------------------------- #
# A second import, or a reload, of the application                             #
# --------------------------------------------------------------------------- #
# Starts the application, leaves a trace in all that the module keeps for it, and imports
# `server.app` again in the way `how` names. Prints what happened, whether each thing the
# first application uses is still the same one, and what it lists for dev1.
AGAIN = textwrap.dedent("""
    import importlib, json, logging, sys
    from fastapi.testclient import TestClient
    import server.app as module

    NAMES = ("app", "AUTH_FAILURES", "HEALTH_REQUESTS", "CLIENT_IP_SOURCE", "PLUGINS",
             "SECURITY_LOG", "STARTUP_LOG", "PLUGINS_LOG", "STORAGE_LOG")

    def listed():
        answer = client.get("/api/projects", headers={"Authorization": "Bearer token-of-dev1"})
        return [project["id"] for project in answer.json()["projects"]]

    with TestClient(module.app) as client:
        for logger in NAMES[5:]:
            getattr(module, logger).setLevel(logging.ERROR)
        for _ in range(10):
            client.get("/api/projects", headers={"Fly-Client-IP": "203.0.113.9"})
        kept = [getattr(module, name) for name in NAMES]
        try:
            if sys.argv[1] == "reload":
                importlib.reload(module)
            else:
                del sys.modules["server.app"]
                importlib.import_module("server.app")
            said = None
        except RuntimeError as exc:
            said = str(exc)
        same = all(getattr(module, name) is one for name, one in zip(NAMES, kept))
        levels = {getattr(module, name).level for name in NAMES[5:]}
        limited = client.get("/api/projects", headers={"Fly-Client-IP": "203.0.113.9"})
        print(json.dumps([said, same, sorted(levels), limited.status_code, listed()]))
""")
TABLES_ONLY = RULES.format(change_after=(), order="db.extend_schema(ensure)")
POLICY_IN_USE = ("server plugins cannot be loaded again in this process: access policy "
                 "'example' of plugin 'example' is in use")
TABLES_IN_USE = ("server plugins were already loaded in this process, and their schema "
                 "functions cannot be undone (example): load them for one app in each process")


@pytest.mark.parametrize("how", ["reload", "import"])
@pytest.mark.parametrize("plugin, said, listed", [
    (EXAMPLE, POLICY_IN_USE, [1]), (TABLES_ONLY, TABLES_IN_USE, [1, 2])],
    ids=["policy", "tables"])
def test_a_refused_second_import_changes_nothing_of_the_first_application(
        store, how, plugin, said, listed):
    """The refusal comes before the module replaces its application or its limiters, or sets
    the level of a logger, which the whole process shares."""
    store.install(plugin)
    store.write(CORPUS)

    done = store.python("-c", AGAIN, how, LOOM_CLIENT_IP_SOURCE="fly-client-ip",
                        FLY_APP_NAME="loom-test")

    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == [said, True, [40], 429, listed]


def test_the_application_is_reloaded_as_before_when_no_plugin_keeps_state(store):
    store.install("def register(app):\n    pass\n")
    store.write(CORPUS)

    done = store.python("-c", AGAIN, "reload", LOOM_CLIENT_IP_SOURCE="fly-client-ip",
                        FLY_APP_NAME="loom-test")

    assert done.returncode == 0, done.stderr
    said, same, *_ = json.loads(done.stdout)
    assert (said, same) == (None, False)
