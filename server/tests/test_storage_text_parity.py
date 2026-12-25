"""Any text the API accepts is stored, found and told apart, on SQLite and on PostgreSQL.

Two kinds of text are the subject (DESIGN §6.5): text that holds U+0000, or U+0001 next to
it, and a unique key of a megabyte. Each test sends the same requests to a real server on
each store. ``plain`` is the control: the same requests with ordinary text.

Expected values are literals or the text that was sent. No test knows how a store writes the
text down, and none compares one store's answer with the other's. For a query the literals
are FTS5's reading, which is the API's: an expression ends at its first U+0000.

A failure prints the length and the digest of a text, never the text (:func:`_brief`).
"""
from __future__ import annotations

import hashlib
import itertools
import random
import re
import subprocess
from contextlib import contextmanager
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from server.tests import pg_support
from server.tests.pg_support import Secret
from server.tests.test_storage_parity import (
    BACKENDS, FUTURE, PUBLIC_URL, _bearer, _container_on, _deploy, _entries, _entry, _items,
    _race, _register, _sign_in)

# No pattern, so no store can make it short by compressing it.
_MEGABYTE = "".join(random.Random(28).choices("0123456789abcdef", k=999_999))
# Each text with a sibling that differs in the last character only.
TEXTS = {name: (Secret(text), Secret(sibling)) for name, (text, sibling) in {
    "plain": ("ordinary text a", "ordinary text b"),
    "u0001": ("one\x01two\x01\x01", "one\x01two\x01\x02"),
    "nul": ("one\x00two\x00", "one\x00two\x01"),
    "mixed": ("\x01\x01\x00\x02é🙂\x00\x01", "\x01\x01\x00\x02é🙂\x00\x02"),
    "megabyte": (_MEGABYTE + "a", _MEGABYTE + "b"),
}.items()}
# The keys that take a caller's text over the JSON API, and the code of a repeat.
KEYS = {"remote": "already_registered", "path": "already_registered",
        "hostname": "already_registered", "content_hash": "duplicate_entry"}

each_text = pytest.mark.parametrize("name", TEXTS)
each_key = pytest.mark.parametrize("key", KEYS)


def _brief(value):
    """``value`` with every long or unprintable text as its length and digest."""
    if isinstance(value, dict):
        return {key: _brief(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_brief(item) for item in value]
    if isinstance(value, str) and (len(value) > 60 or not value.isprintable()):
        return f"<{len(value)} characters, {hashlib.sha256(value.encode()).hexdigest()[:16]}>"
    return value


def _said(response, status: int = 201, error: str | None = None) -> dict:
    body = response.json()
    code = body.get("error")
    assert (response.status_code, code) == (status, error)
    return body


# --------------------------------------------------------------------------- #
# A team on a running server                                                   #
# --------------------------------------------------------------------------- #
@contextmanager
def _serve(deployed, ana: dict):
    """The running server, with the bearer and the browser of ana, an admin."""
    with deployed.serve() as client:
        # A connection for each request: the server closes one after a 500, and the request
        # that came next on it would fail for that and hide the status it was sent for.
        client.headers["Connection"] = "close"
        browser = _sign_in(client, ana)
        home = client.get("/ui/", headers=browser).text
        yield SimpleNamespace(
            client=client, ana=ana, deployment=deployed,
            browser={**browser, "Origin": PUBLIC_URL},
            csrf=re.search(r'name="csrf" value="([^"]+)"', home)[1])


def _add_ana(deployed) -> dict:
    ana = deployed.add_user("ana")
    deployed.admin("promote", "--email", "ana@example.test")
    return ana


@pytest.fixture(scope="module", params=BACKENDS)
def team(request, tmp_path_factory):
    with _deploy(request.param, tmp_path_factory.mktemp("text")) as deployed:
        with _serve(deployed, _add_ana(deployed)) as served:
            yield served


@pytest.fixture
def topic(team) -> str:
    """A project of the test's own; its name also keeps the test's keys apart."""
    name = f"t{uuid4().hex[:12]}"
    _register(team.client, team.ana, name)
    return name


def _claim(team, topic: str, key: str, text: str):
    """Ask for ``text`` as a unique key: a project's, or an entry's."""
    if key == "content_hash":
        route, body = "entries", _entry(topic, "claim", "claimed",
                                        content_hash=f"{topic}/{text}")
    else:
        route, body = "projects", {
            "remote": {"remote_url": f"https://git.example.test/{topic}/{text}"},
            "path": {"hostname": "laptop", "path": f"/{topic}/{text}"},
            "hostname": {"hostname": text, "path": f"/{topic}"}}[key]
    return team.client.post(f"/api/{route}", headers=team.ana, json=body)


def _invite(team, email: str, **name):
    return team.client.post("/ui/admin/users/invite", headers=team.browser, data={
        "csrf": team.csrf, "role": "member", "email": email, **name})


def _join(team, invited) -> tuple[int, dict]:
    """Redeem the invitation: the person's id, and who the server says they are."""
    assert invited.status_code == 200
    code = re.search(r"/ui/join#code=([\w-]+)</code>", invited.text)[1]
    joined = _said(team.client.post("/api/enroll", json={"code": code, "device_name": "laptop"}))
    me = _said(team.client.get("/api/me", headers=_bearer(joined["token"])), 200)
    return joined["user"]["id"], {"name": me["name"], "email": me["email"]}


# --------------------------------------------------------------------------- #
# Unique keys                                                                  #
# --------------------------------------------------------------------------- #
@each_key
@each_text
def test_a_key_is_taken_once_and_its_sibling_is_another(team, topic, key, name):
    text, sibling = TEXTS[name]
    first = _said(_claim(team, topic, key, text))["id"]
    _said(_claim(team, topic, key, text), 409, KEYS[key])
    second = _said(_claim(team, topic, key, sibling))["id"]
    assert first != second
    for taken, owner in ((text, first), (sibling, second)):
        refused = _said(_claim(team, topic, key, taken), 409, KEYS[key])
        if key != "content_hash":
            assert refused["project"]["id"] == owner


@each_key
def test_every_short_text_is_a_key_of_its_own(team, topic, key):
    """All 84 texts of one to three characters out of four, the two subjects among them: a
    store that writes two of them down alike refuses the second one."""
    texts = ["".join(some) for size in (1, 2, 3)
             for some in itertools.product("\x00\x01\x02a", repeat=size)]
    for expected in (201, 409):
        answers = {text.encode().hex(" "): _claim(team, topic, key, text).status_code
                   for text in texts}
        wrong = {text: status for text, status in answers.items() if status != expected}
        assert (len(answers), wrong) == (84, {})


@each_key
@pytest.mark.parametrize("name", ["plain", "nul", "megabyte"])
def test_of_simultaneous_claims_each_key_goes_to_one(team, topic, key, name):
    pair = TEXTS[name]
    answers = _race(8, lambda n: _claim(team, topic, key, pair[n % 2]))
    for own in (answers[0::2], answers[1::2]):
        assert sorted(answer.status_code for answer in own) == [201, 409, 409, 409]
        assert {answer.json().get("error") for answer in own} == {None, KEYS[key]}
    assert len({answer.json()["id"] for answer in answers if answer.status_code == 201}) == 2


@each_text
def test_an_email_is_one_person_and_comes_back_exact(team, topic, name):
    text, sibling = (Secret(f"{topic}@{text}") for text in TEXTS[name])
    first, me = _join(team, _invite(team, text, name=text))
    assert _brief(me) == _brief({"name": text, "email": text})
    # Without a name only a person the server knows can be invited.
    assert _join(team, _invite(team, text))[0] == first
    assert _invite(team, sibling).status_code == 400
    second, me = _join(team, _invite(team, sibling, name="sibling"))
    assert _brief(me) == _brief({"name": "sibling", "email": sibling})
    assert first != second


@pytest.mark.parametrize("name", ["plain", "u0001", "megabyte"])
def test_the_admin_command_knows_an_email_it_has_added(team, topic, name):
    # An argument cannot hold U+0000, and Linux takes at most 128 KiB in one.
    text, sibling = (Secret(f"{topic}@{text[-100_000:]}") for text in TEXTS[name])

    def status(command, email, *more):
        return team.deployment.try_admin(command, "--email", email, *more).returncode

    assert status("adduser", text, "--name", "first") == 0
    assert status("adduser", text, "--name", "again") == 1
    assert status("promote", sibling) == 1
    assert status("adduser", sibling, "--name", "sibling") == 0
    assert status("promote", text) == 0


# --------------------------------------------------------------------------- #
# Text that comes back                                                         #
# --------------------------------------------------------------------------- #
def _assert_projects(team, topic: str, remotes: dict, paths: dict) -> None:
    """``remotes`` and ``paths``: the text each project id was registered with."""
    listed = {project["id"]: (project["canonical_remote"], project["name"]) for project in
              _said(team.client.get("/api/projects", headers=team.ana), 200)["projects"]}
    assert _brief({project: listed[project] for project in (*remotes, *paths)}) == _brief({
        **{project: (f"git.example.test/{topic}/{text}", text)
           for project, text in remotes.items()},
        **{project: (None, text) for project, text in paths.items()}})


@each_text
def test_a_project_comes_back_exact(team, topic, name):
    remotes = {_said(_claim(team, topic, "remote", text))["id"]: text for text in TEXTS[name]}
    paths = {_said(_claim(team, topic, "path", text))["id"]: text for text in TEXTS[name]}
    _assert_projects(team, topic, remotes, paths)
    if name != "megabyte":      # longer than the request line an HTTP server takes
        for project, text in remotes.items():
            found = _said(team.client.get("/api/projects", headers=team.ana, params={
                "remote": f"git@git.example.test:{topic}/{text}.git"}), 200)["project"]
            assert found["id"] == project


def _write_entries(team, topic: str, name: str) -> list[int]:
    """Two entries, the text and its sibling in every field but the key, and a link."""
    ids = []
    for number, text in enumerate(TEXTS[name]):
        line = f"- [fact] {text}"
        ids.append(_said(team.client.post("/api/entries", headers=team.ana, json=_entry(
            topic, text, f"{line}\nend", [("fact", line)], content_hash=f"{topic} {number}",
            covered_from=text, covered_to=text, model=text, prompt_version=text,
            extract=text[-1000:])))["id"])
    _said(team.client.post("/api/links", headers=team.ana, json={
        "from_entry": ids[1], "to_entry": ids[0], "kind": "supersedes",
        "rationale": TEXTS[name][0][-1000:]}))
    return ids


def _assert_entries(team, project: int, ids: list[int], name: str) -> None:
    listed = _entries(team.client, team.ana, project)["entries"]
    assert _brief([[e["id"], e["session_id"], e["covered_from"], e["covered_to"],
                    e["content_md"], e["status"]] for e in listed]) == _brief([
        [entry, text, text, text, f"- [fact] {text}\nend", status] for entry, text, status in
        zip(ids[::-1], TEXTS[name][::-1], ("current", "superseded"))])
    assert _brief([link["rationale"] for link in listed[0]["links_out"]]) == _brief(
        [TEXTS[name][0][-1000:]])
    stored = _items(team.client, team.ana, project, *ids)
    assert _brief([[i["entry_id"], i["text_md"]] for i in stored]) == _brief(
        [[entry, f"- [fact] {text}"] for entry, text in zip(ids, TEXTS[name])])
    for entry, text in zip(ids, TEXTS[name]):
        extract = _said(team.client.get(f"/api/entries/{entry}/extract", headers=team.ana), 200)
        assert _brief(extract["extract"]) == _brief(text[-1000:])


def _project_id(team, topic: str) -> int:
    return _said(team.client.get("/api/projects", headers=team.ana, params={
        "remote": f"github.com/example/{topic}"}), 200)["project"]["id"]


@each_text
def test_an_entry_comes_back_exact(team, topic, name):
    ids = _write_entries(team, topic, name)
    _assert_entries(team, _project_id(team, topic), ids, name)


# --------------------------------------------------------------------------- #
# Search                                                                       #
# --------------------------------------------------------------------------- #
WORDS = {"both": "alpha beta", "one": "alpha only", "none": "gamma"}


@pytest.fixture(scope="module")
def words(team):
    """Ordinary entries, each with one item, so that only the query is unusual."""
    project = _register(team.client, team.ana, "words")
    ids = {_said(team.client.post("/api/entries", headers=team.ana, json=_entry(
        "words", name, text, [("fact", text)])))["id"]: name for name, text in WORDS.items()}
    return SimpleNamespace(project=project, ids=ids)


@pytest.mark.parametrize("q, found", [
    # What follows the first U+0000 is not read, whether or not it is well formed.
    ("alph*\x00 gamma", "both one"),
    ('"alpha beta"\x00', "both"),
    ('alpha NOT beta\x00 "', "one"),
    ("gamma OR beta\x00 OR only\x00", "both none"),
    # An expression that is cut in the middle is malformed. Bare words are quoted, so a
    # U+0000 in one of them cuts its quotes.
    ("\x00", None),
    ("alpha\x00", None),
    ("alpha\x00beta", None),
    ('"alpha\x00beta"', None),
    ("\x00alph*", None),
    ("(alpha\x00)", None),
    ('"alpha" AND \x00 gamma', None),
    # U+0001 is a separator like any other, and no part of the grammar.
    ("alpha\x01beta", "both"),
    ('"alpha\x01beta"', "both"),
    ("(alpha \x01 beta)", None),
])
def test_a_query_with_a_control_character(team, words, q, found):
    route = f"/api/projects/{words.project}"
    entries = team.client.get(f"{route}/entries", headers=team.ana, params={"q": q})
    marked = team.client.get(f"{route}/items", headers=team.ana, params={
        "q": q, "entry_ids": ",".join(map(str, words.ids))})
    if found is None:
        _said(entries, 422, "invalid_query")
        _said(marked, 422, "invalid_query")
        return
    assert sorted(words.ids[e["id"]] for e in _said(entries, 200)["entries"]) == found.split()
    assert sorted(words.ids[i["entry_id"]] for i in _said(marked, 200)["items"]
                  if i["match"]) == found.split()


@pytest.mark.parametrize("q", ["alph*", "alph*\x00 gamma"], ids=["plain", "nul"])
def test_a_recall_is_counted_whatever_its_query_holds(team, words, q):
    def recalls():
        return _said(team.client.get("/api/stats", headers=team.ana), 200)["recalls"]["skill"]

    before = recalls()
    _entries(team.client, {**team.ana, "X-Loom-Source": "skill"}, words.project, q=q)
    assert recalls() == before + 1


@pytest.mark.parametrize("mark", [" ", "\x01", "\x00", "\x01\x00\x02"],
                         ids=["plain", "u0001", "nul", "mixed"])
def test_the_same_entries_are_eligible_before_the_page_is_cut(team, topic, mark):
    """``mark`` stands between words, where it separates them as a space does."""
    client, ana, project = team.client, team.ana, _project_id(team, topic)
    texts = [f"alpha{mark}beta", f"beta{mark}alpha", f"{mark}alpha{mark}beta{mark}", "alphabeta",
             f"gamma alpha{mark}{mark}beta"]
    ids = [_said(client.post("/api/entries", headers=ana, json=_entry(
        topic, f"{topic} {number}", text, [("task" if number == 4 else "fact", text)])))["id"]
        for number, text in enumerate(texts)]
    elsewhere = f"{topic}-elsewhere"
    _register(client, ana, elsewhere)
    _said(client.post("/api/entries", headers=ana, json=_entry(
        elsewhere, elsewhere, texts[0], [("fact", texts[0])])))

    def eligible(limit=100, **params):
        """Which texts are on the page, and whether there are more."""
        page = _entries(client, ana, project, limit=limit, **params)
        return sorted(ids.index(e["id"]) for e in page["entries"]), page["has_more"]

    phrase = '"alpha beta"'
    assert eligible(q="alpha beta") == ([0, 1, 2, 4], False)
    assert eligible(q=phrase) == ([0, 2, 4], False)
    assert eligible(q="alphabeta") == ([3], False)
    assert eligible(q=phrase, type="fact") == ([0, 2], False)
    assert eligible(q=phrase, since=FUTURE) == ([], False)
    # As many as fit is all of them; one fewer is a cut page of eligible entries only.
    assert eligible(q=phrase, limit=3) == ([0, 2, 4], False)
    cut, more = eligible(q=phrase, limit=2)
    assert (len(cut), set(cut) < {0, 2, 4}, more) == (2, True, True)
    assert eligible(q=phrase, type="fact", limit=2) == ([0, 2], False)
    assert eligible(limit=2) == ([3, 4], True)
    assert [i["match"] for i in _items(client, ana, project, *ids, q=phrase)] == [
        True, False, True, False, True]


# --------------------------------------------------------------------------- #
# Dump and restore                                                             #
# --------------------------------------------------------------------------- #
def _in_container(url: str, *command: str, data: bytes | None = None) -> bytes:
    """One of the image's own tools, as the database's owner over the local socket."""
    done = subprocess.run(
        ["docker", "--host", pg_support.local_endpoint(), "exec", "-i",
         _container_on(urlsplit(url).port), *command, "--username=loom", "--dbname=loom"],
        input=data, capture_output=True, timeout=120)
    # Not the tool's message: it can quote a row.
    assert done.returncode == 0, f"{command[0]} failed"
    return done.stdout


@each_text
def test_a_dump_restored_into_a_new_database_serves_and_refuses_the_same(tmp_path, name):
    text, sibling = TEXTS[name]
    topic, keys = "moved", "moved-keys"
    for folder in ("old", "new"):
        (tmp_path / folder).mkdir()

    def claim(team, key, wanted):
        return _claim(team, keys if key == "content_hash" else topic, key, wanted)

    def assert_served(team):
        _assert_projects(team, topic, {taken["remote"]: text}, {taken["path"]: text})
        _assert_entries(team, project, ids, name)
        for q in ("end", '"fact" end'):
            hits = _entries(team.client, team.ana, project, q=q)["entries"]
            assert sorted(e["id"] for e in hits) == ids

    with _deploy("postgresql", tmp_path / "old") as old:
        ana = _add_ana(old)
        with _serve(old, ana) as team:
            project = _register(team.client, ana, topic)
            _register(team.client, ana, keys)
            ids = _write_entries(team, topic, name)
            taken = {key: _said(claim(team, key, text))["id"] for key in KEYS}
            person, _ = _join(team, _invite(team, f"person@{text}", name=text))
            assert_served(team)
        dump = _in_container(old.settings["LOOM_DATABASE_URL"], "pg_dump", "--format=custom")

    # The first server is gone: the second one has the dump and nothing else.
    with _deploy("postgresql", tmp_path / "new") as new:
        _in_container(new.settings["LOOM_DATABASE_URL"], "pg_restore", "--exit-on-error",
                      data=dump)
        with _serve(new, ana) as team:
            assert_served(team)
            for key, code in KEYS.items():
                _said(claim(team, key, text), 409, code)
                assert _said(claim(team, key, sibling))["id"] > taken[key]
            again, me = _join(team, _invite(team, f"person@{text}"))
            assert (again, _brief(me)) == (
                person, _brief({"name": text, "email": f"person@{text}"}))
            assert _invite(team, f"person@{sibling}").status_code == 400
