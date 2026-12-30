"""D27 — an installed plugin may decide which projects a user reaches.

The plugins are installed as `test_plugins.py` installs them, and every request goes over
HTTP to an application that a fresh interpreter started, with the database that each test
wrote. The policy of `EXAMPLE` lets user 1 (dev1) reach project 1, user 2 (dev2) project 2,
and user 3 (dev3) none. Expected values are literals.
"""
import json
import re
import subprocess
import sys
import textwrap
from contextlib import closing
from pathlib import Path

import pytest
from test_plugin_tables import _admin, _env, _query, _serve
from test_plugins import _install, _site
from test_route_table import ROUTES
from test_ui_views import _block, _cells, _ids, _section

from server import access, db

# Reads a list of [user, method, path, body] on its standard input and prints one
# [status, headers, body] for each. `/api` reads the token and `/ui` the cookie.
ASK = textwrap.dedent("""
    import json, sys
    from fastapi.testclient import TestClient
    from server import ui_auth
    from server.app import app

    answers = []
    with TestClient(app, raise_server_exceptions=False) as client:
        for user, method, path, body in json.load(sys.stdin):
            answer = client.request(method, path, json=body, headers={
                "Authorization": f"Bearer token-of-{user}", "X-Loom-Source": "cli",
                "Cookie": f"{ui_auth.SESSION_COOKIE}=session-of-{user}"})
            page = answer.headers["content-type"].startswith("text/html")
            answers.append([answer.status_code, dict(answer.headers),
                            answer.text if page else answer.json()])
    print(json.dumps(answers))
""")

EXAMPLE = """
from fastapi import Request
from server import access, db, search

REACH = {1: access.only({1}), 2: access.only({2}), 3: access.only(())}

class Example:
    name = "example"
    version = 1

    def scope(self, conn, user_id, action):
        return REACH[user_id]

def register(app):
    access.use(Example())

    @app.get("/plugin/entries")
    def entries(request: Request):
        conn = db.connect()
        try:
            scope = access.scope(conn, request, access.READ)
            return [row["id"] for project_id in (1, 2)
                    for row in search.list_entries(conn, scope, project_id)[0]]
        finally:
            conn.close()
"""

RED, BLUE, NONE = (f"github.com/acme/{name}" for name in ("red", "blue", "none"))
# `x'...'` is zlib.compress(b"said").
CORPUS = f"""
INSERT INTO users (id, name, email, token_hash, created_at) VALUES
  (1, 'dev1', 'dev1@example.test', '{db.hash_token("token-of-dev1")}', '2026-01-01T00:00:00Z'),
  (2, 'dev2', 'dev2@example.test', '{db.hash_token("token-of-dev2")}', '2026-01-01T00:00:00Z'),
  (3, 'dev3', 'dev3@example.test', '{db.hash_token("token-of-dev3")}', '2026-01-01T00:00:00Z');
INSERT INTO ui_sessions (user_id, session_hash, created_at, expires_at) VALUES
  (1, '{db.hash_token("session-of-dev1")}', '2026-01-01T00:00:00Z', '2999-01-01T00:00:00Z'),
  (2, '{db.hash_token("session-of-dev2")}', '2026-01-01T00:00:00Z', '2999-01-01T00:00:00Z'),
  (3, '{db.hash_token("session-of-dev3")}', '2026-01-01T00:00:00Z', '2999-01-01T00:00:00Z');
INSERT INTO projects (id, canonical_remote, name, created_by, created_at) VALUES
  (1, '{RED}', 'red', 1, '2026-01-01T00:00:00Z'),
  (2, '{BLUE}', 'blue', 2, '2026-01-02T00:00:00Z');
INSERT INTO entries (id, project_id, user_id, session_id, content_md, content_hash,
                     created_at) VALUES
  (1, 1, 1, 's1', 'webhook retries', 'c1', '2026-02-01T00:00:00Z'),
  (2, 1, 1, 's2', 'queue deadline', 'c2', '2026-02-02T00:00:00Z'),
  (3, 2, 2, 's3', 'proxy headers', 'c3', '2026-02-03T00:00:00Z'),
  (4, 2, 2, 's4', 'proxy timeout', 'c4', '2026-02-04T00:00:00Z');
INSERT INTO entry_extracts (entry_id, body, chars, created_at) VALUES
  (1, x'789c2b4ecc4c0100042901a2', 4, '2026-02-01T00:00:00Z'),
  (3, x'789c2b4ecc4c0100042901a2', 4, '2026-02-03T00:00:00Z');
INSERT INTO entry_items (id, entry_id, ordinal, item_type, labelled, text_md) VALUES
  (11, 1, 1, 'decision', 1, 'webhook'), (12, 1, 2, 'fact', 1, 'retries'),
  (21, 2, 1, 'decision', 1, 'queue deadline'), (31, 3, 1, 'decision', 1, 'proxy headers'),
  (41, 4, 1, 'decision', 1, 'proxy timeout');
INSERT INTO item_links (id, from_item, to_item, kind, created_by, created_at) VALUES
  (1, 21, 11, 'supersedes', 1, '2026-03-01T00:00:00Z'),
  (2, 41, 31, 'supersedes', 2, '2026-03-01T00:00:00Z');
INSERT INTO recall_events (user_id, project_id, source, result_count, created_at) VALUES
  (1, 1, 'skill', 2, '2026-03-02T00:00:00Z'), (1, 1, 'skill', 2, '2026-03-02T00:00:00Z'),
  (2, 2, 'cli', 2, '2026-03-02T00:00:00Z');
INSERT INTO recall_feedback (user_id, project_id, item_id, verdict, note, feedback_hash,
                             created_at) VALUES
  (1, 1, 21, 'useful', 'n', 'f1', '2026-03-03T00:00:00Z'),
  (1, 1, 12, 'stale', 'n', 'f2', '2026-03-03T00:00:00Z'),
  (2, 2, 41, 'useful', 'n', 'f3', '2026-03-03T00:00:00Z');
"""


def _write(tmp_path: Path, sql: str) -> None:
    with closing(db.init_db(str(tmp_path / "loom.db"))) as conn:
        conn.executescript(sql)


def _run(tmp_path: Path, *requests: tuple) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-c", ASK], cwd=tmp_path, env=_env(tmp_path),
                          input=json.dumps([[*request, None][:4] for request in requests]),
                          capture_output=True, text=True, timeout=60)


def _ask(tmp_path: Path, *requests: tuple) -> list[tuple]:
    """One start of the server; the (status, headers, body) of each request, in order."""
    done = _run(tmp_path, *requests)
    assert done.returncode == 0, done.stderr
    return [tuple(answer) for answer in json.loads(done.stdout)]


def _count(tmp_path: Path, table: str) -> int:
    return _query(tmp_path, f"SELECT count(*) FROM {table}")[0][0]


@pytest.fixture
def server(tmp_path):
    """A database with the corpus, and the plugin of `EXAMPLE` installed."""
    _install(_site(tmp_path), "example", EXAMPLE)
    _write(tmp_path, CORPUS)
    return tmp_path


def _policy(name="example", version=1, answer="access.EVERYTHING") -> str:
    """The source of a plugin whose policy has that name and version, and gives `answer`."""
    return textwrap.dedent(f"""
        from fastapi import HTTPException
        from server import access, db

        def refuse():
            raise HTTPException(403)

        class LooksLikeAScope:
            everything, project_ids = True, frozenset()

            def where(self, column):
                return "1", ()

        class Policy:
            name = {name!r}
            version = {version!r}

            def scope(self, conn, user_id, action):
                return {answer}

        def register(app):
            access.use(Policy())
    """)


# --------------------------------------------------------------------------- #
# A plugin provides the policy                                                 #
# --------------------------------------------------------------------------- #
def test_the_listing_holds_the_projects_the_policy_gives_each_user(server):    # row 1
    answers = _ask(server, *[(user, "GET", "/api/projects")
                             for user in ("dev1", "dev2", "dev3")])

    assert [(status, [project["id"] for project in body["projects"]])
            for status, _, body in answers] == [(200, [1]), (200, [2]), (200, [])]


def test_two_policies_stop_the_start_with_both_named(tmp_path):    # row 31
    site = _site(tmp_path)
    _install(site, "first", _policy("example"))
    _install(site, "second", _policy("other", 3))

    started = _serve(tmp_path)

    assert started.returncode == 1, started.stderr
    assert ("server plugin 'second' failed to register: access policy 'other' of plugin "
            "'second' cannot be used: policy 'example' of plugin 'first' already is"
            ) in started.stderr


def test_a_policy_set_after_the_start_raises(tmp_path):
    _install(_site(tmp_path), "late", """
        from server import access

        class Policy:
            name, version = "late", 1

            def scope(self, conn, user_id, action):
                return access.only(())

        def register(app):
            @app.get("/plugin/late")
            def late():
                try:
                    access.use(Policy())
                except RuntimeError as exc:
                    return {"error": str(exc)}
                return {"error": None}
    """)
    _write(tmp_path, CORPUS)

    late, listing = _ask(tmp_path, ("dev1", "GET", "/plugin/late"),
                         ("dev1", "GET", "/api/projects"))

    assert late[2] == {"error": "access.use was called outside a plugin's register(app)"}
    assert [project["id"] for project in listing[2]["projects"]] == [1, 2]


@pytest.mark.parametrize("name, version", [("", 1), (None, 1), ("example", "1"),
                                           ("example", None), ("example", True)])
def test_a_policy_without_a_name_and_an_integer_version_stops_the_start(
        tmp_path, name, version):
    _install(_site(tmp_path), "example", _policy(name, version))

    started = _serve(tmp_path)

    assert started.returncode == 1, started.stderr
    assert ("server plugin 'example' failed to register: an access policy has a name and "
            "an integer version") in started.stderr


# --------------------------------------------------------------------------- #
# What the server does with its answers                                        #
# --------------------------------------------------------------------------- #
def _entry(remote: str, content_hash: str, content_md: str = "Work") -> dict:
    return {"project_remote": remote, "session_id": "s9", "content_md": content_md,
            "content_hash": content_hash}


DIGEST = "---\ntype: digest\n---\n\n# Now\n"

# One request to each `project:` route, about project 1, that a server with no policy accepts,
# except the confirmation of an audience: with no audience method there is none to confirm.
ACCEPTED = {
    ("GET", "/api/projects"): ("/api/projects",),
    ("POST", "/api/projects"): ("/api/projects", {"remote_url": NONE}),
    ("POST", "/api/entries"): ("/api/entries", _entry(RED, "new")),
    ("GET", "/api/audience"): (f"/api/audience?remote={RED}&client=claude&profile=default",),
    ("POST", "/api/audience/confirm"): ("/api/audience/confirm", {
        "remote": RED, "client": "claude", "profile": "default", "revision": "r1"}),
    ("GET", "/api/entries/{entry_id}/extract"): ("/api/entries/1/extract",),
    ("POST", "/api/links"): ("/api/links", {"from_entry": 2, "to_entry": 1,
                                            "kind": "duplicates"}),
    ("POST", "/api/item-links"): ("/api/item-links", {"from": "2.1", "to": "1.2",
                                                      "kind": "duplicates"}),
    ("POST", "/api/item-links/{link_id}/revoke"): ("/api/item-links/1/revoke",
                                                   {"reason": "wrong"}),
    ("POST", "/api/feedback"): ("/api/feedback", {"project_id": 1, "item": "1.1",
                                                  "verdict": "useful", "note": "n"}),
    ("GET", "/api/stats"): ("/api/stats",),
    ("GET", "/api/projects/{project_id}/items"): ("/api/projects/1/items?entry_ids=1",),
    ("GET", "/api/projects/{project_id}/entries"): ("/api/projects/1/entries",),
    ("GET", "/ui/"): ("/ui/",),
    ("GET", "/ui/projects/{project_id:int}"): ("/ui/projects/1",),
    ("GET", "/ui/items/{entry_id:int}.{ordinal:int}"): ("/ui/items/1.1",),
    ("GET", "/ui/entries/{entry_id:int}"): ("/ui/entries/1",),
    ("GET", "/ui/usage"): ("/ui/usage",),
}
ONE_OF_EACH = [("dev1", method, *request) for (method, _), request in ACCEPTED.items()]
CONFIRMATION = list(ACCEPTED).index(("POST", "/api/audience/confirm"))


def test_there_is_one_request_for_each_project_route_of_the_table():    # row 34
    assert set(ACCEPTED) == {route for route, kind in ROUTES.items()
                             if kind.startswith("project:")}


def test_with_a_policy_that_answers_everything_each_route_accepts_its_request(tmp_path):
    """The control of the next test: none of its `500` is the request's own."""
    _install(_site(tmp_path), "example", _policy())
    _write(tmp_path, CORPUS)

    statuses = [status for status, _, _ in _ask(tmp_path, *ONE_OF_EACH)]
    assert statuses.pop(CONFIRMATION) == 412
    assert set(statuses) == {200, 201}


@pytest.mark.parametrize("answer", ["None", "True", "{1}", "1 / 0", "refuse()",
                                    "LooksLikeAScope()"])
def test_a_policy_that_fails_or_answers_no_scope_is_a_500_on_every_project_route(
        tmp_path, answer):    # row 30
    _install(_site(tmp_path), "example", _policy(answer=answer))
    _write(tmp_path, CORPUS)

    *failed, health, me = _ask(tmp_path, *ONE_OF_EACH, ("dev1", "GET", "/api/health"),
                               ("dev1", "GET", "/api/me"))

    assert [(status, body) for status, _, body in failed] == 18 * [
        (500, {"error": "internal_error",
               "detail": "The server could not complete the request."})]
    assert (health[0], me[0]) == (200, 200)
    assert [_count(tmp_path, table) for table in ("projects", "entries", "item_links")
            ] == [2, 4, 2]


@pytest.mark.parametrize("answer, listed, read", [
    # What a user may not see, no other action opens.
    ("access.only({1}) if action == 'see' else access.EVERYTHING", [1], (200, 404)),
    ("access.only({1}) if action == 'see' else access.only({1, 2})", [1], (200, 404)),
    ("access.only(()) if action == 'see' else access.only({1})", [], (404, 404)),
    # And seeing a project opens no other action.
    ("access.EVERYTHING if action == 'see' else access.only({1})", [1, 2], (200, 404)),
    ("access.only({1, 2}) if action == 'see' else access.only(())", [1, 2], (404, 404)),
])
def test_every_action_is_kept_within_what_the_user_may_see(tmp_path, answer, listed, read):
    _install(_site(tmp_path), "example", _policy(answer=answer))
    _write(tmp_path, CORPUS)

    listing, red, blue = _ask(tmp_path, ("dev1", "GET", "/api/projects"),
                              ("dev1", "GET", "/api/projects/1/entries"),
                              ("dev1", "GET", "/api/projects/2/entries"))

    assert [project["id"] for project in listing[2]["projects"]] == listed
    assert (red[0], blue[0]) == read


# A policy that reads its rules from a table of its own, and a route that changes them.
RULES = """
from fastapi import Request
from server import access, db

def ensure(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS example_reach (user_id INTEGER, project_id INTEGER)")

class Example:
    name, version = "example", 1

    def scope(self, conn, user_id, action):
        return access.only(row[0] for row in conn.execute(
            "SELECT project_id FROM example_reach WHERE user_id = ?", (user_id,)))

def register(app):
    db.extend_schema(ensure)
    access.use(Example())

    @app.post("/plugin/reach")
    def reach(request: Request, projects: str, commit: bool = True):
        conn = db.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM example_reach")
            conn.executemany("INSERT INTO example_reach VALUES (?, ?)",
                             [(request.state.user_id, int(p)) for p in projects.split(",") if p])
            access.require(conn, "example", 1)
            (conn.commit if commit else conn.rollback)()
        finally:
            conn.close()
        return {}
"""


def test_a_change_of_the_rules_counts_from_the_next_request(tmp_path):
    _install(_site(tmp_path), "example", RULES)
    _write(tmp_path, CORPUS)
    reads = (("dev1", "GET", "/api/projects/1/entries"), ("dev1", "GET", "/ui/projects/1"))

    answers = _ask(tmp_path, ("dev1", "POST", "/plugin/reach?projects=1"), *reads,
                   ("dev1", "POST", "/plugin/reach?projects="), *reads)

    assert [status for status, _, _ in answers] == [200, 200, 200, 200, 404, 404]


# --------------------------------------------------------------------------- #
# What a project outside the scope answers                                     #
# --------------------------------------------------------------------------- #
NOT_AVAILABLE = {"error": "remote_not_available",
                 "detail": "This remote cannot be registered with your account. "
                           "Ask an administrator of this server."}


def _same_as_missing(hidden, missing, hidden_id: str, unused_id: str) -> bool:
    """Equal status, headers and body to the answer about an id, or a remote, that was
    never used, once that one is replaced in the text."""
    def told(answer, name):
        status, headers, body = answer
        body = (body if isinstance(body, str) else json.dumps(body)).replace(name, "<id>")
        return status, {**headers, "content-length": None}, body

    return told(hidden, hidden_id) == told(missing, unused_id)


def test_a_hidden_remote_is_looked_up_like_one_nobody_registered(server):    # row 2
    hidden, missing = _ask(server, ("dev1", "GET", f"/api/projects?remote={BLUE}"),
                           ("dev1", "GET", f"/api/projects?remote={NONE}"))

    assert (hidden[0], hidden[2]["error"]) == (404, "project_not_found")
    assert _same_as_missing(hidden, missing, BLUE, NONE)


def test_a_hidden_remote_is_not_available_and_the_answer_names_nothing(server):    # row 3
    [(status, _, body)] = _ask(server, ("dev1", "POST", "/api/projects",
                                        {"remote_url": BLUE, "name": "mine"}))

    assert (status, body) == (422, NOT_AVAILABLE)
    assert _query(server, "SELECT id, canonical_remote, name FROM projects") == [
        (1, RED, "red"), (2, BLUE, "blue")]


def test_a_path_of_a_hidden_project_is_not_available_either(server):
    _write(server, """
        INSERT INTO projects (id, name, created_by, created_at) VALUES
          (3, 'notes', 1, '2026-01-03T00:00:00Z');
        INSERT INTO project_paths (project_id, user_id, path, hostname, created_at) VALUES
          (3, 1, '/src/notes', 'laptop', '2026-01-03T00:00:00Z');
    """)

    [(status, _, body)] = _ask(server, ("dev1", "POST", "/api/projects",
                                        {"path": "/src/notes", "hostname": "laptop"}))

    assert (status, body) == (422, NOT_AVAILABLE)
    assert (_count(server, "projects"), _count(server, "project_paths")) == (3, 1)


@pytest.mark.parametrize("table, body", [
    ("projects", {"remote_url": NONE}),
    ("projects", {"path": "/src/new", "hostname": "laptop"}),
    ("project_paths", {"path": "/src/new", "hostname": "laptop"}),
])
def test_another_constraint_is_a_500_and_not_a_remote_that_is_taken(server, table, body):
    """Nothing has this remote or this path: the insert fails for a reason of its own."""
    _write(server, f"CREATE TRIGGER refuse BEFORE INSERT ON {table} "
                   "BEGIN SELECT RAISE(ABORT, 'another constraint'); END;")

    [(status, _, answer)] = _ask(server, ("dev1", "POST", "/api/projects", body))

    assert (status, answer) == (500, {"error": "internal_error",
                                      "detail": "The server could not complete the request."})
    assert (_count(server, "projects"), _count(server, "project_paths")) == (2, 0)


def test_a_remote_in_scope_is_a_conflict_and_a_new_one_is_created(server):    # row 4
    conflict, created = _ask(server, ("dev1", "POST", "/api/projects", {"remote_url": RED}),
                             ("dev1", "POST", "/api/projects", {"remote_url": NONE}))

    assert (conflict[0], conflict[2]) == (409, {
        "error": "already_registered",
        "project": {"id": 1, "canonical_remote": RED, "name": "red", "store_extracts": True},
        "registered_by": "dev1", "registered_at": "2026-01-01T00:00:00Z"})
    assert (created[0], created[2]["canonical_remote"]) == (201, NONE)


ENTRY_MISSING = (404, "entry_not_found")
ITEM_MISSING = (404, "item_not_found")


def _refusals(answers: list[tuple]) -> list[tuple[int, str]]:
    return [(status, body["error"]) for status, _, body in answers]


@pytest.mark.parametrize("content_hash", ["new", "c3"])    # `c3` is entry 3's
def test_an_entry_for_a_hidden_project_is_refused_before_its_hash_is_looked_at(
        server, content_hash):    # rows 5 and 6
    hidden, digest, missing = _ask(
        server, ("dev1", "POST", "/api/entries", _entry(BLUE, content_hash)),
        ("dev1", "POST", "/api/entries", _entry(BLUE, content_hash, DIGEST)),
        ("dev1", "POST", "/api/entries", _entry(NONE, "never used")))

    assert _refusals([hidden, digest]) == [(404, "project_not_found")] * 2
    assert _same_as_missing(hidden, missing, BLUE, NONE)
    assert _same_as_missing(digest, missing, BLUE, NONE)
    assert _count(server, "entries") == 4


def test_the_extract_of_a_hidden_entry_is_missing(server):    # row 7
    hidden, missing, own = _ask(server, ("dev1", "GET", "/api/entries/3/extract"),
                                ("dev1", "GET", "/api/entries/99/extract"),
                                ("dev1", "GET", "/api/entries/1/extract"))

    assert (hidden[0], hidden[2]["error"]) == (404, "extract_not_found")
    assert _same_as_missing(hidden, missing, "entry 3", "entry 99")
    assert (own[0], own[2]) == (200, {"entry_id": 1, "extract": "said", "chars": 4})


def test_a_link_to_a_hidden_entry_is_refused_as_to_a_missing_one(server):    # row 8
    def link(newer, older):
        return ("dev1", "POST", "/api/links",
                {"from_entry": newer, "to_entry": older, "kind": "duplicates"})

    # Both hidden, one hidden at either end, and one that does not exist.
    answers = _ask(server, link(4, 3), link(4, 1), link(2, 3), link(99, 1))

    assert _refusals(answers) == [ENTRY_MISSING] * 4
    assert all(answer[1:] == answers[-1][1:] for answer in answers)
    assert _count(server, "entry_links") == 0


def test_an_item_link_to_a_hidden_item_is_refused_as_to_a_missing_one(server):    # row 9
    def link(newer, older):
        return ("dev1", "POST", "/api/item-links",
                {"from": newer, "to": older, "kind": "duplicates"})

    answers = _ask(server, link("4.1", "3.1"), link("4.1", "1.2"), link("99.1", "1.2"))

    assert _refusals(answers) == [ITEM_MISSING] * 3
    assert _same_as_missing(answers[1], answers[2], "4.1", "99.1")
    assert _count(server, "item_links") == 2


def test_a_hidden_link_is_missing_whether_or_not_it_is_revoked(server):    # row 10
    def revoke(user, link):
        return user, "POST", f"/api/item-links/{link}/revoke", {"reason": "wrong"}

    before, theirs, after, missing = _ask(
        server, revoke("dev1", 2), revoke("dev2", 2), revoke("dev1", 2), revoke("dev1", 99))

    assert theirs[0] == 200
    assert _refusals([before, after]) == [(404, "link_not_found")] * 2
    assert _same_as_missing(before, missing, "2", "99")
    assert _same_as_missing(after, missing, "2", "99")
    assert _query(server, "SELECT revoked_by FROM item_links ORDER BY id") == [(None,), (2,)]


def test_feedback_on_a_hidden_item_is_refused_as_on_a_missing_one(server):    # row 11
    def file(project_id, item):
        return ("dev1", "POST", "/api/feedback", {
            "project_id": project_id, "item": item, "verdict": "useful", "note": "n"})

    # The item's own project, and one that the user reaches.
    in_two, in_one, missing = _ask(server, file(2, "3.1"), file(1, "3.1"), file(1, "99.1"))

    assert _refusals([in_two, in_one]) == [ITEM_MISSING] * 2
    assert _same_as_missing(in_two, missing, "3.1", "99.1")
    assert _same_as_missing(in_one, missing, "3.1", "99.1")
    assert _count(server, "recall_feedback") == 3


@pytest.mark.parametrize("path", ["entries", "entries?q=proxy", "items?entry_ids=3"])
def test_reading_a_hidden_project_is_reading_a_missing_one(server, path):    # row 12
    hidden, missing = _ask(server, ("dev1", "GET", f"/api/projects/2/{path}"),
                           ("dev1", "GET", f"/api/projects/99/{path}"))

    assert (hidden[0], hidden[2]["error"]) == (404, "project_not_found")
    assert _same_as_missing(hidden, missing, "id 2", "id 99")
    assert _count(server, "recall_events") == 3


def test_the_items_of_a_hidden_entry_are_left_out(server):    # row 13
    [answer] = _ask(server, ("dev1", "GET", "/api/projects/1/items?entry_ids=1,3"))

    assert [(item["entry_id"], item["ordinal"]) for item in answer[2]["items"]] == [
        (1, 1), (1, 2)]


def test_the_pages_of_a_hidden_project_are_the_page_of_a_missing_one(server):    # row 14
    *hidden, missing = _ask(server, *[("dev1", "GET", path) for path in (
        "/ui/projects/2", "/ui/projects/2?tab=current", "/ui/projects/2?tab=timeline",
        "/ui/projects/2?tab=curation", "/ui/items/3.1", "/ui/entries/3", "/ui/projects/999")])

    assert missing[0] == 404 and "no such page, project, entry or item" in missing[2]
    assert hidden == [missing] * 6


def test_a_plugins_own_route_reads_through_the_same_scope(server):    # row 15
    answers = _ask(server, *[(user, "GET", "/plugin/entries")
                             for user in ("dev1", "dev2", "dev3")])

    assert [(status, body) for status, _, body in answers] == [
        (200, [2, 1]), (200, [4, 3]), (200, [])]


# --- totals --------------------------------------------------------------------- #
TOTALS = {    # rows 16 to 18 and 23
    "dev1": ({"skill": 2, "cli": 0}, {"useful": 1, "not_applicable": 0, "stale": 1}, ["2.1"]),
    "dev2": ({"skill": 0, "cli": 1}, {"useful": 1, "not_applicable": 0, "stale": 0}, ["4.1"]),
    "dev3": ({"skill": 0, "cli": 0}, {"useful": 0, "not_applicable": 0, "stale": 0}, []),
}
EVERY_TOTAL = ({"skill": 2, "cli": 1}, {"useful": 2, "not_applicable": 0, "stale": 1},
               ["2.1", "4.1"])


def _stats(answer) -> tuple:
    status, _, body = answer
    assert status == 200
    return body["recalls"], body["feedback"], [row["item"] for row in body["top_useful"]]


def _usage(answer) -> tuple:
    status, _, page = answer
    assert status == 200
    shown = {name: int(value) for name, value in
             re.findall(r'data-stat="([^"]+)">(\d+)<', _section(page, "usage"))}
    return ({source: shown[f"recalls-{source}"] for source in ("skill", "cli")},
            {verdict: shown[f"feedback-{verdict}"]
             for verdict in ("useful", "not_applicable", "stale")},
            _ids(_section(page, "top-useful"), "item"))


def _overview(answer) -> dict:
    """{project: (entries, current items, replaced items, curation signals)}"""
    status, _, page = answer
    assert status == 200
    table = _section(page, "projects")
    rows = {name: _cells(_block(table, "tr", "project", name))
            for name in _ids(table, "project")}
    return {name: tuple(row[column] for column in ("entries", "current", "replaced", "signals"))
            for name, row in rows.items()}


def test_the_totals_cover_the_projects_the_user_reaches(server):    # rows 16 to 19, 23
    for path, read in (("/api/stats", _stats), ("/ui/usage?since=all", _usage)):
        answers = _ask(server, *[(user, "GET", path) for user in TOTALS])
        assert [read(answer) for answer in answers] == list(TOTALS.values()), path


def test_the_overview_shows_the_projects_the_user_reaches(server):    # rows 20 and 23
    one, two, three = _ask(server, *[(user, "GET", "/ui/") for user in TOTALS])

    assert _overview(one) == {"red": ("2", "2", "1", "1")}
    assert _overview(two) == {"blue": ("2", "1", "1", "0")}
    assert _overview(three) == {}
    assert "No project registered yet" in three[2] and "No project registered" not in one[2]


def test_without_a_policy_the_totals_and_the_overview_cover_every_project(tmp_path):
    _write(tmp_path, CORPUS)

    for user in ("dev1", "dev3"):    # rows 16 to 20, the column with no policy
        stats, usage, overview = _ask(tmp_path, (user, "GET", "/api/stats"),
                                      (user, "GET", "/ui/usage?since=all"),
                                      (user, "GET", "/ui/"))
        assert _stats(stats) == _usage(usage) == EVERY_TOTAL
        assert _overview(overview) == {"red": ("2", "2", "1", "1"),
                                       "blue": ("2", "1", "1", "0")}


def test_popular_items_of_a_hidden_project_leave_room_for_the_users_own(server):    # row 21
    """The list has ten places, and ten items of project 2 are each useful to two people."""
    _write(server, "".join(f"""
        INSERT INTO entry_items (id, entry_id, ordinal, item_type, labelled, text_md)
          VALUES ({100 + n}, 4, {2 + n}, 'fact', 1, 'proxy');
        INSERT INTO recall_feedback (user_id, project_id, item_id, verdict, note,
                                     feedback_hash, created_at) VALUES
          (2, 2, {100 + n}, 'useful', 'n', 'p{n}', '2026-03-04T00:00:00Z'),
          (3, 2, {100 + n}, 'useful', 'n', 'q{n}', '2026-03-04T00:00:00Z');
        """ for n in range(10)))

    one, two = _ask(server, ("dev1", "GET", "/api/stats"), ("dev2", "GET", "/api/stats"))

    assert _stats(one)[2] == ["2.1"]
    assert len(_stats(two)[2]) == 10 and "4.1" not in _stats(two)[2]


# --- search --------------------------------------------------------------------- #
def _hits(answer) -> list[tuple]:
    assert answer[0] == 200
    return [(entry["id"], entry["rank"]) for entry in answer[2]["entries"]]


def test_rank_is_the_position_whatever_other_projects_hold(server):    # row 22
    search = ("dev1", "GET", "/api/projects/1/entries?q=webhook")
    [before] = _ask(server, search)
    _write(server, "".join(
        "INSERT INTO entries (project_id, user_id, session_id, content_md, content_hash, "
        f"created_at) VALUES (2, 2, 's{n}', 'webhook', 'h{n}', '2026-02-05T00:00:00Z');"
        for n in range(10)))
    [after] = _ask(server, search)

    assert _hits(before) == _hits(after) == [(1, -1.0)]
    assert before[2] == after[2]


@pytest.mark.parametrize("policy", [None, _policy()], ids=["no policy", "everything"])
def test_rank_is_the_bm25_number_while_every_project_is_in_scope(tmp_path, policy):
    """Worked out by hand. The four entries have two words each, so bm25 is minus the weight
    of the word, ln((4 - n + 0.5) / (n + 0.5)) for a word that n of them hold: ln(7/3) for
    `webhook`, in one. For `proxy`, in two, it is 0, which FTS5 raises to 0.000001; the two
    hits weigh the same, as two positions never do."""
    if policy is not None:
        _install(_site(tmp_path), "example", policy)
    _write(tmp_path, CORPUS)

    one, two = _ask(tmp_path, ("dev1", "GET", "/api/projects/1/entries?q=webhook"),
                    ("dev1", "GET", "/api/projects/2/entries?q=proxy"))

    assert _hits(one) == [(1, pytest.approx(-0.8472978603872037))]
    assert sorted(_hits(two)) == [(3, pytest.approx(-0.000001)), (4, pytest.approx(-0.000001))]


def test_rank_ascends_from_the_best_hit(server):
    [strict, loose] = _ask(
        server, ("dev1", "GET", "/api/projects/1/entries?q=webhook+OR+queue+OR+deadline"),
        ("dev1", "GET", "/api/projects/1/entries?q=webhook+queue+deadline&fallback=any_term"))

    assert _hits(strict) == _hits(loose) == [(2, -1.0), (1, -0.5)]


# --------------------------------------------------------------------------- #
# One decision, one state of the rules                                         #
# --------------------------------------------------------------------------- #
# A policy that reads its rules with two queries for each action: what is granted, less what
# is blocked. After the read that `CHANGE_AFTER` names, it commits, once and on another
# connection, the rules of the user `next`: a change that arrives in the middle of a
# decision, at the same point every time.
TWO_READS = """
from contextlib import closing
from fastapi import Request
from server import access, db

CHANGE_AFTER = {change_after!r}

def ensure(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS example_rules "
                 "(state TEXT, action TEXT, kind TEXT, project_id INTEGER)")

class Example:
    name, version = "example", 1

    def read(self, conn, action, kind):
        found = {{row[0] for row in conn.execute(
            "SELECT project_id FROM example_rules WHERE state = 'now' AND action = ? "
            "AND kind = ?", (action, kind))}}
        if (action, kind) == CHANGE_AFTER:
            with closing(db.connect()) as other:
                other.execute("BEGIN IMMEDIATE")
                if other.execute("SELECT 1 FROM example_rules WHERE state = 'next'").fetchone():
                    other.execute("DELETE FROM example_rules WHERE state = 'now'")
                    other.execute("UPDATE example_rules SET state = 'now'")
                other.commit()
        return found

    def scope(self, conn, user_id, action):
        return access.only(self.read(conn, action, "grant") - self.read(conn, action, "block"))

def register(app):
    db.extend_schema(ensure)
    access.use(Example())

    @app.get("/plugin/rules")
    def rules():
        with closing(db.connect()) as conn:
            return sorted([*row] for row in conn.execute("SELECT * FROM example_rules"))
"""


def _two_reads(tmp_path: Path, change_after: tuple, now: list, after: list) -> None:
    """Install `TWO_READS` with the rules `now`, and `after` as the change to come. The last
    row makes the change visible whatever its rules are: it names no project of the corpus."""
    _install(_site(tmp_path), "example", TWO_READS.format(change_after=change_after))
    _write(tmp_path, CORPUS)
    rows = [("now", *rule) for rule in now] + [
        ("next", *rule) for rule in [*after, ("changed", "grant", 0)]]
    with closing(db.connect(str(tmp_path / "loom.db"))) as conn:
        conn.execute("CREATE TABLE example_rules "
                     "(state TEXT, action TEXT, kind TEXT, project_id INTEGER)")
        conn.executemany("INSERT INTO example_rules VALUES (?, ?, ?, ?)", rows)
        conn.commit()


HAS_CHANGED = ["now", "changed", "grant", 0]
ENTRIES_OF_1 = ("GET", "/api/projects/1/entries")
UPLOAD_TO_1 = ("POST", "/api/entries", _entry(RED, "new"))


@pytest.mark.parametrize("action, request_", [
    ("read", ENTRIES_OF_1), ("read", ("GET", "/ui/projects/1")), ("write", UPLOAD_TO_1),
    ("read_extract", ("GET", "/api/entries/1/extract"))], ids=lambda value: str(value)[:40])
def test_a_change_between_two_actions_opens_nothing_that_both_states_deny(
        tmp_path, action, request_):
    """Before it the user sees project 1 and may not act on it; after it, the reverse."""
    _two_reads(tmp_path, ("see", "block"),
               now=[("see", "grant", 1)], after=[(action, "grant", 1)])

    before, during, changed, after = _ask(
        tmp_path, ("dev1", "GET", "/plugin/rules"), ("dev1", *request_),
        ("dev1", "GET", "/plugin/rules"), ("dev1", *request_))

    assert HAS_CHANGED not in before[2] and HAS_CHANGED in changed[2]
    assert (during[0], after[0]) == (404, 404)
    assert _count(tmp_path, "entries") == 4


@pytest.mark.parametrize("request_, denied", [
    (("GET", "/api/projects"), (200, {"projects": []})),
    (("GET", f"/api/projects?remote={RED}"), (404, None)),
    (("POST", "/api/projects", {"remote_url": RED}), (422, NOT_AVAILABLE)),
], ids=["listing", "lookup", "registration"])
def test_a_change_between_two_queries_of_one_answer_opens_nothing_either(
        tmp_path, request_, denied):
    """These routes ask for `see` alone. Project 1 is granted and blocked before the change,
    and neither after it."""
    _two_reads(tmp_path, ("see", "grant"),
               now=[("see", "grant", 1), ("see", "block", 1)], after=[])

    before, during, changed, after = _ask(
        tmp_path, ("dev1", "GET", "/plugin/rules"), ("dev1", *request_),
        ("dev1", "GET", "/plugin/rules"), ("dev1", *request_))

    assert HAS_CHANGED not in before[2] and HAS_CHANGED in changed[2]
    for status, _, body in (during, after):
        assert (status, body if denied[1] is not None else None) == denied


@pytest.mark.parametrize("request_, allowed", [
    (ENTRIES_OF_1, 200), (UPLOAD_TO_1, 201)], ids=["read", "write"])
def test_a_request_is_judged_by_the_rules_it_began_with_and_the_next_by_the_new_ones(
        tmp_path, request_, allowed):
    """The upload also shows that the decision left nothing open: a write on a connection
    that still read the old state would be refused as locked."""
    granted = [(action, "grant", 1) for action in ("see", "read", "write")]
    _two_reads(tmp_path, ("see", "block"), now=granted, after=[])

    during, changed, after = _ask(tmp_path, ("dev1", *request_),
                                  ("dev1", "GET", "/plugin/rules"), ("dev1", *request_))

    assert HAS_CHANGED in changed[2]
    assert (during[0], after[0]) == (allowed, 404)
    assert _count(tmp_path, "entries") == (5 if allowed == 201 else 4)


@pytest.mark.parametrize("statement", [
    "conn.commit()", "conn.rollback()", "conn.execute('BEGIN')",
    "(conn.rollback(), conn.execute('BEGIN'))",    # another state, and a transaction is open
    "conn.close()"])
def test_a_policy_that_ends_the_decisions_transaction_is_a_500(tmp_path, statement):
    """What it reads next would be another state of the rules."""
    _install(_site(tmp_path), "example",
             _policy(answer=f"({statement}, access.EVERYTHING)[1]"))
    _write(tmp_path, CORPUS)

    *failed, health = _ask(tmp_path, *ONE_OF_EACH, ("dev1", "GET", "/api/health"))

    assert [(status, body) for status, _, body in failed] == 18 * [
        (500, {"error": "internal_error",
               "detail": "The server could not complete the request."})]
    assert health[0] == 200
    assert [_count(tmp_path, table) for table in ("projects", "entries", "item_links")
            ] == [2, 4, 2]


# Two routes that ask for a scope on a connection of their own, as a plugin's route may.
CALLER = """
from contextlib import closing
from fastapi import Request
from server import access, db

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
            answer = ask(conn, request)
            still_open = conn.in_transaction
            (conn.commit if commit else conn.rollback)()
            return [answer, still_open]

    @app.get("/plugin/outside")
    def outside(request: Request):
        "Then another connection commits, and this one writes."
        with closing(db.connect()) as conn, closing(db.connect()) as other:
            answer = ask(conn, request)
            left_open = conn.in_transaction
            for each in (other, conn):
                each.execute(NOTE.format(day="2026-04-02"))
                each.commit()
            return [answer, left_open]
"""
READS = "return access.only(row[0] for row in conn.execute('SELECT id FROM projects'))"
FAILS = "conn.execute('SELECT id FROM projects').fetchall(); raise ValueError('no rules')"
WRITES = ("conn.execute(NOTE.format(day='2026-04-03')); "
          "return access.only({1})")


@pytest.mark.parametrize("body, answer", [(READS, [1, 2]), (FAILS, "failed"), (WRITES, [1])],
                         ids=["reads", "fails", "writes"])
@pytest.mark.parametrize("commit, stored", [("true", ["2026-04-01"]), ("false", [])])
def test_a_transaction_that_was_open_stays_the_callers(tmp_path, body, answer, commit, stored):
    """It is neither ended nor replaced, and it holds what the caller wrote and no more."""
    _install(_site(tmp_path), "example", CALLER.replace("{body}", body))
    _write(tmp_path, CORPUS)

    [inside] = _ask(tmp_path, ("dev1", "GET", f"/plugin/inside?commit={commit}"))

    assert (inside[0], inside[2]) == (200, [answer, True])
    assert _query(tmp_path, "SELECT created_at FROM recall_events WHERE created_at > "
                            "'2026-04' ORDER BY id") == [(day,) for day in stored]


@pytest.mark.parametrize("body, answer", [(READS, [1, 2]), (FAILS, "failed"), (WRITES, [1])],
                         ids=["reads", "fails", "writes"])
def test_a_decision_leaves_no_transaction_open_and_a_later_write_succeeds(
        tmp_path, body, answer):
    _install(_site(tmp_path), "example", CALLER.replace("{body}", body))
    _write(tmp_path, CORPUS)

    [outside] = _ask(tmp_path, ("dev1", "GET", "/plugin/outside"))

    assert (outside[0], outside[2]) == (200, [answer, False])
    assert _query(tmp_path, "SELECT created_at FROM recall_events WHERE created_at > "
                            "'2026-04' ORDER BY id") == [("2026-04-02",)] * 2


@pytest.mark.parametrize("ending", ["conn.commit()", "conn.rollback()",
                                    "(conn.commit(), conn.execute('BEGIN'))"])
def test_a_policy_that_ends_the_callers_transaction_gets_no_scope_through(tmp_path, ending):
    _install(_site(tmp_path), "example",
             CALLER.replace("{body}", f"{ending}; return access.EVERYTHING"))
    _write(tmp_path, CORPUS)

    [inside] = _ask(tmp_path, ("dev1", "GET", "/plugin/inside?commit=false"))

    assert (inside[0], inside[2][0]) == (200, "failed")


@pytest.mark.parametrize("body, kept", [
    ("conn.commit()", []),
    ("conn.rollback(); conn.execute('BEGIN'); conn.execute(NOTE.format(day='2026-04-03'))", []),
    # The limit of the check: what the policy has committed is there to stay. It is asked
    # twice, for `see` and for `read`, and commits a row each time.
    ("conn.execute(NOTE.format(day='2026-04-03')); conn.commit()", ["2026-04-03"] * 2),
], ids=["ends it", "writes in another", "commits a write"])
def test_a_policy_that_ends_the_decisions_transaction_leaves_none_open(tmp_path, body, kept):
    """The error is the one that names the policy, and what it has not committed is undone."""
    _install(_site(tmp_path), "example",
             CALLER.replace("{body}", f"{body}; return access.EVERYTHING"))
    _write(tmp_path, CORPUS)

    [outside] = _ask(tmp_path, ("dev1", "GET", "/plugin/outside"))

    assert (outside[0], outside[2]) == (200, ["failed", False])
    assert _query(tmp_path, "SELECT created_at FROM recall_events WHERE created_at > "
                            "'2026-04' ORDER BY id") == [
        (day,) for day in [*kept, "2026-04-02", "2026-04-02"]]


# As `CALLER`, on a connection whose transactions Python leaves to SQL: there `rollback()`
# does nothing, and an open transaction stays open. The rule -1 is one the policy fails on.
AUTOCOMMIT = """
import os
import sqlite3
from contextlib import closing
from fastapi import Request
from server import access, db

NOTE = "INSERT INTO recall_events (user_id, project_id, source, result_count, created_at) " \\
       "VALUES (1, 1, 'cli', 0, '2026-04-01')"

def ensure(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS example_reach (project_id INTEGER)")

class Example:
    name, version = "example", 1

    def scope(self, conn, user_id, action):
        reach = {row[0] for row in conn.execute("SELECT project_id FROM example_reach")}
        if -1 in reach:
            raise ValueError("no rules")
        return access.only(reach)

def register(app):
    db.extend_schema(ensure)
    access.use(Example())

    def ask(conn, request):
        try:
            return sorted(access.scope(conn, request, access.READ).project_ids)
        except RuntimeError:
            return "failed"

    def rule(project_id):
        with closing(db.connect()) as other:
            other.execute("DELETE FROM example_reach")
            other.execute("INSERT INTO example_reach VALUES (?)", (project_id,))
            other.commit()

    @app.get("/plugin/outside")
    def outside(request: Request, first: int):
        "Another connection changes the rule after the first decision; this one writes last."
        rule(first)
        with closing(sqlite3.connect(os.environ["LOOM_DB"], autocommit=True)) as conn:
            told = [ask(conn, request), conn.in_transaction]
            rule(2)
            told += [ask(conn, request), conn.in_transaction]
            try:
                conn.execute(NOTE)
            except sqlite3.OperationalError as exc:
                told.append(exc.sqlite_errorname)
            return told

    @app.get("/plugin/inside")
    def inside(request: Request, first: int, end: str):
        rule(first)
        with closing(sqlite3.connect(os.environ["LOOM_DB"], autocommit=True)) as conn:
            conn.execute("BEGIN")
            conn.execute(NOTE)
            told = [ask(conn, request), conn.in_transaction]
            conn.execute(end)
            return told
"""


@pytest.mark.parametrize("first, answer", [(1, [1]), (-1, "failed")], ids=["success", "failure"])
def test_a_decision_leaves_no_transaction_open_on_an_autocommit_connection(
        tmp_path, first, answer):
    """The next decision reads the new rule, and a later write is not refused."""
    _install(_site(tmp_path), "example", AUTOCOMMIT)
    _write(tmp_path, CORPUS)

    [outside] = _ask(tmp_path, ("dev1", "GET", f"/plugin/outside?first={first}"))

    assert (outside[0], outside[2]) == (200, [answer, False, [2], False])
    assert _count(tmp_path, "recall_events") == 4


@pytest.mark.parametrize("first, answer", [(1, [1]), (-1, "failed")], ids=["success", "failure"])
@pytest.mark.parametrize("end, stored", [("COMMIT", 4), ("ROLLBACK", 3)])
def test_a_transaction_opened_on_an_autocommit_connection_stays_the_callers(
        tmp_path, first, answer, end, stored):
    _install(_site(tmp_path), "example", AUTOCOMMIT)
    _write(tmp_path, CORPUS)

    [inside] = _ask(tmp_path, ("dev1", "GET", f"/plugin/inside?first={first}&end={end}"))

    assert (inside[0], inside[2]) == (200, [answer, True])
    assert _count(tmp_path, "recall_events") == stored


# --------------------------------------------------------------------------- #
# The record in the database                                                   #
# --------------------------------------------------------------------------- #
MARKER = "SELECT id, policy, min_version FROM access_requirement"


def _require(tmp_path: Path, *calls: tuple[str, int]) -> None:
    with closing(db.connect(str(tmp_path / "loom.db"))) as conn:
        for name, version in calls:
            conn.execute("BEGIN IMMEDIATE")
            access.require(conn, name, version)
            conn.commit()


def _starts(tmp_path: Path) -> bool:
    """Whether the application starts and answers."""
    return _run(tmp_path, ("dev1", "GET", "/api/health")).returncode == 0


@pytest.mark.parametrize("plugin, in_use", [
    (None, "none"),
    ("def register(app):\n    pass\n", "none"),
    (_policy("other", 1), "'other', version 1"),
    (_policy("example", 0), "'example', version 0"),
], ids=["no plugin", "no policy", "another name", "older"])
def test_a_marked_database_refuses_a_server_without_its_policy(
        tmp_path, plugin, in_use):    # row 28
    site = _site(tmp_path)
    if plugin is not None:
        _install(site, "example", plugin)
    _write(tmp_path, CORPUS)
    _require(tmp_path, ("example", 1))

    started = _serve(tmp_path)

    assert started.returncode == 3, started.stderr
    assert ("this database requires the access policy 'example', version 1 or later; the "
            f"policy in use is {in_use}") in started.stderr
    assert "Application startup failed. Exiting." in started.stderr


@pytest.mark.parametrize("version", [1, 2])
def test_a_marked_database_starts_with_its_policy_or_a_newer_one(tmp_path, version):    # row 29
    _install(_site(tmp_path), "example", _policy("example", version))
    _write(tmp_path, CORPUS)
    _require(tmp_path, ("example", 1))

    assert _starts(tmp_path)


def test_an_unmarked_database_starts_with_no_plugin(tmp_path):    # row 29
    _write(tmp_path, CORPUS)

    assert _starts(tmp_path)
    assert _query(tmp_path, MARKER) == []


def test_the_required_version_is_never_lowered(tmp_path):
    _write(tmp_path, CORPUS)

    _require(tmp_path, ("example", 2), ("example", 1))
    assert _query(tmp_path, MARKER) == [(1, "example", 2)]

    _require(tmp_path, ("example", 3))
    assert _query(tmp_path, MARKER) == [(1, "example", 3)]


def test_the_policy_a_database_requires_is_not_replaced_by_another(tmp_path):
    _write(tmp_path, CORPUS)
    _require(tmp_path, ("example", 1))

    with pytest.raises(RuntimeError, match="requires the access policy 'example'.*'other'"):
        _require(tmp_path, ("other", 9))

    assert _query(tmp_path, MARKER) == [(1, "example", 1)]


def test_a_requirement_outside_a_transaction_is_refused(tmp_path):
    """Committed on its own, it could be missing from a database that holds a rule."""
    _write(tmp_path, CORPUS)

    with closing(db.connect(str(tmp_path / "loom.db"))) as conn:
        with pytest.raises(RuntimeError, match="transaction"):
            access.require(conn, "example", 1)

    assert _query(tmp_path, MARKER) == []


@pytest.mark.parametrize("name, version", [("", 1), (None, 1), ("example", "1"),
                                           ("example", True)])
def test_a_requirement_names_a_policy_and_an_integer_version(tmp_path, name, version):
    _write(tmp_path, CORPUS)

    with pytest.raises(TypeError):
        _require(tmp_path, (name, version))


@pytest.mark.parametrize("commit, rules, marker", [
    ("true", [(1, 1)], [(1, "example", 1)]), ("false", [], [])])
def test_a_rule_and_its_requirement_are_stored_together_or_not_at_all(
        tmp_path, commit, rules, marker):    # row 32
    _install(_site(tmp_path), "example", RULES)
    _write(tmp_path, CORPUS)

    [answer] = _ask(tmp_path, ("dev1", "POST", f"/plugin/reach?projects=1&commit={commit}"))

    assert answer[0] == 200
    assert _query(tmp_path, "SELECT * FROM example_reach") == rules
    assert _query(tmp_path, MARKER) == marker


def test_the_admin_command_prints_the_requirement_and_clears_it(tmp_path):
    _write(tmp_path, CORPUS)
    none = "No access policy is required to start a server on this database.\n"
    assert _admin(tmp_path, "access-requirement") == none
    assert _admin(tmp_path, "access-requirement", "--clear") == none

    _require(tmp_path, ("example", 2))
    [(since,)] = _query(tmp_path, "SELECT set_at FROM access_requirement")
    line = ("A server starts on this database only with the access policy 'example', "
            f"version 2 or later (since {since}).\n")
    assert _admin(tmp_path, "access-requirement") == line
    assert _query(tmp_path, MARKER) == [(1, "example", 2)]
    assert not _starts(tmp_path)

    assert _admin(tmp_path, "access-requirement", "--clear") == (
        line + "Without that policy, every user of this server will read every project.\n"
               "Requirement removed: a server without the policy starts on this database.\n")
    assert _query(tmp_path, MARKER) == []
    assert _starts(tmp_path)


def test_the_other_admin_commands_work_on_a_marked_database(tmp_path):
    _write(tmp_path, CORPUS)
    _require(tmp_path, ("example", 1))

    assert "dev1@example.test" in _admin(tmp_path, "listusers")
    assert _query(tmp_path, MARKER) == [(1, "example", 1)]


# --------------------------------------------------------------------------- #
# A second application in the same process                                     #
# --------------------------------------------------------------------------- #
# Starts the application, replaces what is installed in `site` by what is in `later`, and
# builds a second application, first while the first one runs and then after it has stopped.
# Prints the ids that `GET /api/projects` lists for dev1, or the error.
TWO_APPLICATIONS = textwrap.dedent("""
    import importlib, json, sys
    from fastapi.testclient import TestClient
    import server.app

    first = server.app.app

    def listed(client):
        answer = client.get("/api/projects", headers={"Authorization": "Bearer token-of-dev1"})
        return [project["id"] for project in answer.json()["projects"]]

    def second():
        sys.modules.pop("server.app", None)    # a refused import has left none
        try:
            with TestClient(importlib.import_module("server.app").app) as client:
                return listed(client)
        except RuntimeError as exc:
            return str(exc)

    with TestClient(first) as client:
        told = [listed(client)]
        site, later = sys.argv[1:]
        sys.path[sys.path.index(site)] = later
        importlib.invalidate_caches()
        told += [second(), listed(client)]
    told.append(second())
    with TestClient(first) as client:
        told.append(listed(client))
    print(json.dumps(told))
""")

# It leaves a file behind when its module is imported, before `register` is called.
TOUCHES = """
from pathlib import Path
Path("imported").touch()

def register(app):
    pass
"""


def _two_applications(tmp_path: Path, plugin: str, later: str | None) -> list:
    """`later` is what the second application finds installed; `None` is nothing."""
    _install(_site(tmp_path), "example", plugin)
    (tmp_path / "later").mkdir()
    if later is not None:
        _install(tmp_path / "later", "later", later)
    done = subprocess.run(
        [sys.executable, "-c", TWO_APPLICATIONS, str(tmp_path / "site"), str(tmp_path / "later")],
        cwd=tmp_path, env=_env(tmp_path), capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.mark.parametrize("marked", [True, False], ids=["marked", "unmarked"])
@pytest.mark.parametrize("later", [None, TOUCHES, EXAMPLE, _policy("other", 9)],
                         ids=["nothing", "no policy", "the same policy", "another policy"])
def test_no_second_application_is_built_while_a_policy_is_in_use(tmp_path, marked, later):
    """The policy of the first would answer for it, and would satisfy the marker. The first
    one goes on as it was, and may start again."""
    _write(tmp_path, CORPUS)
    if marked:
        _require(tmp_path, ("example", 1))

    refused = ("server plugins cannot be loaded again in this process: access policy "
               "'example' of plugin 'example' is in use")
    assert _two_applications(tmp_path, EXAMPLE, later) == [[1], refused, [1], refused, [1]]
    assert not (tmp_path / "imported").exists()


@pytest.mark.parametrize("later", [None, TOUCHES], ids=["nothing", "a plugin"])
def test_a_second_application_is_built_as_before_when_no_policy_is_in_use(tmp_path, later):
    _write(tmp_path, CORPUS)

    assert _two_applications(tmp_path, "def register(app):\n    pass\n", later) == [[1, 2]] * 5
    assert (tmp_path / "imported").exists() == (later is not None)
