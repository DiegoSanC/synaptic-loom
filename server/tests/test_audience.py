"""D27, the optional audience of a project — on SQLite and on PostgreSQL (D28).

A synthetic policy, installed as a plugin, keeps protected projects and confirmations in
tables of its own. Every request goes over HTTP to an application that a fresh interpreter
started. Expected values are literals.

dev1 sees projects 1, 2 and 3 and writes to 1 and 3; dev2 sees and writes to 1, and may not
curate it; dev3 reaches none. Projects 1 and 2 are protected, project 3 is not.
"""
from contextlib import closing

import pytest
from test_access_policy import BLUE, CORPUS, DIGEST, NONE, RED, _entry, _policy
from test_access_policy_both import FAULT, cluster, store  # noqa: F401  (fixtures)

from server import access, db, storage

GREEN = "github.com/acme/green"
KEYS = {"id", "canonical_remote", "name", "created_by", "created_at", "store_extracts"}

# `POST /plugin/fault` replaces the answer of a method: its expression sees `right`, the
# correct answer, which has been computed (and, for a confirmation, written) before it.
# The parameter names are not those of the contract, so a call by keyword fails.
PLUGIN = """
import sqlite3
from contextlib import closing
from fastapi import Request
from server import access, db, storage

SEE = {1: {1, 2, 3}, 2: {1}, 3: set()}
WRITE = {1: {1, 3}, 2: {1}, 3: set()}
CURATE = {1: {1, 3}, 2: set(), 3: set()}
assert access.AUDIENCE_VERSION == 1

def ensure(conn):
    storage.begin_write(conn)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS example_audience ("
                     "project_id BIGINT, revision TEXT, readers TEXT)")
        conn.execute("CREATE TABLE IF NOT EXISTS example_grants (user_id BIGINT, "
                     "project_id BIGINT, client TEXT, profile TEXT, revision TEXT)")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise

def lock_is_held(answer):
    with closing(db.connect()) as other:
        try:
            if storage.is_postgres(other):
                other.begin(wait_ms=50)
            else:
                other.execute("PRAGMA busy_timeout=0")
                storage.begin_write(other)
        except (sqlite3.OperationalError, storage.LockTimeout):
            return answer
    raise AssertionError("another connection could write")

def elsewhere(sql, answer):
    with closing(db.connect()) as other:
        storage.begin_write(other)
        other.execute(sql)
        other.commit()
    return answer

class Example:
    name, version = "example", 1
    faults, decisions = {}, []

    def _answer(self, method, conn, right):
        code = self.faults.get(method)
        return eval(code, globals(), {"conn": conn, "right": right}) if code else right

    def scope(self, conn, user_id, action):
        self.decisions.append(action)
        right = {"see": SEE, "write": WRITE, "curate": CURATE}.get(action, SEE)[user_id]
        return access.only(self._answer(action, conn, right))

    def _row(self, conn, p):
        return conn.execute("SELECT revision, readers FROM example_audience "
                            "WHERE project_id = ?", (p,)).fetchone()

    def audience_protected(self, conn, p):
        return self._answer("audience_protected", conn, self._row(conn, p) is not None)

    def audience(self, conn, p, u, c, f):
        row = self._row(conn, p)
        granted = row and conn.execute(
            "SELECT 1 FROM example_grants WHERE user_id = ? AND project_id = ? AND client = ? "
            "AND profile = ? AND revision = ?", (u, p, c, f, row[0])).fetchone()
        return self._answer("audience", conn, row and {
            "protected": True, "readers": row[1].split(","), "revision": row[0],
            "confirmed": granted is not None})

    def confirm_audience(self, conn, p, u, c, f, r):
        current = self._row(conn, p)[0] == r
        if current:
            conn.execute("INSERT INTO example_grants VALUES (?, ?, ?, ?, ?)", (u, p, c, f, r))
        return self._answer("confirm_audience", conn, current)

def register(app):
    policy = Example()
    db.extend_schema(ensure)
    access.use(policy)

    @app.post("/plugin/fault")
    async def fault(request: Request):
        policy.faults = await request.json()
        policy.decisions.clear()
        return {}

    @app.post("/plugin/sql")
    async def sql(request: Request):
        return elsewhere(await request.json(), {})
"""

PROTECT = """
INSERT INTO projects (id, canonical_remote, name, created_by, created_at) VALUES
  (3, 'github.com/acme/green', 'green', 1, '2026-01-03T00:00:00Z');
"""


@pytest.fixture
def server(store):  # noqa: F811
    store.install(PLUGIN)
    store.write(CORPUS + PROTECT)
    store.ask()    # the plugin makes its tables
    with closing(db.connect()) as conn:
        storage.begin_write(conn)
        conn.executemany("INSERT INTO example_audience VALUES (?, ?, ?)", [
            (1, "r1", "dev1 <dev1@example.test>,dev2 <dev2@example.test>"),
            (2, "b1", "dev2 <dev2@example.test>")])
        conn.commit()
    return store


def _get(user="dev1", remote=RED, client="claude", profile="default"):
    return (user, "GET", f"/api/audience?remote={remote}&client={client}&profile={profile}")


def _confirm(user="dev1", remote=RED, client="claude", profile="default", revision="r1"):
    return (user, "POST", "/api/audience/confirm",
            {"remote": remote, "client": client, "profile": profile, "revision": revision})


def _post(content_hash, user="dev1", remote=RED, source=("claude", "default", "r1"),
          content_md="Work"):
    body = _entry(remote, content_hash, content_md)
    if source is not None:
        body["audience"] = dict(zip(("client", "profile", "revision"), source, strict=True))
    return (user, "POST", "/api/entries", body)


def _fault(**faults):
    return ("dev1", "POST", "/plugin/fault", faults)


def _sql(statement):
    return ("dev1", "POST", "/plugin/sql", statement)


NEW_READERS = _sql("UPDATE example_audience SET revision = 'r2', "
                   "readers = 'dev1 <dev1@example.test>' WHERE project_id = 1")
UNCONFIRMED = {"protected": True, "revision": "r1", "confirmed": False,
               "readers": ["dev1 <dev1@example.test>", "dev2 <dev2@example.test>"]}
REQUIRED = (412, "audience_confirmation_required")


def _codes(answers):
    """(status, error code) of each answer; `None` where there is no error."""
    return [(status, body.get("error")) for status, body in answers]


# --------------------------------------------------------------------------- #
# Off                                                                          #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("plugin", [None, _policy()], ids=["no-policy", "no-methods"])
def test_without_the_methods_nothing_is_protected(store, plugin):  # noqa: F811
    if plugin:
        store.install(plugin)
    store.write(CORPUS)

    read, confirm, listing, lookup, plain, with_audience = store.ask(
        _get(), _confirm(), ("dev1", "GET", "/api/projects"),
        ("dev1", "GET", f"/api/projects?remote={RED}"),
        _post("n1", source=None), _post("n2"))

    assert read == (200, {"protected": False})
    assert _codes([confirm]) == [REQUIRED]
    assert [set(project) for project in listing[1]["projects"]] == [KEYS, KEYS]
    assert set(lookup[1]["project"]) == KEYS
    assert [plain, with_audience] == [(201, {"id": 5, "extract_stored": False}),
                                      (201, {"id": 6, "extract_stored": False})]


def test_an_unprotected_project_is_as_before_and_only_a_protected_one_is_marked(server):
    read, confirm, plain, with_audience, again, listing, red, green = server.ask(
        _get(remote=GREEN), _confirm(remote=GREEN), _post("n1", remote=GREEN, source=None),
        _post("n2", remote=GREEN), _post("n1", remote=GREEN, source=None),
        ("dev1", "GET", "/api/projects"), ("dev1", "GET", f"/api/projects?remote={RED}"),
        ("dev1", "GET", f"/api/projects?remote={GREEN}"))

    assert read == (200, {"protected": False})
    assert _codes([confirm, plain, with_audience, again]) == [
        REQUIRED, (201, None), (201, None), (409, "duplicate_entry")]
    assert [(project["id"], project.get("audience_protected"), set(project) - KEYS)
            for project in listing[1]["projects"]] == [
        (1, True, {"audience_protected"}), (2, True, {"audience_protected"}), (3, None, set())]
    assert red[1]["project"]["audience_protected"] is True
    assert set(green[1]["project"]) == KEYS


# --------------------------------------------------------------------------- #
# Confirm, send, change of readers                                             #
# --------------------------------------------------------------------------- #
def test_an_entry_needs_the_confirmation_of_the_current_revision(server):
    answers = server.ask(
        _get(), _post("n1", source=None), _post("n1"), _confirm(), _get(),
        _post("n1", source=None), _post("n1"), _post("n1"))

    assert answers[0] == (200, UNCONFIRMED)
    assert _codes(answers[1:3]) == [REQUIRED, REQUIRED]
    assert answers[3] == (200, {"confirmed": True})
    assert answers[4] == (200, {**UNCONFIRMED, "confirmed": True})
    assert _codes(answers[5:]) == [REQUIRED, (201, None), (409, "duplicate_entry")]
    assert server.count("entries") == 5


def test_a_change_of_readers_voids_the_confirmation_also_for_a_replay(server):
    answers = server.ask(
        _confirm(), _post("n1"), NEW_READERS,
        _post("n1"), _post("n2"), _post("n2", source=("claude", "default", "r2")),
        _confirm(revision="r1"), _get(),
        _confirm(revision="r2"), _post("n2"), _post("n2", source=("claude", "default", "r2")))

    assert _codes(answers[1:2]) == [(201, None)]
    assert _codes(answers[3:7]) == [REQUIRED] * 4
    assert answers[7] == (200, {"protected": True, "readers": ["dev1 <dev1@example.test>"],
                                "revision": "r2", "confirmed": False})
    assert answers[8] == (200, {"confirmed": True})
    assert _codes(answers[9:]) == [REQUIRED, (201, None)]
    assert server.query("SELECT content_hash FROM entries WHERE id > 4 ORDER BY id") == [
        ("n1",), ("n2",)]
    assert server.query("SELECT revision FROM example_grants ORDER BY revision") == [
        ("r1",), ("r2",)]


def test_a_confirmation_is_of_one_user_and_one_source(server):
    _, *answers = server.ask(
        _confirm(), _post("n1", source=("codex", "default", "r1")),
        _post("n1", source=("claude", "p1", "r1")), _post("n1", user="dev2"),
        _get(client="codex"), _get(profile="p1"), _get(user="dev2"))

    assert _codes(answers[:3]) == [REQUIRED] * 3
    assert [body["confirmed"] for _, body in answers[3:]] == [False] * 3
    assert server.count("entries") == 4


def test_a_digest_needs_it_too_and_the_right_to_curate(server):
    answers = server.ask(
        _post("d1", content_md=DIGEST), _confirm(), _post("d1", content_md=DIGEST),
        _confirm(user="dev2"), _post("d2", user="dev2", content_md=DIGEST),
        _post("n2", user="dev2"))

    assert _codes(answers) == [REQUIRED, (200, None), (201, None), (200, None),
                               (404, "project_not_found"), (201, None)]


# --------------------------------------------------------------------------- #
# Projects out of reach, and malformed requests                                #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("user, remote", [("dev3", RED), ("dev2", BLUE), ("dev1", BLUE)],
                         ids=["none", "hidden", "seen-not-writable"])
def test_a_project_out_of_reach_answers_as_a_missing_one(server, user, remote):
    revision = {RED: "r1", BLUE: "b1"}[remote]
    source = ("claude", "default", revision)
    out = server.ask(_get(user, remote), _confirm(user, remote, revision=revision),
                     _post("n1", user, remote, source), _post("n1", user, remote, None))
    missing = server.ask(_get(user, NONE), _confirm(user, NONE, revision=revision),
                         _post("n1", user, NONE, source), _post("n1", user, NONE, None))

    assert _codes(out) == [(404, "project_not_found")] * 4
    assert [body["detail"].replace(remote, NONE) for _, body in out] == [
        body["detail"] for _, body in missing]
    assert (server.count("entries"), server.count("example_grants")) == (4, 0)


def test_a_malformed_source_or_revision_is_a_422(server):
    names = [("Claude", "default"), ("1a", "default"), ("a" * 33, "default"), ("", "default"),
             ("claude", ""), ("claude", "p-1"), ("claude", "P1"), ("claude", "p" * 65),
             ("claude%0A", "default"), ("claude", "default%0A")]
    longest = ("a" * 32, "p" * 64)
    requests = [_get(client=c, profile=p) for c, p in names]
    for client, profile in names:
        source = [name.replace("%0A", "\n") for name in (client, profile)]
        requests += [_confirm(client=source[0], profile=source[1]),
                     _post("n1", source=(*source, "r1"))]
    requests += [_confirm(revision=""), _post("n1", source=("claude", "default", "")),
                 ("dev1", "GET", f"/api/audience?remote={RED}"),
                 ("dev1", "POST", "/api/audience/confirm", {"remote": RED}),
                 ("dev1", "POST", "/api/entries", {**_entry(RED, "n1"), "audience": "r1"})]

    *refused, accepted = server.ask(*requests, _get(client=longest[0], profile=longest[1]))

    assert _codes(refused) == [(422, "validation_error")] * 35
    assert accepted == (200, UNCONFIRMED)
    assert (server.count("entries"), server.count("example_grants")) == (4, 0)


# --------------------------------------------------------------------------- #
# Transactions                                                                 #
# --------------------------------------------------------------------------- #
def test_the_checks_of_a_write_hold_the_write_lock(server):
    held = {"audience_protected": "lock_is_held(right)", "audience": "lock_is_held(right)"}
    answers = server.ask(
        _fault(**held, confirm_audience="lock_is_held(right)"), _confirm(), _post("n1"),
        _post("d1", content_md=DIGEST), _post("n2", source=None))

    assert _codes(answers[1:]) == [(200, None), (201, None), (201, None), REQUIRED]


def test_a_read_is_one_state_and_takes_no_write_lock(server):
    """The project stops being protected, on another connection, between the two questions."""
    gone = 'elsewhere("DELETE FROM example_audience WHERE project_id = 1", right)'
    _, during, _, after = server.ask(_fault(audience_protected=gone), _get(), _fault(), _get())

    assert during == (200, UNCONFIRMED)
    assert after == (200, {"protected": False})


@pytest.mark.parametrize("remote", [RED, GREEN], ids=["protected", "unprotected"])
@pytest.mark.parametrize("action, content_md", [("write", "Work"), ("curate", DIGEST)])
def test_a_permission_lost_before_the_lock_stores_nothing(server, remote, action, content_md):
    """The first decision allows it, and the one under the lock does not."""
    lost = {action: f"right if Example.decisions.count({action!r}) == 1 else set()"}
    _, _, refused, _, allowed = server.ask(
        _confirm(), _fault(**lost), _post("n1", remote=remote, content_md=content_md),
        _fault(), _post("n1", remote=remote, content_md=content_md))

    assert _codes([refused, allowed]) == [(404, "project_not_found"), (201, None)]
    assert server.count("entries") == 5


def test_an_insert_that_fails_stores_nothing_and_keeps_the_confirmation(server):
    with closing(db.connect()) as conn:
        storage.begin_write(conn)
        if server.postgresql:
            conn.execute("CREATE FUNCTION refuse() RETURNS trigger LANGUAGE plpgsql AS "
                         "$$ BEGIN RAISE EXCEPTION 'no'; END $$")
            conn.execute("CREATE TRIGGER refuse BEFORE INSERT ON entry_item_types "
                         "FOR EACH ROW EXECUTE FUNCTION refuse()")
        else:
            conn.execute("CREATE TRIGGER refuse BEFORE INSERT ON entry_item_types "
                         "BEGIN SELECT RAISE(ABORT, 'no'); END")
        conn.commit()
    user, method, path, body = _post("n1")
    labelled = (user, method, path, {**body, "item_types": ["decision"]})

    _, failed, read, retried = server.ask(_confirm(), labelled, _get(), _post("n1"))

    assert failed == FAULT
    assert read[1]["confirmed"] is True
    assert _codes([retried]) == [(201, None)]
    assert server.count("entries") == 5


# --------------------------------------------------------------------------- #
# A policy that fails                                                          #
# --------------------------------------------------------------------------- #
BAD_PROTECTED = ["1 / 0", "None", "1", "'yes'", "conn.commit() or right"]
BAD_AUDIENCE = [
    "1 / 0", "None", "True", "{'protected': False}", "{'protected': True}",
    "{**right, 'protected': 1}", "{**right, 'confirmed': 1}", "{**right, 'confirmed': None}",
    "{**right, 'revision': 1}", "{**right, 'revision': ''}", "{**right, 'readers': 'dev1'}",
    "{**right, 'readers': [1]}", "{**right, 'more': 1}",
    "{key: right[key] for key in right if key != 'readers'}",
    "conn.commit() or right", "conn.rollback() or right"]


def test_a_failure_or_a_malformed_answer_never_permits_a_write(server):
    faults = [("audience_protected", code) for code in BAD_PROTECTED] + [
        ("audience", code) for code in BAD_AUDIENCE]
    requests = []
    for number, (method, code) in enumerate(faults):
        requests += [_fault(**{method: code}), _get(), _confirm(client="codex"),
                     _post(f"n{number}")]
    confirmed, *answers = server.ask(_confirm(), *requests)

    assert confirmed == (200, {"confirmed": True})
    for number, fault in enumerate(faults):
        assert answers[4 * number + 1:4 * number + 4] == [FAULT] * 3, fault
    assert (server.count("entries"), server.count("example_grants")) == (4, 1)


def test_a_failure_to_say_what_is_protected_is_a_500_on_the_listing(server):
    _, listing, lookup = server.ask(
        _fault(audience_protected="None"), ("dev1", "GET", "/api/projects"),
        ("dev1", "GET", f"/api/projects?remote={RED}"))

    assert [listing, lookup] == [FAULT, FAULT]


@pytest.mark.parametrize("code, answer", [
    ("1 / 0", FAULT[0]), ("None", FAULT[0]), ("1", FAULT[0]),
    ("conn.rollback() or right", FAULT[0]), ("False", 412)])
def test_a_confirmation_that_fails_leaves_none(server, code, answer):
    """Each one is written before the method fails or refuses."""
    _, failed, _, read, entry = server.ask(
        _fault(confirm_audience=code), _confirm(), _fault(), _get(), _post("n1"))

    assert failed[0] == answer
    assert read == (200, UNCONFIRMED)
    assert _codes([entry]) == [REQUIRED]
    assert server.count("example_grants") == 0


def test_a_confirmation_that_ends_the_transaction_is_an_error(server):
    _, failed = server.ask(_fault(confirm_audience="conn.commit() or right"), _confirm())

    assert failed == FAULT


def test_a_stale_confirmation_never_reaches_the_policy(server):
    _, stale = server.ask(_fault(confirm_audience="True"), _confirm(revision="r0"))

    assert _codes([stale]) == [REQUIRED]


def test_what_a_read_method_writes_is_undone(server):
    writes = ("conn.execute(\"INSERT INTO example_grants VALUES (9, 9, 'c', 'p', 'r')\") "
              "and right")
    _, _, entry = server.ask(_confirm(), _fault(audience=writes), _post("n1"))

    assert _codes([entry]) == [(201, None)]
    assert server.count("example_grants") == 1


# --------------------------------------------------------------------------- #
# The hook itself                                                              #
# --------------------------------------------------------------------------- #
def test_the_contract_has_version_1():
    assert access.AUDIENCE_VERSION == 1


@pytest.mark.parametrize("line", ["audience = lambda *args: {}",
                                  "audience = audience_protected = confirm_audience = 1"],
                         ids=["one-of-three", "not-callable"])
def test_a_policy_with_part_of_the_methods_stops_the_start(tmp_path, line):
    from test_access_policy import _install, _serve, _site

    source = _policy().replace("version = 1\n", f"version = 1\n    {line}\n")
    assert line in source
    _install(_site(tmp_path), "example", source)

    started = _serve(tmp_path)

    assert started.returncode == 1, started.stderr
    assert ("server plugin 'example' failed to register: access policy 'example' needs all of "
            "audience_protected, audience, confirm_audience as methods, or none"
            ) in started.stderr
