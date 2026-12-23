"""D25 — over HTTP, a project outside the scope answers what a missing project answers.

`access.scope` is patched to answer `only({1})`. Each request of `CASES` is then sent twice:
to a database that holds project 2, and to one where project 2 was never created. The two
answers must be equal, status and body. It is the same request with the same ids, so the
comparison needs no rewriting of either answer.

The routes come from the table in `test_route_table.py`: a new `project:<action>` row with no
case here fails. `KNOWN` holds the three answers that do differ, with the reason of each.
"""
import json
import shutil
from dataclasses import dataclass, field

import pytest
from fastapi.testclient import TestClient
from test_route_table import ROUTES

from server import access, db
from server.app import app

TOKEN = "token-of-dev1"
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
INSERT INTO recall_events (user_id, project_id, source, query, result_count, created_at)
VALUES (1, 1, 'skill', 'webhook', 2, '2026-03-02T00:00:00Z');
INSERT INTO recall_feedback (user_id, project_id, item_id, verdict, note, feedback_hash,
                             created_at) VALUES
  (1, 1, 11, 'useful', 'n', 'f1', '2026-03-03T00:00:00Z');
"""
# Only in the database with the hidden project. `x'...'` is zlib.compress(b"said").
HIDDEN = """
INSERT INTO projects (id, canonical_remote, name, created_by, created_at) VALUES
  (2, 'github.com/acme/hidden', 'hidden', 2, '2026-01-02T00:00:00Z');
INSERT INTO project_paths (project_id, user_id, path, hostname, created_at) VALUES
  (2, 1, '/src/hidden', 'laptop', '2026-01-02T00:00:00Z');
INSERT INTO entries (id, project_id, user_id, session_id, content_md, content_hash,
                     created_at) VALUES
  (3, 2, 2, 's3', 'webhook retries of the hidden project', 'c3', '2026-02-03T00:00:00Z'),
  (4, 2, 2, 's4', 'webhook deadline of the hidden project', 'c4', '2026-02-04T00:00:00Z');
INSERT INTO entry_extracts (entry_id, body, chars, created_at) VALUES
  (3, x'789c2b4ecc4c0100042901a2', 4, '2026-02-03T00:00:00Z');
INSERT INTO entry_items (id, entry_id, ordinal, item_type, labelled, text_md) VALUES
  (31, 3, 1, 'decision', 1, 'webhook retries'), (41, 4, 1, 'fact', 1, 'webhook deadline');
INSERT INTO item_links (id, from_item, to_item, kind, created_by, created_at, revoked_at,
                        revoked_by, revoke_reason) VALUES
  (1, 41, 31, 'supersedes', 2, '2026-03-01T00:00:00Z', NULL, NULL, NULL),
  (2, 41, 31, 'duplicates', 2, '2026-03-01T00:00:00Z', '2026-03-02T00:00:00Z', 2, 'wrong');
INSERT INTO recall_events (user_id, project_id, source, query, result_count, created_at)
VALUES (2, 2, 'cli', NULL, 2, '2026-03-02T00:00:00Z');
INSERT INTO recall_feedback (user_id, project_id, item_id, verdict, note, feedback_hash,
                             created_at) VALUES
  (2, 2, 31, 'useful', 'n', 'f2', '2026-03-03T00:00:00Z');
"""


@dataclass(frozen=True)
class Ask:
    """One request to the route of its row; `known` names the entry of `KNOWN` it meets."""
    ids: dict = field(default_factory=dict)
    query: dict = field(default_factory=dict)
    body: dict | None = None
    known: str | None = None


def _entry(remote: str, content_hash: str, content_md: str = "Work") -> dict:
    return {"project_remote": remote, "session_id": "s9", "content_md": content_md,
            "content_hash": content_hash}


def _link(newer: int, older: int) -> dict:
    return {"from_entry": newer, "to_entry": older, "kind": "duplicates"}


def _item_link(newer: str, older: str) -> dict:
    return {"from": newer, "to": older, "kind": "duplicates"}


def _feedback(project_id: int, item: str) -> dict:
    return {"project_id": project_id, "item": item, "verdict": "useful", "note": "n"}


CASES = {
    ("GET", "/api/projects"): [
        Ask(), Ask(query={"remote": "github.com/acme/hidden"})],
    ("POST", "/api/projects"): [
        Ask(body={"remote_url": "github.com/acme/visible"}),
        Ask(body={"remote_url": "github.com/acme/hidden"}, known="registration"),
        Ask(body={"path": "/src/hidden", "hostname": "laptop"}, known="registration")],
    ("POST", "/api/entries"): [
        Ask(body=_entry("github.com/acme/hidden", "new")),
        Ask(body=_entry("github.com/acme/hidden", "c3")),
        Ask(body=_entry("github.com/acme/hidden", "new", "---\ntype: digest\n---\n\n# Now\n")),
        Ask(body=_entry("github.com/acme/visible", "c3"), known="duplicate_entry")],
    ("GET", "/api/entries/{entry_id}/extract"): [
        Ask({"entry_id": 3}), Ask({"entry_id": 4})],
    ("POST", "/api/links"): [
        Ask(body=_link(4, 3)), Ask(body=_link(4, 1)), Ask(body=_link(2, 3))],
    ("POST", "/api/item-links"): [
        Ask(body=_item_link("4.1", "3.1")), Ask(body=_item_link("4.1", "1.1")),
        Ask(body=_item_link("2.1", "3.1"))],
    ("POST", "/api/item-links/{link_id}/revoke"): [
        Ask({"link_id": 1}, body={"reason": "wrong"}),
        Ask({"link_id": 2}, body={"reason": "wrong"})],    # already revoked
    ("POST", "/api/feedback"): [
        Ask(body=_feedback(2, "3.1")), Ask(body=_feedback(1, "3.1")),
        Ask(body=_feedback(2, "1.1"))],
    ("GET", "/api/stats"): [
        Ask(), Ask(query={"since": "2026-03-01"})],
    ("GET", "/api/projects/{project_id}/items"): [
        Ask({"project_id": 2}, {"entry_ids": "3,4"}),
        Ask({"project_id": 2}, {"entry_ids": "3", "q": '"unbalanced'}),
        Ask({"project_id": 1}, {"entry_ids": "1,2,3,4"}),
        Ask({"project_id": 1}, {"entry_ids": "1,2,3,4", "q": "retries"})],
    ("GET", "/api/projects/{project_id}/entries"): [
        Ask({"project_id": 2}), Ask({"project_id": 2}, {"q": "webhook"}),
        Ask({"project_id": 2}, {"q": '"unbalanced'}), Ask({"project_id": 1}),
        Ask({"project_id": 1}, {"q": "webhook"}, known="rank"),
        Ask({"project_id": 1}, {"q": "webhook unheard", "fallback": "any_term"},
            known="rank")],
}


# --------------------------------------------------------------------------- #
# The three answers that differ                                                #
# --------------------------------------------------------------------------- #
def _registration(hidden, missing):
    """A remote, or a path of one machine, belongs to one project of the whole server. The
    lookup that would name that project finds none in scope, the insert meets the unique
    constraint, and the answer is the generic fault. It names no project, but a remote that
    nobody registered is created."""
    assert hidden == (500, {"error": "internal_error",
                            "detail": "The server could not complete the request."})
    assert missing[0] == 201


def _duplicate_entry(hidden, missing):
    """`content_hash` is unique across all projects, which is what makes an upload
    idempotent. An entry sent to a project in scope with the hash of an entry outside it is
    a duplicate, so the answer says that some project holds that content."""
    assert hidden == (409, {"error": "duplicate_entry",
                            "detail": "An entry with this content_hash already exists"})
    assert missing[0] == 201


def _rank(hidden, missing):
    """`bm25` weighs a word by its frequency in the whole index, and the index holds every
    project. The hits, their order and every other field are the same; the number is not."""
    def split(answer):
        status, body = answer
        ranks = [entry.pop("rank") for entry in body["entries"]]
        return (status, body), ranks

    (hidden, hidden_ranks), (missing, missing_ranks) = split(hidden), split(missing)
    assert hidden == missing and hidden[0] == 200
    assert len(hidden_ranks) == len(missing_ranks) == 2
    assert hidden_ranks != missing_ranks


KNOWN = {"registration": _registration, "duplicate_entry": _duplicate_entry, "rank": _rank}


def test_exactly_three_answers_are_known_to_differ():
    assert {(route, ask.known) for route, asks in CASES.items() for ask in asks
            if ask.known is not None} == {
        (("POST", "/api/projects"), "registration"),
        (("POST", "/api/entries"), "duplicate_entry"),
        (("GET", "/api/projects/{project_id}/entries"), "rank"),
    }
    assert set(KNOWN) == {"registration", "duplicate_entry", "rank"}


# --------------------------------------------------------------------------- #
# The requests                                                                 #
# --------------------------------------------------------------------------- #
@pytest.fixture
def send(tmp_path, env, monkeypatch):
    """`send(route, ask, scope, hidden=…)`: the (status, body) of one request, by a user
    with that scope, to a fresh copy of the database with or without the hidden project."""
    for name, corpus in (("missing", WITHOUT_HIDDEN), ("hidden", WITHOUT_HIDDEN + HIDDEN)):
        conn = db.init_db(str(tmp_path / f"{name}.db"))
        conn.executescript(corpus)
        conn.close()
    # The handler's 500 is an answer here, not an exception of the test.
    client = TestClient(app, raise_server_exceptions=False,
                        headers={"Authorization": f"Bearer {TOKEN}"})
    copies = iter(range(1000))

    def _send(route, ask, scope, *, hidden):
        method, path = route
        copy = tmp_path / f"copy{next(copies)}.db"
        shutil.copy(tmp_path / ("hidden.db" if hidden else "missing.db"), copy)
        monkeypatch.setenv("LOOM_DB", str(copy))
        monkeypatch.setattr(access, "scope", lambda conn, request, action: scope)
        response = client.request(method, path.format(**ask.ids), params=ask.query,
                                  json=ask.body)
        return response.status_code, json.loads(response.content)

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


@each_project_route
def test_the_cases_of_a_route_reach_the_hidden_project(send, route):
    """The control: with everything in scope, some case of the route is answered otherwise.
    Without it, requests that never touch project 2 would pass the test above."""
    assert any(send(route, ask, access.EVERYTHING, hidden=True)
               != send(route, ask, VISIBLE, hidden=True) for ask in CASES[route])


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
