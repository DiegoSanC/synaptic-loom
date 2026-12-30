"""D25 — over HTTP, a project outside the scope answers what a missing project answers.

`access.scope` is patched to answer `only({1})`. Each request of `CASES` is then sent twice:
to a database that holds project 2, and to one where project 2 was never created. The two
answers must be equal: status, body, headers, and the rows that the request wrote. It is the
same request with the same ids, so the comparison needs no rewriting of either answer.

The routes, pages of the web UI included, come from the table in `test_route_table.py`: a new
`project:<action>` row with no case here fails, and so does a query parameter that no case
sends. `KNOWN` holds the answers
that do differ, with the reason of each: the list of DESIGN.md §6.2.
"""
import json
import re
import shutil
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from typing import NamedTuple

import pytest
from fastapi.testclient import TestClient
from test_route_table import ROUTES, _routes

from server import access, db, ui_auth, ui_pages
from server.app import app

TOKEN, SESSION = "token-of-dev1", "browser-session-of-dev1"
VISIBLE = access.only({1})

# In both databases: two people, and project 1.
WITHOUT_HIDDEN = f"""
INSERT INTO users (id, name, email, token_hash, created_at) VALUES
  (1, 'dev1', 'dev1@example.test', '{db.hash_token(TOKEN)}', '2026-01-01T00:00:00Z'),
  (2, 'dev2', 'dev2@example.test', 'h2', '2026-01-01T00:00:00Z');
INSERT INTO projects (id, canonical_remote, name, created_by, created_at) VALUES
  (1, 'github.com/acme/visible', 'visible', 1, '2026-01-01T00:00:00Z');
INSERT INTO entries (id, project_id, user_id, session_id, content_md, content_hash,
                     created_at) VALUES
  (1, 1, 1, 's1', 'webhook retries', 'c1', '2026-02-01T00:00:00Z'),
  (2, 1, 1, 's2', 'webhook deadline', 'c2', '2026-02-02T00:00:00Z');
INSERT INTO entry_items (id, entry_id, ordinal, item_type, labelled, text_md) VALUES
  (11, 1, 1, 'decision', 1, 'webhook retries'), (21, 2, 1, 'fact', 1, 'webhook deadline');
INSERT INTO entry_item_types (entry_id, item_type) VALUES (1, 'decision'), (2, 'fact');
INSERT INTO recall_events (user_id, project_id, source, query, result_count, created_at)
VALUES (1, 1, 'skill', 'webhook', 2, '2026-03-02T00:00:00Z');
INSERT INTO recall_feedback (user_id, project_id, item_id, verdict, note, feedback_hash,
                             created_at) VALUES
  (1, 1, 11, 'useful', 'n', 'f1', '2026-03-03T00:00:00Z');
INSERT INTO ui_sessions (user_id, session_hash, created_at, expires_at) VALUES
  (1, '{db.hash_token(SESSION)}', '2026-01-01T00:00:00Z', '2999-01-01T00:00:00Z');
"""
# Only in the database with the hidden project. `x'...'` is zlib.compress(b"said"). One recall
# and one feedback are of now, for the pages that count the last days.
HIDDEN = """
INSERT INTO projects (id, canonical_remote, name, created_by, created_at) VALUES
  (2, 'github.com/acme/hidden', 'hidden', 2, '2026-01-02T00:00:00Z');
INSERT INTO project_paths (project_id, user_id, path, hostname, created_at) VALUES
  (2, 1, '/src/hidden', 'laptop', '2026-01-02T00:00:00Z');
INSERT INTO entries (id, project_id, user_id, session_id, content_md, content_hash,
                     created_at) VALUES
  (3, 2, 2, 's3', 'webhook retries of the hidden project', 'c3', '2026-02-03T00:00:00Z'),
  (4, 2, 2, 's4', 'webhook deadline of the hidden project', 'c4', '2026-02-04T00:00:00Z'),
  (5, 2, 2, 's5', 'another deadline', 'c5', '2026-02-05T00:00:00Z');
INSERT INTO entry_extracts (entry_id, body, chars, created_at) VALUES
  (3, x'789c2b4ecc4c0100042901a2', 4, '2026-02-03T00:00:00Z');
INSERT INTO entry_items (id, entry_id, ordinal, item_type, labelled, text_md) VALUES
  (31, 3, 1, 'decision', 1, 'webhook retries'), (41, 4, 1, 'fact', 1, 'webhook deadline');
INSERT INTO entry_item_types (entry_id, item_type) VALUES (3, 'decision'), (4, 'fact');
INSERT INTO entry_links (id, from_entry, to_entry, kind, created_at) VALUES
  (1, 5, 3, 'supersedes', '2026-03-01T00:00:00Z');
INSERT INTO item_links (id, from_item, to_item, kind, created_by, created_at, revoked_at,
                        revoked_by, revoke_reason) VALUES
  (1, 41, 31, 'supersedes', 2, '2026-03-01T00:00:00Z', NULL, NULL, NULL),
  (2, 41, 31, 'duplicates', 2, '2026-03-01T00:00:00Z', '2026-03-02T00:00:00Z', 2, 'wrong');
INSERT INTO recall_events (user_id, project_id, source, query, result_count, created_at)
VALUES (2, 2, 'cli', NULL, 2, '2026-03-02T00:00:00Z'),
       (2, 2, 'cli', NULL, 2, strftime('%Y-%m-%dT%H:%M:%SZ', 'now'));
INSERT INTO recall_feedback (user_id, project_id, item_id, verdict, note, feedback_hash,
                             created_at) VALUES
  (2, 2, 31, 'useful', 'n', 'f2', '2026-03-03T00:00:00Z'),
  (2, 2, 41, 'stale', 'n', 'f3', strftime('%Y-%m-%dT%H:%M:%SZ', 'now'));
"""


@dataclass(frozen=True)
class Ask:
    """One request to the route of its row; `known` names the entry of `KNOWN` it meets."""
    ids: dict = field(default_factory=dict)
    query: dict = field(default_factory=dict)
    body: dict | None = None
    known: str | None = None


class Answer(NamedTuple):
    status: int
    body: dict | str    # what JSON holds; the text of a page
    headers: dict
    written: Counter    # the rows that the request added or changed


def _entry(remote: str, content_hash: str, content_md: str = "Work") -> dict:
    return {"project_remote": remote, "session_id": "s9", "content_md": content_md,
            "content_hash": content_hash}


def _link(newer: int, older: int) -> dict:
    return {"from_entry": newer, "to_entry": older, "kind": "duplicates"}


def _item_link(newer: str, older: str) -> dict:
    return {"from": newer, "to": older, "kind": "duplicates"}


def _feedback(project_id: int, item: str, note: str = "n") -> dict:
    return {"project_id": project_id, "item": item, "verdict": "useful", "note": note}


CASES = {
    ("GET", "/api/projects"): [
        Ask(), Ask(query={"remote": "github.com/acme/hidden"})],
    ("POST", "/api/projects"): [
        Ask(body={"remote_url": "github.com/acme/visible"}),
        Ask(body={"remote_url": "github.com/acme/hidden"}, known="registration"),
        Ask(body={"path": "/src/hidden", "hostname": "laptop"}, known="registration"),
        Ask(body={"remote_url": "github.com/acme/new"}, known="created_id")],
    ("POST", "/api/entries"): [
        Ask(body=_entry("github.com/acme/hidden", "new")),
        Ask(body=_entry("github.com/acme/hidden", "c3")),
        Ask(body=_entry("github.com/acme/hidden", "new", "---\ntype: digest\n---\n\n# Now\n")),
        Ask(body=_entry("github.com/acme/visible", "c3"), known="duplicate_entry"),
        Ask(body=_entry("github.com/acme/visible", "new"), known="created_id")],
    ("GET", "/api/audience"): [
        Ask(query={"remote": "github.com/acme/hidden", "client": "claude",
                   "profile": "default"}),
        Ask(query={"remote": "github.com/acme/visible", "client": "claude",
                   "profile": "default"})],
    ("POST", "/api/audience/confirm"): [
        Ask(body={"remote": f"github.com/acme/{name}", "client": "claude",
                  "profile": "default", "revision": "r1"}) for name in ("hidden", "visible")],
    ("GET", "/api/entries/{entry_id}/extract"): [
        Ask({"entry_id": 3}), Ask({"entry_id": 4})],
    ("POST", "/api/links"): [
        Ask(body=_link(4, 3)), Ask(body=_link(4, 1)), Ask(body=_link(2, 3)),
        Ask(body=_link(2, 1), known="created_id")],
    ("POST", "/api/item-links"): [
        Ask(body=_item_link("4.1", "3.1")), Ask(body=_item_link("4.1", "1.1")),
        Ask(body=_item_link("2.1", "3.1")),
        Ask(body=_item_link("2.1", "1.1"), known="created_id")],
    ("POST", "/api/item-links/{link_id}/revoke"): [
        Ask({"link_id": 1}, body={"reason": "wrong"}),
        Ask({"link_id": 2}, body={"reason": "wrong"})],    # already revoked
    ("POST", "/api/feedback"): [
        Ask(body=_feedback(2, "3.1")), Ask(body=_feedback(1, "3.1")),
        Ask(body=_feedback(2, "1.1")),
        Ask(body=_feedback(1, "1.1", "another note"), known="created_id")],
    ("GET", "/api/stats"): [
        Ask(), Ask(query={"since": "2026-03-01"})],
    ("GET", "/api/projects/{project_id}/items"): [
        Ask({"project_id": 2}, {"entry_ids": "3,4"}),
        Ask({"project_id": 2}, {"entry_ids": "3", "q": '"unbalanced'}),
        Ask({"project_id": 2}, {"entry_ids": "3,4", "type": "fact"}),
        Ask({"project_id": 2}, {"entry_ids": "3,4", "q": "retries unheard",
                                "fallback": "any_term"}),
        Ask({"project_id": 1}, {"entry_ids": "1,2,3,4"}),
        Ask({"project_id": 1}, {"entry_ids": "1,2,3,4", "q": "retries"}),
        Ask({"project_id": 1}, {"entry_ids": "1,2,3,4", "type": "fact"}),
        Ask({"project_id": 1}, {"entry_ids": "1,2,3,4", "q": "retries unheard",
                                "fallback": "any_term"})],
    ("GET", "/api/projects/{project_id}/entries"): [
        Ask({"project_id": 2}), Ask({"project_id": 2}, {"q": "webhook"}),
        Ask({"project_id": 2}, {"q": '"unbalanced'}),
        Ask({"project_id": 2}, {"type": "fact"}), Ask({"project_id": 2}, {"limit": 1}),
        Ask({"project_id": 2}, {"since": "2026-02-02"}),
        Ask({"project_id": 2}, {"q": "webhook unheard", "fallback": "any_term"}),
        Ask({"project_id": 1}), Ask({"project_id": 1}, {"type": "fact"}),
        Ask({"project_id": 1}, {"limit": 1}), Ask({"project_id": 1}, {"since": "2026-02-02"}),
        Ask({"project_id": 1}, {"limit": 2}),    # all it holds: `has_more` is false
        Ask({"project_id": 1}, {"q": "webhook"}),
        Ask({"project_id": 1}, {"q": "webhook unheard", "fallback": "any_term"}),
        Ask({"project_id": 1}, {"q": "retries deadline", "fallback": "any_term"},
            known="order"),
        Ask({"project_id": 1}, {"q": "retries OR deadline", "limit": 1}, known="order")],
    ("GET", "/ui/"): [Ask()],
    # Each filter of each tab, on the hidden project and on the one in scope.
    ("GET", "/ui/projects/{project_id:int}"): [
        Ask({"project_id": project_id}, query) for project_id in (2, 1) for query in (
            {}, {"type": "fact"}, {"author": "dev2"}, {"q": "retries"}, {"q": '"unbalanced'},
            {"show_replaced": "1"}, {"tab": "current"}, {"tab": "timeline"},
            {"tab": "timeline", "author": "dev2"}, {"tab": "timeline", "since": "2026-02-02"},
            {"tab": "timeline", "since": "yesterday"}, {"tab": "timeline", "before": "5"},
            {"tab": "curation"},
            # Every parameter of the tab in one request; `curation` has none.
            {"tab": "current", "type": "fact", "author": "dev1", "q": "deadline",
             "show_replaced": "1"},
            {"tab": "timeline", "author": "dev1", "since": "2026-02-01", "before": "5"})],
    ("GET", "/ui/items/{entry_id:int}.{ordinal:int}"): [
        Ask({"entry_id": entry_id, "ordinal": 1}) for entry_id in (3, 4, 5, 1)],
    ("GET", "/ui/entries/{entry_id:int}"): [
        Ask({"entry_id": entry_id}) for entry_id in (3, 4, 5, 1)],
    ("GET", "/ui/usage"): [
        Ask(), Ask(query={"since": "7d"}), Ask(query={"since": "30d"}),
        Ask(query={"since": "all"})],
}


# --------------------------------------------------------------------------- #
# The answers that differ                                                      #
# --------------------------------------------------------------------------- #
def _registration(hidden, missing):
    """A remote, or a path of one machine, belongs to one project of the whole server, so
    this one cannot be registered again. The refusal names no project, but a remote that
    nobody registered is created: whoever already knows the remote learns that it is taken."""
    assert hidden[:2] == (422, {"error": "remote_not_available",
                                "detail": "This remote cannot be registered with your "
                                          "account. Ask an administrator of this server."})
    assert missing[0] == 201
    assert not hidden.written


def _duplicate_entry(hidden, missing):
    """`content_hash` is unique across all projects, which is what makes an upload
    idempotent. An entry sent to a project in scope with the hash of an entry outside it is
    a duplicate, so the answer says that some project holds that content."""
    assert hidden[:2] == (409, {"error": "duplicate_entry",
                                "detail": "An entry with this content_hash already exists"})
    assert missing[0] == 201
    assert not hidden.written


def _order(hidden, missing):
    """`bm25` weighs a word by its frequency in the whole index, and an entry by its length
    against the average of the whole index, which holds every project. The hits are sorted
    by that number, and `limit` cuts after the sort. So a hidden project can change which hit
    comes first, and which hits a page holds; `rank` says only the position. Here entry 1
    holds one word and entry 2 the other: they weigh the same, and the newer entry is first,
    until the hidden project makes the word of entry 2 the more frequent one."""
    page = len(missing.body["entries"])
    assert page in (1, 2)
    assert [entry["id"] for entry in missing.body["entries"]] == [2, 1][:page]
    assert [entry["id"] for entry in hidden.body["entries"]] == [1, 2][:page]
    assert hidden.status == missing.status == 200
    assert [entry["rank"] for entry in hidden.body["entries"]] == [-1.0, -0.5][:page]
    assert [entry["rank"] for entry in missing.body["entries"]] == [-1.0, -0.5][:page]
    assert hidden.body["has_more"] == missing.body["has_more"] == (page == 1)
    assert hidden.written == missing.written


def _created_id(hidden, missing):
    """Each table numbers its rows for all projects together, so the id of a new row counts
    the rows of the projects outside the scope too. Nothing else in the answer changes."""
    assert hidden.written == missing.written    # compared without their ids
    hidden_id, missing_id = hidden.body.pop("id"), missing.body.pop("id")
    assert hidden[:2] == missing[:2] and hidden.status == 201
    assert hidden_id > missing_id


KNOWN = {"registration": _registration, "duplicate_entry": _duplicate_entry,
         "order": _order, "created_id": _created_id}


def test_the_answers_known_to_differ_are_exactly_these():
    assert {(route, ask.known) for route, asks in CASES.items() for ask in asks
            if ask.known is not None} == {
        (("POST", "/api/projects"), "registration"),
        (("POST", "/api/entries"), "duplicate_entry"),
        (("GET", "/api/projects/{project_id}/entries"), "order"),
        (("POST", "/api/projects"), "created_id"),
        (("POST", "/api/entries"), "created_id"),
        (("POST", "/api/links"), "created_id"),
        (("POST", "/api/item-links"), "created_id"),
        (("POST", "/api/feedback"), "created_id"),
    }
    assert set(KNOWN) == {"registration", "duplicate_entry", "order", "created_id"}


# --------------------------------------------------------------------------- #
# The requests                                                                 #
# --------------------------------------------------------------------------- #
# What differs between two equal writes: the id counts every project's rows (`_created_id`),
# and the time is the clock's.
NOT_COMPARED = {"id", "created_at"}


def _rows(path) -> Counter:
    """Every row of every table but those of the search index, without `NOT_COMPARED`."""
    rows = Counter()
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'"
                                     ).fetchall():
            if "_fts" not in table:
                rows.update((table, *((name, row[name]) for name in row.keys()
                                      if name not in NOT_COMPARED))
                            for row in conn.execute(f"SELECT * FROM {table}"))
    return rows


@pytest.fixture
def send(tmp_path, env, monkeypatch):
    """`send(route, ask, scope, hidden=…)`: the `Answer` to one request, by a user with that
    scope, to a fresh copy of the database with or without the hidden project."""
    for name, corpus in (("missing", WITHOUT_HIDDEN), ("hidden", WITHOUT_HIDDEN + HIDDEN)):
        conn = db.init_db(str(tmp_path / f"{name}.db"))
        conn.executescript(corpus)
        conn.close()
    # The handler's 500 is an answer here, not an exception of the test. `/api` reads the
    # token and `/ui` the cookie, each only its own.
    client = TestClient(app, raise_server_exceptions=False,
                        headers={"Authorization": f"Bearer {TOKEN}",
                                 "Cookie": f"{ui_auth.SESSION_COOKIE}={SESSION}",
                                 "X-Loom-Source": "cli"})    # so that a read is recorded
    copies = iter(range(1000))

    def _send(route, ask, scope, *, hidden):
        method, path = route
        copy = tmp_path / f"copy{next(copies)}.db"
        shutil.copy(tmp_path / ("hidden.db" if hidden else "missing.db"), copy)
        monkeypatch.setenv("LOOM_DB", str(copy))
        monkeypatch.setattr(access, "scope", lambda conn, request, action: scope)
        before = _rows(copy)
        # `{entry_id:int}` is the route's template: the converter is no part of the address.
        response = client.request(method, re.sub(r":int\}", "}", path).format(**ask.ids),
                                  params=ask.query, json=ask.body)
        page = response.headers["content-type"].startswith("text/html")
        return Answer(response.status_code,
                      response.text if page else json.loads(response.content),
                      dict(response.headers), _rows(copy) - before)

    return _send


PROJECT_ROUTES = [route for route, kind in ROUTES.items() if kind.startswith("project:")]
each_project_route = pytest.mark.parametrize("route", PROJECT_ROUTES, ids=" ".join)


def test_every_case_is_of_a_project_route_of_the_table():
    assert set(CASES) == set(PROJECT_ROUTES)


@each_project_route
def test_a_hidden_project_answers_as_a_missing_one(send, route):
    assert CASES.get(route), f"no case for {route}: add requests that name a hidden project"
    for ask in CASES[route]:
        hidden = send(route, ask, VISIBLE, hidden=True)
        missing = send(route, ask, VISIBLE, hidden=False)
        if ask.known is None:
            assert hidden == missing, ask
            assert hidden[0] < 500, ask    # two equal faults would say nothing
        else:
            KNOWN[ask.known](hidden, missing)
            # The length follows the body, which is what is known to differ.
            assert ({**hidden.headers, "content-length": None}
                    == {**missing.headers, "content-length": None}), ask


@pytest.mark.parametrize("route", [route for route in PROJECT_ROUTES
                                   if route[1].startswith("/ui/")], ids=" ".join)
def test_head_of_a_page_answers_for_a_hidden_project_as_for_a_missing_one(send, route):
    """The pages answer `HEAD` too, and a handler could treat it in another way."""
    head = ("HEAD", route[1])
    for ask in CASES[route]:
        hidden = send(head, ask, VISIBLE, hidden=True)
        assert hidden == send(head, ask, VISIBLE, hidden=False), ask
        assert hidden.status == send(route, ask, VISIBLE, hidden=True).status, ask


def _reaches_the_hidden_project(send, route, ask) -> bool:
    everything = send(route, ask, access.EVERYTHING, hidden=True)
    return everything[:2] != send(route, ask, VISIBLE, hidden=True)[:2]


@each_project_route
def test_the_cases_of_a_route_reach_the_hidden_project(send, route):
    """The control: with everything in scope, some case of the route is answered otherwise.
    Without it, requests that never touch project 2 would pass the test above."""
    assert any(_reaches_the_hidden_project(send, route, ask) for ask in CASES[route])


@each_project_route
def test_each_query_parameter_of_a_route_is_sent_to_the_hidden_project(send, route):
    """The same control for one parameter: a handler can treat a request that carries it in
    another way."""
    for parameter in _routes()[route].dependant.query_params:
        assert any(parameter.alias in ask.query and _reaches_the_hidden_project(send, route, ask)
                   for ask in CASES[route]), f"no case for ?{parameter.alias}="


def test_each_tab_of_the_project_page_is_sent_to_both_projects():
    sent = {(ask.ids["project_id"], ask.query.get("tab"))
            for ask in CASES["GET", "/ui/projects/{project_id:int}"]}
    assert {(project_id, tab) for project_id in (1, 2) for tab, _ in ui_pages.TABS} <= sent


@each_project_route
def test_every_query_of_a_route_gets_the_scope_its_handler_asked_for(send, route, monkeypatch):
    """Some answers cannot show a wrong scope: once the project of a listing is known to be
    in scope, reading its items with `EVERYTHING` gives the same items. So look at the scope
    that each query applies."""
    applied, where = [], access.Scope.where

    def _where(self, column):
        applied.append(self)
        return where(self, column)

    monkeypatch.setattr(access.Scope, "where", _where)
    for ask in CASES[route]:
        applied.clear()
        send(route, ask, VISIBLE, hidden=True)
        assert applied and all(scope is VISIBLE for scope in applied), ask
