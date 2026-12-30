"""One server, two stores: what a user or an operator sees is the same on both.

The suite runs the real processes, ``uvicorn server.app:app`` and ``python -m
server.admin``, with nothing but an operator's environment, and speaks to them over HTTP
and the command line; only a scope (D25), which no request can narrow, is given in Python.
Each behaviour is one test with a SQLite leg and a PostgreSQL leg.
Every expected value is a literal, never the other store's answer: two stores that are
wrong in the same way must not agree with each other into a green run.

Two things may differ, and no test here asks for them: the ``rank`` numbers with the order
they give to similar entries, and gaps between ids.

A server that ignored its settings would answer all of this from a SQLite file in its
working directory, so :class:`Deployment` checks after every process which SQLite files
exist: the configured one, or none at all.
"""
from __future__ import annotations

import os
import re
import socket
import subprocess
import sys
import time
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from html import unescape
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx
import pytest

from server import access, db, items, search
from server.tests import pg_support
from server.tests.pg_support import Secret, postgres

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKENDS = ("sqlite", "postgresql")
PUBLIC_URL = "https://loom.example.test"
PAST, FUTURE = "2020-01-01T00:00:00Z", "2999-01-01T00:00:00Z"


# --------------------------------------------------------------------------- #
# The processes an operator runs                                               #
# --------------------------------------------------------------------------- #
class Deployment:
    """One operator configuration, and the processes started with it.

    ``settings`` is all the configuration a process gets: no ``LOOM_*`` or ``PG*`` value of
    the machine that runs the tests, and an empty home. ``sqlite_file`` is where the
    configuration puts its SQLite database, ``None`` when it asks for PostgreSQL. A setting
    that holds a URL is a :class:`Secret`, because pytest prints arguments when a test fails.
    """

    def __init__(self, root: Path, settings: dict[str, str], sqlite_file: Path | None):
        self.root, self.settings, self.sqlite_file = root, settings, sqlite_file
        self.workdir = root / "work"
        for folder in (self.workdir, root / "home"):
            folder.mkdir()

    def environment(self) -> dict[str, str]:
        return {"PATH": os.environ["PATH"], "HOME": str(self.root / "home"),
                "PYTHONPATH": str(REPO_ROOT), **self.settings}

    def _command(self, *args: str) -> dict:
        return {"args": [sys.executable, "-m", *args], "cwd": self.workdir,
                "env": self.environment()}

    def redact(self, text: str) -> str:
        url = self.settings.get("LOOM_DATABASE_URL")
        if url:
            for secret in (url, urlsplit(url).password):
                text = text.replace(secret, "[redacted]") if secret else text
        return text

    def check_store(self) -> None:
        found = sorted(path for path in self.root.rglob("*") if path.is_file()
                       and path.open("rb").read(15) == b"SQLite format 3")
        expected = [] if self.sqlite_file is None else [self.sqlite_file]
        assert found == expected, "the process did not use the configured store"

    def try_admin(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(**self._command("server.admin", *args), capture_output=True,
                              text=True, timeout=60)

    def admin(self, *args: str, status: int = 0) -> str:
        """Run one admin command; what it printed on stdout, or on stderr if it failed."""
        done = self.try_admin(*args)
        assert done.returncode == status, self.redact(done.stdout + done.stderr)
        self.check_store()
        return done.stderr if status else done.stdout

    def add_user(self, name: str) -> dict:
        printed = self.admin("adduser", "--name", name, "--email", f"{name}@example.test")
        return _bearer(re.search(r"^    (\S{43})$", printed, re.MULTILINE)[1])

    def try_serve(self) -> tuple[subprocess.Popen, str, Path]:
        """Start the server; return once it answers or has exited."""
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        log = self.root / "server.log"
        with log.open("w") as out:
            process = subprocess.Popen(
                **self._command("uvicorn", "server.app:app", "--host", "127.0.0.1",
                                "--port", str(port)), stdout=out, stderr=subprocess.STDOUT)
        url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 60
        try:
            while process.poll() is None and not _healthy(url):
                assert time.monotonic() < deadline, "the server neither answers nor exits"
                time.sleep(0.1)
        except BaseException:
            _stop(process)
            raise
        return process, url, log

    @contextmanager
    def serve(self) -> Generator[httpx.Client, None, None]:
        process, url, log = self.try_serve()
        try:
            assert process.poll() is None, "the server did not start"
            self.check_store()
            with httpx.Client(base_url=url, timeout=60, trust_env=False) as client:
                yield client
        except BaseException as exc:
            exc.add_note("server log:\n" + self.redact(log.read_text())[-4000:])
            raise
        finally:
            _stop(process)
        self.check_store()


def _healthy(url: str) -> bool:
    try:
        return httpx.get(f"{url}/api/health", trust_env=False).status_code == 200
    except httpx.TransportError:
        return False


def _stop(process: subprocess.Popen) -> None:
    process.terminate()
    try:
        process.wait(timeout=20)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


@contextmanager
def _deploy(backend: str, root: Path) -> Generator[Deployment, None, None]:
    common = {"LOOM_DB_BACKEND": backend, "LOOM_PUBLIC_URL": PUBLIC_URL}
    if backend == "sqlite":
        path = root / "state" / "team.db"
        path.parent.mkdir()
        yield Deployment(root, {**common, "LOOM_DB": str(path)}, path)
        return
    with postgres() as url:
        yield Deployment(root, {**common, "LOOM_DATABASE_URL": url}, None)


@pytest.fixture(params=BACKENDS)
def deployment(request, tmp_path):
    with _deploy(request.param, tmp_path) as deployed:
        yield deployed


# --------------------------------------------------------------------------- #
# What a client sends                                                          #
# --------------------------------------------------------------------------- #
def _bearer(token: str) -> dict:
    return {"Authorization": Secret(f"Bearer {token}")}


def _ok(response: httpx.Response, status: int = 200) -> dict:
    assert response.status_code == status, response.text
    return response.json()


def _refused(response: httpx.Response, status: int, code: str) -> dict:
    body = _ok(response, status)
    assert body["error"] == code
    return body


def _register(client, user: dict, name: str) -> int:
    return _ok(client.post("/api/projects", headers=user, json={
        "remote_url": f"git@github.com:example/{name}.git"}), 201)["id"]


def _entry(project: str, session: str, content: str, items=(), **more) -> dict:
    body = {"project_remote": f"https://github.com/example/{project}", "session_id": session,
            "content_md": content, "content_hash": f"hash of {session}", **more}
    if items:
        body["items"] = [{"item_type": kind, "labelled": True, "text_md": text}
                         for kind, text in items]
    return body


def _post(client, user: dict, *args, **more) -> int:
    return _ok(client.post("/api/entries", headers=user, json=_entry(*args, **more)), 201)["id"]


def _entries(client, user: dict, project: int, **params) -> dict:
    return _ok(client.get(f"/api/projects/{project}/entries", headers=user, params=params))


def _items(client, user: dict, project: int, *entries: int, **params) -> list[dict]:
    return _ok(client.get(f"/api/projects/{project}/items", headers=user, params={
        "entry_ids": ",".join(map(str, entries)), **params}))["items"]


def _race(count: int, send) -> list[httpx.Response]:
    with ThreadPoolExecutor(count) as pool:
        return list(pool.map(send, range(count)))


# --------------------------------------------------------------------------- #
# Choosing the store                                                           #
# --------------------------------------------------------------------------- #
def _assert_one_store(deployed: Deployment) -> None:
    """The admin command and the server share a store: the token one prints opens the other."""
    ana = deployed.add_user("ana")
    with deployed.serve() as client:
        assert _ok(client.get("/api/me", headers=ana))["email"] == "ana@example.test"


@pytest.mark.parametrize("settings, stored_at", [
    pytest.param({"LOOM_DB": "kept.db"}, "kept.db", id="path-alone"),
    pytest.param({"LOOM_DB_BACKEND": "sqlite", "LOOM_DB": "kept.db"}, "kept.db", id="both"),
    pytest.param({"LOOM_DB_BACKEND": "sqlite"}, "loom.db", id="backend-alone"),
])
def test_sqlite_is_chosen_by_its_path_or_by_name(tmp_path, settings, stored_at):
    _assert_one_store(Deployment(tmp_path, settings, tmp_path / "work" / stored_at))


@pytest.mark.parametrize("scheme", ["postgresql", "postgres"])
@pytest.mark.parametrize("settings", [
    pytest.param({}, id="by-default"),
    pytest.param({"LOOM_DB_BACKEND": "postgresql"}, id="by-name")])
def test_postgresql_is_the_default_and_can_be_named(tmp_path, settings, scheme):
    with postgres() as url:
        url = Secret(scheme + url.removeprefix("postgresql"))
        _assert_one_store(Deployment(tmp_path, {**settings, "LOOM_DATABASE_URL": url}, None))


def test_a_path_given_in_python_is_sqlite_whatever_the_default(tmp_path):
    deployed = Deployment(tmp_path, {}, tmp_path / "work" / "given.db")
    command = deployed._command("unused")
    command["args"] = [sys.executable, "-c",
                       "from server import db; db.init_db('given.db').close()"]
    done = subprocess.run(**command, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    deployed.check_store()


# No part of a URL may show, so every part a test makes up holds this word.
CANARY = "canary"
SECRET = f"{CANARY}-password"
# Nothing listens on port 1.
UNREACHABLE = Secret(f"postgresql://{CANARY}-user:{SECRET}@127.0.0.1:1/{CANARY}-database")


def _assert_refused(deployed: Deployment, says: str, host: str | None = None) -> None:
    """Neither process works: each exits with an error that matches ``says``, prints no
    part of the URL and touches no file. ``host`` is the URL's, where it tells one URL from
    the addresses a server prints anyway."""
    before = sorted(deployed.workdir.rglob("*"))
    password = urlsplit(deployed.settings.get("LOOM_DATABASE_URL", "")).password or SECRET
    process, _, log = deployed.try_serve()
    served = process.poll() is None
    _stop(process)
    admin = deployed.try_admin("listusers")
    assert not served, "the server started"
    assert process.returncode != 0 and admin.returncode != 0
    for output in (log.read_text(), admin.stdout + admin.stderr):
        # Bools, so that a failure does not print the output it is about.
        assert bool(password not in output), "the error shows the password"
        assert bool(CANARY not in output), "the error shows a part of the URL"
        assert bool(host is None or host not in output), "the error shows the host"
        assert bool(re.search(says, output, re.IGNORECASE)), f"no {says} in the error"
    assert bool(sorted(deployed.workdir.rglob("*")) == before), "a file was touched"


@pytest.mark.parametrize("settings, names", [
    pytest.param({}, "LOOM_DATABASE_URL", id="nothing-set"),
    pytest.param({"LOOM_DB_BACKEND": "postgresql"}, "LOOM_DATABASE_URL", id="no-url"),
    pytest.param({"LOOM_DATABASE_URL": ""}, "LOOM_DATABASE_URL", id="empty-url"),
    pytest.param({"LOOM_DATABASE_URL": "  "}, "LOOM_DATABASE_URL", id="blank-url"),
    pytest.param({"LOOM_DB": ""}, "LOOM_DB", id="empty-path"),
    pytest.param({"LOOM_DB_BACKEND": "sqlite", "LOOM_DB": " "}, "LOOM_DB", id="blank-path"),
    pytest.param({"LOOM_DB_BACKEND": "", "LOOM_DATABASE_URL": UNREACHABLE},
                 "LOOM_DB_BACKEND", id="empty-backend"),
    pytest.param({"LOOM_DB_BACKEND": "mysql", "LOOM_DATABASE_URL": UNREACHABLE},
                 "LOOM_DB_BACKEND", id="unknown-backend"),
    pytest.param({"LOOM_DATABASE_URL": Secret(UNREACHABLE.replace("postgresql", "mysql"))},
                 "LOOM_DATABASE_URL", id="another-scheme"),
    pytest.param({"LOOM_DATABASE_URL": Secret(UNREACHABLE.replace(":1/", ":port/"))},
                 "LOOM_DATABASE_URL", id="malformed-url"),
    pytest.param({"LOOM_DB": "kept.db", "LOOM_DATABASE_URL": UNREACHABLE},
                 "LOOM_DATABASE_URL", id="path-and-url"),
    pytest.param({"LOOM_DB_BACKEND": "sqlite", "LOOM_DATABASE_URL": UNREACHABLE},
                 "LOOM_DATABASE_URL", id="sqlite-and-url"),
    pytest.param({"LOOM_DB_BACKEND": "postgresql", "LOOM_DB": "kept.db",
                  "LOOM_DATABASE_URL": UNREACHABLE}, "LOOM_DB", id="postgresql-and-path"),
])
def test_an_ambiguous_or_incomplete_choice_stops_with_the_setting_named(
        tmp_path, settings, names):
    _assert_refused(Deployment(tmp_path, settings, None), rf"\b{names}\b")


@pytest.mark.parametrize("backend", [
    pytest.param({}, id="path-alone"),
    pytest.param({"LOOM_DB_BACKEND": "sqlite"}, id="sqlite-named")])
@pytest.mark.parametrize("scheme", ["postgresql", "postgres"])
def test_a_url_in_the_place_of_the_path_is_refused_and_never_a_file(tmp_path, backend, scheme):
    # Another loopback address, so that the host is a part that could show too.
    host = "127.0.0.99"
    url = Secret(UNREACHABLE.replace("postgresql", scheme).replace("127.0.0.1", host))
    deployed = Deployment(tmp_path, {**backend, "LOOM_DB": url}, None)
    # As a path the URL is valid, and with its folders in place SQLite would open it.
    (deployed.workdir / url).parent.mkdir(parents=True)
    _assert_refused(deployed, r"\bLOOM_DB\b", host)


def test_a_database_that_refuses_the_connection_is_an_error_without_the_password(tmp_path):
    _assert_refused(Deployment(tmp_path, {"LOOM_DATABASE_URL": UNREACHABLE}, None), "postgres")


@pytest.mark.parametrize("wrong", ["password", "database"])
def test_a_database_that_rejects_the_url_is_an_error_without_the_password(tmp_path, wrong):
    with postgres() as url:
        if wrong == "password":
            url = Secret(url.replace(urlsplit(url).password, SECRET))
        else:
            url = Secret(url.removesuffix("loom") + f"{CANARY}-database")
        _assert_refused(Deployment(tmp_path, {"LOOM_DATABASE_URL": url}, None), "postgres")


# --------------------------------------------------------------------------- #
# People and machines                                                          #
# --------------------------------------------------------------------------- #
def _people(deployed: Deployment) -> list[list[str]]:
    """``listusers`` as [active, name, role], in the order it prints."""
    lines = deployed.admin("listusers").splitlines()[1:]
    return [[*line.split()[1:3], line.split()[-1]] for line in lines]


def test_an_operator_manages_people(deployment):
    assert deployment.admin("listusers") == "(no users)\n"
    ana, bea = deployment.add_user("ana"), deployment.add_user("bea")
    assert "a user with email 'ana@example.test' already exists" in deployment.admin(
        "adduser", "--name", "other", "--email", "ana@example.test", status=1)
    assert _people(deployment) == [["yes", "ana", "member"], ["yes", "bea", "member"]]

    assert "promoted to admin" in deployment.admin("promote", "--email", "ana@example.test")
    assert "already an admin" in deployment.admin("promote", "--email", "ana@example.test")
    for command in ("demote", "deactivate"):
        assert "last_admin" in deployment.admin(command, "--email", "ana@example.test", status=1)
    assert "no user with email" in deployment.admin(
        "deactivate", "--email", "nobody@example.test", status=1)
    deployment.admin("promote", "--email", "bea@example.test")
    deployment.admin("demote", "--email", "ana@example.test")
    deployment.admin("promote", "--email", "ana@example.test")
    deployment.admin("deactivate", "--email", "bea@example.test")
    assert _people(deployment) == [["yes", "ana", "admin"], ["no", "bea", "admin"]]

    with deployment.serve() as client:
        me = _ok(client.get("/api/me", headers=ana))
        assert (me["name"], me["role"], me["device_id"]) == ("ana", "admin", None)
        assert [event["event"] for event in me["events"]] == [
            "promoted", "demoted", "promoted"]
        _refused(client.get("/api/me", headers=bea), 403, "forbidden")
        _refused(client.get("/api/me"), 401, "unauthorized")
        _refused(client.get("/api/me", headers=_bearer("unknown")), 401, "unauthorized")


def test_a_machine_enrols_renews_and_is_revoked_while_the_server_runs(deployment):
    with deployment.serve() as client:
        printed = deployment.admin("invite", "--email", "cho@example.test", "--name", "cho")
        code = printed.splitlines()[-1].removeprefix(f"{PUBLIC_URL}/ui/join#code=")
        attempts = _race(6, lambda n: client.post("/api/enroll", json={
            "code": code, "device_name": f"laptop-{n}"}))
        assert sorted(r.status_code for r in attempts) == [201, 401, 401, 401, 401, 401]
        machine = next(r.json() for r in attempts if r.status_code == 201)
        assert machine["user"]["name"] == "cho"
        first = _bearer(machine["token"])
        first_id = _ok(client.get("/api/me", headers=first))["device_id"]

        second = _bearer(_ok(client.post("/api/device-tokens/renew", headers=first), 201)["token"])
        second_id = _ok(client.get("/api/me", headers=second))["device_id"]
        assert second_id > first_id
        listed = deployment.admin("listdevices", "--email", "cho@example.test").splitlines()[1:]
        assert [int(line.split()[0]) for line in listed] == [first_id, second_id]

        assert "(2 token(s)" in deployment.admin("revokedevice", "--id", str(first_id))
        assert "no unrevoked device token" in deployment.admin(
            "revokedevice", "--id", str(first_id), status=1)
        for token in (first, second):
            _refused(client.get("/api/me", headers=token), 401, "unauthorized")
        assert deployment.admin("revoke-orphans") == "No orphaned device tokens.\n"


# --------------------------------------------------------------------------- #
# Projects and entries                                                         #
# --------------------------------------------------------------------------- #
def test_a_project_is_registered_once(deployment):
    ana, bea = deployment.add_user("ana"), deployment.add_user("bea")
    with deployment.serve() as client:
        races = _race(6, lambda n: client.post("/api/projects", headers=ana, json={
            "remote_url": "git@github.com:example/alpha.git"}))
        assert sorted(r.status_code for r in races) == [201, 409, 409, 409, 409, 409]
        created = next(r.json() for r in races if r.status_code == 201)
        alpha = created["id"]
        assert created == {"id": alpha, "canonical_remote": "github.com/example/alpha",
                           "name": "alpha", "store_extracts": True}
        again = _refused(client.post("/api/projects", headers=bea, json={
            "remote_url": "https://github.com/example/alpha"}), 409, "already_registered")
        assert (again["registered_by"], again["project"]) == ("ana", created)

        folder = {"path": "/work/día", "hostname": "laptop"}
        local = _ok(client.post("/api/projects", headers=bea, json=folder), 201)
        assert (local["canonical_remote"], local["name"]) == (None, "día")
        assert local["id"] > alpha
        assert _refused(client.post("/api/projects", headers=bea, json=folder),
                        409, "already_registered")["project"]["id"] == local["id"]
        # The path of one person is not the path of another.
        assert _ok(client.post("/api/projects", headers=ana, json=folder), 201)["id"] > local["id"]

        listed = _ok(client.get("/api/projects", headers=ana))["projects"]
        assert [(p["name"], p["created_by"]) for p in listed] == [
            ("alpha", "ana"), ("día", "bea"), ("día", "ana")]
        found = _ok(client.get("/api/projects", headers=bea, params={
            "remote": "ssh://git@github.com/example/alpha"}))["project"]
        assert (found["id"], found["store_extracts"]) == (alpha, True)
        _refused(client.get("/api/projects", headers=ana, params={
            "remote": "github.com/example/none"}), 404, "project_not_found")


def test_an_entry_is_stored_whole_and_once(deployment):
    ana = deployment.add_user("ana")
    decision, task = "- [decision] Keep **one** worker — día 1.", "- [task] Write it down."
    text = f"## Decisions\n{decision}\n{task}\n\n```sql\nSELECT '%s', $1, ?;\n```\n"
    with deployment.serve() as client:
        alpha = _register(client, ana, "alpha")
        body = _entry("alpha", "s-1", text, [("decision", decision), ("task", task)],
                      covered_from="u-1", covered_to="u-9", model="m", prompt_version="v4",
                      occurred_at="2026-07-24T12:20:15.250Z", extract="[user]: ¿qué tal? 🙂")
        first = _ok(client.post("/api/entries", headers=ana, json=body), 201)
        assert first["extract_stored"] is True
        _refused(client.post("/api/entries", headers=ana, json=body), 409, "duplicate_entry")
        _refused(client.post("/api/entries", headers=ana, json=_entry(
            "alpha", "s-bad", text, [("decision", "not in the text")])), 422, "invalid_items")
        _refused(client.post("/api/entries", headers=ana, json=_entry("none", "s-2", "x")),
                 404, "project_not_found")
        second = _post(client, ana, "alpha", "s-2", "Nothing decided.")
        assert second > first["id"]

        page = _entries(client, ana, alpha)
        assert page["has_more"] is False
        assert [e.pop("created_at")[:2] for e in page["entries"]] == ["20", "20"]
        plain = {"author": "ana", "links_in": [], "links_out": [], "status": "current"}
        assert page["entries"] == [
            {"id": second, "session_id": "s-2", "covered_from": None, "covered_to": None,
             "content_md": "Nothing decided.", **plain},
            {"id": first["id"], "session_id": "s-1", "covered_from": "u-1",
             "covered_to": "u-9", "content_md": text, "occurred_at": "2026-07-24T12:20:15Z",
             **plain}]
        shared = {"entry_id": first["id"], "labelled": True, "status": "current",
                  "links_in": [], "links_out": []}
        assert _items(client, ana, alpha, first["id"], second, type="task") == [
            {"ordinal": 1, "item_type": "decision", "text_md": decision, "match": False, **shared},
            {"ordinal": 2, "item_type": "task", "text_md": task, "match": True, **shared}]
        assert _ok(client.get(f"/api/entries/{first['id']}/extract", headers=ana)) == {
            "entry_id": first["id"], "extract": "[user]: ¿qué tal? 🙂", "chars": 19}
        _refused(client.get(f"/api/entries/{second}/extract", headers=ana),
                 404, "extract_not_found")


def test_an_id_no_row_has_is_not_found_whatever_its_size(deployment):
    ana = deployment.add_user("ana")
    with deployment.serve() as client:
        _register(client, ana, "alpha")
        entry = _post(client, ana, "alpha", "s-1", "text")
        for unknown in (2**31, 2**40, 2**62):
            for path, code in (
                    (f"/api/projects/{unknown}/entries", "project_not_found"),
                    (f"/api/projects/{unknown}/items?entry_ids=1", "project_not_found"),
                    (f"/api/entries/{unknown}/extract", "extract_not_found")):
                _refused(client.get(path, headers=ana), 404, code)
            _refused(client.post("/api/links", headers=ana, json={
                "from_entry": unknown, "to_entry": entry, "kind": "supersedes"}),
                404, "entry_not_found")
            _refused(client.post(f"/api/item-links/{unknown}/revoke", headers=ana,
                                 json={"reason": "none"}), 404, "link_not_found")


def test_simultaneous_writers_lose_nothing_and_repeat_nothing(deployment):
    ana = deployment.add_user("ana")
    with deployment.serve() as client:
        alpha = _register(client, ana, "alpha")
        same = _race(8, lambda n: client.post(
            "/api/entries", headers=ana, json=_entry("alpha", "same", "One text.")))
        assert sorted(r.status_code for r in same) == [201] + [409] * 7
        assert {r.json()["error"] for r in same if r.status_code == 409} == {"duplicate_entry"}

        item = "- [fact] Kept by every writer."
        distinct = _race(24, lambda n: client.post("/api/entries", headers=ana, json=_entry(
            "alpha", f"s-{n}", f"Writer {n}.\n{item}", [("fact", item)])))
        assert [r.status_code for r in distinct] == [201] * 24
        ids = {r.json()["id"] for r in distinct}
        assert len(ids) == 24
        stored = _entries(client, ana, alpha, limit=100)["entries"]
        assert sorted(e["session_id"] for e in stored) == sorted(
            ["same"] + [f"s-{n}" for n in range(24)])
        assert len(_items(client, ana, alpha, *ids)) == 24
        assert len(_entries(client, ana, alpha, q="kept writer", limit=100)["entries"]) == 24


def test_a_project_can_stop_keeping_extracts(deployment):
    ana = deployment.add_user("ana")
    with deployment.serve() as client:
        _register(client, ana, "alpha")
        kept = _post(client, ana, "alpha", "s-1", "text", extract="what was said")
    assert "Deleted 1 stored extract(s)." in deployment.admin(
        "extracts", "--remote", "github.com/example/alpha", "off", "--purge")
    assert "no project registered" in deployment.admin(
        "extracts", "--remote", "github.com/example/none", "off", status=1)
    with deployment.serve() as client:
        _refused(client.get(f"/api/entries/{kept}/extract", headers=ana),
                 404, "extract_not_found")
        project = _ok(client.get("/api/projects", headers=ana))["projects"][0]
        assert project["store_extracts"] is False
        later = _ok(client.post("/api/entries", headers=ana, json=_entry(
            "alpha", "s-2", "text", extract="more")), 201)
        assert later["extract_stored"] is False


# --------------------------------------------------------------------------- #
# Links, feedback and recalls                                                  #
# --------------------------------------------------------------------------- #
def test_entry_links_state_one_relation_per_pair(deployment):
    ana = deployment.add_user("ana")
    with deployment.serve() as client:
        alpha, _ = _register(client, ana, "alpha"), _register(client, ana, "beta")
        old, mid, new = (_post(client, ana, "alpha", f"s-{n}", f"text {n}") for n in range(3))
        other = _post(client, ana, "beta", "s-beta", "text")

        def link(newer, older, kind="supersedes"):
            return client.post("/api/links", headers=ana, json={
                "from_entry": newer, "to_entry": older, "kind": kind, "rationale": "changed"})

        _ok(link(mid, old), 201)
        _refused(link(mid, old), 409, "duplicate_link")
        _refused(link(mid, old, "duplicates"), 409, "contradictory_link")
        _refused(link(old, mid), 422, "validation_error")
        _refused(link(other, new), 422, "validation_error")
        races = _race(8, lambda n: link(new, mid, ("supersedes", "duplicates")[n % 2]))
        assert sorted(r.status_code for r in races) == [201] + [409] * 7

        served = {e["id"]: e for e in _entries(client, ana, alpha)["entries"]}
        assert served[old]["status"] == "superseded"
        assert served[new]["status"] == "current"
        assert [(x["from_entry"], x["kind"], x["rationale"])
                for x in served[old]["links_in"]] == [(mid, "supersedes", "changed")]
        assert len(served[mid]["links_in"]) == 1


def test_an_item_link_is_made_taken_back_and_made_again(deployment):
    ana, bea = deployment.add_user("ana"), deployment.add_user("bea")
    with deployment.serve() as client:
        alpha = _register(client, ana, "alpha")
        old, new = (_post(client, ana, "alpha", f"s-{n}", f"- [decision] Rule {n}.",
                          [("decision", f"- [decision] Rule {n}.")]) for n in range(2))

        def link(kind="supersedes", source=f"{new}.1", target=f"{old}.1"):
            return client.post("/api/item-links", headers=ana, json={
                "from": source, "to": target, "kind": kind, "rationale": "changed",
                "origin": "manual"})

        def state():
            return _items(client, bea, alpha, old)[0]

        races = _race(8, lambda n: link())
        assert sorted(r.status_code for r in races) == [201] + [409] * 7
        first = next(r.json()["id"] for r in races if r.status_code == 201)
        assert state()["status"] == "superseded"
        _refused(link("duplicates"), 409, "contradictory_link")
        _refused(link(source=f"{old}.1", target=f"{new}.1"), 422, "validation_error")
        _refused(link(source=f"{new}.2"), 404, "item_not_found")

        revoke = f"/api/item-links/{first}/revoke"
        done = _ok(client.post(revoke, headers=bea, json={"reason": "not the same"}))
        assert (done["id"], done["revoked_by"], done["revoke_reason"]) == (
            first, "bea", "not the same")
        _refused(client.post(revoke, headers=bea, json={"reason": "x"}), 409, "already_revoked")
        assert state()["status"] == "current"
        second = _ok(link("duplicates"), 201)["id"]
        assert second > first
        after = state()
        assert after["status"] == "duplicate"
        assert [(x["id"], x["from"], x["kind"], x["origin"], x["created_by"], x["revoked_by"])
                for x in after["links_in"]] == [
            (first, f"{new}.1", "supersedes", "manual", "ana", "bea"),
            (second, f"{new}.1", "duplicates", "manual", "ana", None)]


def test_feedback_and_recalls_add_up_to_team_totals(deployment):
    ana, bea = deployment.add_user("ana"), deployment.add_user("bea")
    with deployment.serve() as client:
        alpha, beta = _register(client, ana, "alpha"), _register(client, ana, "beta")
        lines = ["- [decision] Use one worker.", "- [fact] The proxy strips a header."]
        entry = _post(client, ana, "alpha", "s-1", "\n".join(lines),
                      [("decision", lines[0]), ("fact", lines[1])])

        def say(user, n, verdict, note="it helped", project=alpha):
            return client.post("/api/feedback", headers=user, json={
                "project_id": project, "item": f"{entry}.{n}", "verdict": verdict, "note": note})

        for sent in (say(ana, 1, "useful"), say(ana, 1, "useful", "twice"),
                     say(ana, 2, "useful"), say(bea, 2, "useful"), say(bea, 1, "stale")):
            _ok(sent, 201)
        _refused(say(ana, 1, "useful"), 409, "duplicate_feedback")
        _refused(say(ana, 3, "useful"), 404, "item_not_found")
        _refused(say(ana, 1, "useful", project=beta), 422, "item_not_in_project")

        for source, params in (("skill", {"q": "worker"}), ("skill", {"q": "nothing"}),
                               ("cli", {}), ("other", {}), (None, {})):
            headers = {**ana, **({"X-Loom-Source": source} if source else {})}
            _entries(client, headers, alpha, **params)
        totals = {
            "recalls": {"skill": 2, "cli": 1},
            "feedback": {"useful": 4, "not_applicable": 0, "stale": 1},
            # In people: two found item 2 useful, one found item 1 useful twice.
            "top_useful": [
                {"item": f"{entry}.2", "project": "alpha", "item_type": "fact", "useful": 2},
                {"item": f"{entry}.1", "project": "alpha", "item_type": "decision",
                 "useful": 1}]}
        assert _ok(client.get("/api/stats", headers=bea)) == {"since": None, **totals}
        assert _ok(client.get("/api/stats", headers=bea, params={"since": PAST})) == {
            "since": PAST, **totals}
        assert _ok(client.get("/api/stats", headers=bea, params={"since": FUTURE})) == {
            "since": FUTURE, "recalls": {"skill": 0, "cli": 0},
            "feedback": {"useful": 0, "not_applicable": 0, "stale": 0}, "top_useful": []}
        _refused(client.get("/api/stats", headers=bea, params={"since": "soon"}),
                 422, "invalid_since")


# --------------------------------------------------------------------------- #
# The web UI                                                                   #
# --------------------------------------------------------------------------- #
def _sign_in(client, user: dict) -> dict:
    """The headers of a signed-in browser. The cookie is ``Secure`` and this server is
    plain HTTP on loopback, so the test carries it, as a proxy with TLS would."""
    code = _ok(client.post("/api/ui-login", headers=user), 201)["code"]
    opened = client.post("/ui/session", json={"code": code})
    assert opened.status_code == 204, opened.text
    assert client.post("/ui/session", json={"code": code}).status_code == 401
    return {"Cookie": Secret(opened.headers["set-cookie"].split(";")[0])}


def _text(html: str) -> str:
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", html)).split())


def _cells(html: str, row: str) -> dict[str, str]:
    """The cells of the table row that carries the attribute ``row``."""
    found = re.search(rf"<tr {re.escape(row)}>(.*?)</tr>", html, re.DOTALL)
    assert found is not None, f"no row {row}"
    return {name: _text(cell) for name, cell in
            re.findall(r'<td data-col="([^"]+)"[^>]*>(.*?)</td>', found[1], re.DOTALL)}


def test_the_web_ui_shows_the_logbook(deployment):
    ana, bea = deployment.add_user("ana"), deployment.add_user("bea")
    with deployment.serve() as client:
        alpha = _register(client, ana, "alpha")
        lines = ["- [decision] Use the old client.", "- [task] Escribir la guía de migración."]
        old = _post(client, ana, "alpha", "s-1", "\n".join(lines),
                    [("decision", lines[0]), ("task", lines[1])])
        line = "- [decision] Use the new client."
        new = _post(client, bea, "alpha", "s-2", line, [("decision", line)])
        bare = _post(client, bea, "alpha", "s-3", "No items here.")
        _ok(client.post("/api/item-links", headers=bea, json={
            "from": f"{new}.1", "to": f"{old}.1", "kind": "supersedes",
            "rationale": "it is faster"}), 201)
        _ok(client.post("/api/feedback", headers=ana, json={
            "project_id": alpha, "item": f"{new}.1", "verdict": "useful",
            "note": "saved a day"}), 201)

        assert client.get("/ui/").status_code == 401
        browser = _sign_in(client, ana)

        def page(path, status=200, **params):
            answer = client.get(path, headers=browser, params=params)
            assert answer.status_code == status, _text(answer.text)
            return answer.text

        def shown(**params):
            return re.findall(r'data-item="([^"]+)"', page(f"/ui/projects/{alpha}", **params))

        row = _cells(page("/ui/"), 'data-project="alpha"')
        assert {key: row[key] for key in ("entries", "current", "replaced", "tasks",
                                          "authors_30d")} == {
            "entries": "3", "current": "2", "replaced": "1", "tasks": "1", "authors_30d": "2"}

        assert shown() == [f"{new}.1", f"{old}.2"]
        assert shown(type="task") == [f"{old}.2"]
        assert shown(author="bea") == [f"{new}.1"]
        assert shown(q="migracion cliente") == []
        assert shown(q="migracion") == [f"{old}.2"]
        assert sorted(shown(q="clients", show_replaced="1")) == [f"{old}.1", f"{new}.1"]
        assert "not a valid search expression" in page(f"/ui/projects/{alpha}", q='"open')

        timeline = page(f"/ui/projects/{alpha}", tab="timeline")
        assert re.findall(r'<tr data-entry="(\d+)"', timeline) == [str(bare), str(new), str(old)]
        assert _cells(timeline, f'data-entry="{bare}"')["author"] == "bea"
        assert "it is faster" in page(f"/ui/projects/{alpha}", tab="curation")

        item = page(f"/ui/items/{old}.1")
        assert "Use the old client." in item and f"{new}.1 supersedes {old}.1" in _text(item)
        assert "ana · useful · saved a day" in _text(page(f"/ui/items/{new}.1"))
        assert "Escribir la guía de migración." in page(f"/ui/entries/{old}")
        assert _cells(page("/ui/usage"), f'data-item="{new}.1"') == {
            "item": f"{new}.1", "project": "alpha", "type": "decision", "people": "1"}
        for missing in (f"/ui/items/{new}.2", f"/ui/entries/{2**40}", f"/ui/projects/{2**40}"):
            page(missing, 404)

        csrf = re.search(r'name="csrf" value="([^"]+)"', page("/ui/"))[1]
        left = client.post("/ui/signout", data={"csrf": csrf},
                           headers={**browser, "Origin": PUBLIC_URL})
        assert left.status_code == 200, _text(left.text)
        page("/ui/", 401)


# --------------------------------------------------------------------------- #
# Search                                                                       #
# --------------------------------------------------------------------------- #
CORPUS = {
    "pool": "The server keeps its state in server/storage/pool.py and calls open_pool().",
    "shuffled": "The py pool of that storage is on a server.",
    "migrations": "Database migrations run once. A migration that fails stops the server.",
    "accents": "La facturación del año usa el diseño de Íñigo.",
    "combining": "Un cafe\u0301 con leche.",
    "ensure": "Run the fresh post-ensure step. note: fix the timer, then retry.",
    "timer": "Our timer retries every five minutes.",
    "hamlet": "To be or not to be: that is the question about who it is for.",
    "release": "Release v2.14.3 shipped to example.test on port 8787.",
    "near": "alpha one two omega",
    "far": "alpha one two three four five six seven eight nine ten eleven twelve omega",
}


@pytest.fixture(scope="module", params=BACKENDS)
def library(request, tmp_path_factory):
    """A running server whose project ``library`` holds :data:`CORPUS`. Its project
    ``elsewhere`` holds the same words in one entry with one item."""
    with _deploy(request.param, tmp_path_factory.mktemp("library")) as deployed:
        ana = deployed.add_user("ana")
        with deployed.serve() as client:
            project = _register(client, ana, "library")
            for name, content in CORPUS.items():
                _post(client, ana, "library", name, content)
            elsewhere = _register(client, ana, "elsewhere")
            words = " ".join(CORPUS.values())
            itemized = _post(client, ana, "elsewhere", "elsewhere", words, [("fact", words)])

            def search(q, **params):
                return client.get(f"/api/projects/{project}/entries", headers=ana,
                                  params={"q": q, **params})

            def search_items(q):
                return client.get(f"/api/projects/{elsewhere}/items", headers=ana,
                                  params={"entry_ids": itemized, "q": q})

            yield SimpleNamespace(
                client=client, user=ana, project=project, search=search,
                search_items=search_items, elsewhere=elsewhere, itemized=itemized,
                deployment=deployed)


@pytest.mark.parametrize("q, found", [
    # Words: any case, any English form, every one of them present.
    ("SERVER", "pool shuffled migrations"),
    ("migrating", "migrations"),
    ("retrying", "ensure timer"),
    ("migrant", ""),
    ("server migration", "migrations"),
    ("nothing", ""),
    # No word is too common to count.
    ("who is it", "hamlet"),
    ("to be or not to be", "hamlet"),
    ("the timer", "ensure"),
    ("on a server", "shuffled"),
    # Paths, identifiers and versions are their parts, side by side.
    ("server/storage/pool.py", "pool"),
    ("storage/pool", "pool"),
    ("open_pool", "pool"),
    ("open", "pool"),
    ("pool", "pool shuffled"),
    ("v2.14.3", "release"),
    ("14.3", "release"),
    ("3.14", ""),
    ("example.test", "release"),
    ("8787", "release"),
    # Punctuation is never grammar outside an expression.
    ("fresh post-ensure", "ensure"),
    ("note: fix", "ensure"),
    ("timer, then", "ensure"),
    ("alpha & omega", "near far"),
    ("alpha <-> omega", "near far"),
    ("alpha | migration", ""),
    ("!alpha", "near far"),
    ("alpha: omega's", ""),
    ("'; DROP TABLE entries; --", ""),
    ("100% \\ $1", ""),
    ("&", ""),
    # Accents, composed or not, on either side.
    ("facturacion", "accents"),
    ("FACTURACIÓN", "accents"),
    ("facturacio\u0301n", "accents"),
    ("inigo diseno ano", "accents"),
    ("café", "combining"),
    ("cafe", "combining"),
    # Phrases.
    ('"alpha one"', "near far"),
    ('"alpha omega"', ""),
    ('"not to be"', "hamlet"),
    ('"be to not"', ""),
    ('"timer" + "retries"', "timer"),
    ('"one two" omega', "near far"),
    # Prefixes. The index holds stems, so a prefix longer than the stem finds nothing.
    ("migrat*", "migrations"),
    ("migratio*", ""),
    ("alph* twelve", "far"),
    ('"one two thr"*', "far"),
    # Operators, by precedence and by parentheses.
    ("alpha OR migration", "near far migrations"),
    ("alpha AND twelve", "far"),
    ("alpha NOT twelve", "near"),
    ("migration OR alpha AND twelve", "migrations far"),
    ("(migration OR alpha) AND twelve", "far"),
    ("alpha NOT (twelve OR two)", ""),
    ("alpha or migration", ""),
    # Distance and position.
    ("NEAR(alpha omega, 2)", "near"),
    ("NEAR(omega alpha, 2)", "near"),
    ("NEAR(alpha omega, 1)", ""),
    ("NEAR(alpha omega)", "near"),
    ("NEAR(alpha omega, 12)", "near far"),
    ('NEAR("alpha one" omega, 1)', "near"),
    ('^"alpha"', "near far"),
    ('^"omega"', ""),
    ('^"one two"', ""),
])
def test_a_query_finds_the_entries_it_describes(library, q, found):
    page = _ok(library.search(q))
    assert sorted(e["session_id"] for e in page["entries"]) == sorted(found.split())
    assert page["has_more"] is False


@pytest.mark.parametrize("q", [
    '"unbalanced', "alpha AND", "AND alpha", "alpha OR OR omega", "(alpha", "alpha)",
    "NEAR(alpha omega", "*", "*interrupted", "()", 'nosuchcolumn:"alpha"', "", "   ",
    "a" * 513])
def test_a_malformed_query_is_the_callers_error(library, q):
    refusal = {"error": "invalid_query",
               "detail": "The 'q' parameter is not a valid search expression."}
    assert _ok(library.search(q), 422) == refusal
    assert _ok(library.search(q, fallback="any_term"), 422) == refusal
    assert _ok(library.search_items(q), 422) == refusal


def test_a_hit_has_a_rank_and_a_snippet_and_a_listing_has_neither(library):
    listed = _entries(library.client, library.user, library.project)["entries"]
    hits = _ok(library.search("server"))["entries"]
    fields = {"id", "author", "session_id", "created_at", "covered_from", "covered_to",
              "content_md", "status", "links_in", "links_out"}
    assert {frozenset(e) for e in listed} == {frozenset(fields)}
    assert {frozenset(e) for e in hits} == {frozenset(fields | {"snippet", "rank"})}
    ranks = [e["rank"] for e in hits]
    assert all(isinstance(rank, float) and rank < 0 for rank in ranks)
    assert ranks == sorted(ranks)


@pytest.mark.parametrize("q, name, marked", [
    ("migrating", "migrations", "**migrations**"),
    ("facturacion", "accents", "**facturación**"),
    ("twelve", "far", "**twelve**"),
])
def test_a_snippet_quotes_the_entry_around_the_match(library, q, name, marked):
    hit, = _ok(library.search(q))["entries"]
    assert marked in hit["snippet"]
    quoted = hit["snippet"].replace("**", "").strip("…")
    assert quoted in CORPUS[name]
    assert len(re.findall(r"\w+", quoted)) <= 12
    # It says so when it leaves text out.
    assert ("…" in hit["snippet"]) == (quoted != CORPUS[name])


def test_the_entry_about_the_subject_comes_before_one_that_mentions_it(library):
    project = _register(library.client, library.user, "ranking")
    filler = " ".join(f"unrelated{n} words" for n in range(300))
    for name, content in (("mention", f"{filler} cache {filler}"),
                          ("subject", "Cache design: the cache keeps a cache key per cache."),
                          ("other", "Nothing about it.")):
        _post(library.client, library.user, "ranking", f"ranking {name}", content)
    hits = _entries(library.client, library.user, project, q="cache")["entries"]
    assert [e["session_id"] for e in hits] == ["ranking subject", "ranking mention"]


def test_filters_apply_before_the_page_is_cut(library):
    project = _register(library.client, library.user, "pages")
    filler = " ".join(f"unrelated{n}" for n in range(200))
    for n in range(3):
        _post(library.client, library.user, "pages", f"pages {n}", "quota quota quota",
              item_types=["fact"])
    _post(library.client, library.user, "pages", "pages task", f"{filler} quota",
          item_types=["task", "method"])

    def page(**params):
        answer = _entries(library.client, library.user, project, **params)
        return [e["session_id"] for e in answer["entries"]], answer["has_more"]

    for query in ({}, {"q": "quota"}):
        assert page(type="task", limit=1, **query) == (["pages task"], False)
        assert page(type="decision", **query) == ([], False)
        assert page(since=FUTURE, **query) == ([], False)
        names, more = page(type="fact", since=PAST, limit=2, **query)
        assert (len(names), more) == (2, True)
        names, more = page(limit=4, **query)
        assert (sorted(names), more) == (["pages 0", "pages 1", "pages 2", "pages task"], False)
    refused = library.client.get(f"/api/projects/{project}/entries", headers=library.user,
                                 params={"q": "quota", "type": "other"})
    _refused(refused, 422, "invalid_type")


def test_since_applies_before_the_page_is_cut(library):
    """Older entries that rank higher take no place on the page and none in ``has_more``."""
    client, user = library.client, library.user
    project = _register(client, user, "arrivals")
    filler = " ".join(f"unrelated{n}" for n in range(200))
    for n in range(3):
        _post(client, user, "arrivals", f"old {n}", "ledger ledger ledger")
    boundary = max(e["created_at"] for e in _entries(client, user, project)["entries"])
    # Times are whole seconds and ``since`` is strict: the next entries need a later one.
    # The server runs on this machine, so this is its clock.
    deadline = time.monotonic() + 10
    while time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) <= boundary:
        assert time.monotonic() < deadline, "the server dated an entry in the future"
        time.sleep(0.02)
    for n in range(2):
        _post(client, user, "arrivals", f"new {n}", f"{filler} ledger")

    def page(**params):
        answer = _entries(client, user, project, **params)
        return [e["session_id"] for e in answer["entries"]], answer["has_more"]

    best, more = page(q="ledger", limit=1)
    assert (best[0][:3], more) == ("old", True)
    for query in ({}, {"q": "ledger"}, {"q": "ledger absent", "fallback": "any_term"}):
        names, more = page(since=boundary, limit=1, **query)
        assert (names[0][:3], len(names), more) == ("new", 1, True)
        names, more = page(since=boundary, limit=2, **query)
        assert (sorted(names), more) == (["new 0", "new 1"], False)


@pytest.mark.parametrize("q, strict, loose", [
    ("migrations omega", "", "migrations near far"),
    ("post-ensure facturacion", "", "ensure accents"),
    ("alpha twelve", "far", "far"),                 # an entry holds every word
    ("nothing whatever", "", ""),
    ("whatever", "", ""),                           # one word has no looser reading
    ("migrations AND omega", "", ""),               # nor has an expression
])
def test_the_any_term_fallback_answers_only_when_asked(library, q, strict, loose):
    def names(page):
        return sorted(e["session_id"] for e in page["entries"])

    plain, asked = _ok(library.search(q)), _ok(library.search(q, fallback="any_term"))
    assert names(plain) == sorted(strict.split())
    assert names(asked) == sorted(loose.split())
    assert all("match_mode" not in e for e in plain["entries"])
    modes = {e.get("match_mode") for e in asked["entries"]}
    assert modes == ({"any_term"} if loose != strict else {None} if strict else set())
    _refused(library.search(q, fallback="other"), 422, "invalid_fallback")


def test_a_search_marks_the_items_that_match(library):
    client, user = library.client, library.user
    project = _register(client, user, "marks")
    lines = ["- [decision] Retry the migration twice.", "- [task] Document server/db.py.",
             "- [fact] La migración tardó un día."]
    entry = _post(client, user, "marks", "marks 1", "\n".join(lines),
                  [("decision", lines[0]), ("task", lines[1]), ("fact", lines[2])])

    def matched(q, **params):
        return {i["ordinal"]: i["snippet"] for i in _items(
            client, user, project, entry, q=q, **params) if i["match"]}

    assert list(matched("migrations")) == [1]
    assert "**migration**" in matched("migrations")[1]
    assert list(matched("migracion")) == [3]
    assert list(matched("server/db.py")) == [2]
    assert matched("migrations", type="task") == {}
    assert matched("document twice") == {}
    assert sorted(matched("document twice", fallback="any_term")) == [1, 2]
    assert [i.get("match_mode") for i in _items(
        client, user, project, entry, q="document twice", fallback="any_term")] == [
        "any_term", "any_term", None]
    # An entry is read through its own project only.
    assert _items(client, user, library.project, entry, q="migrations") == []


def test_a_very_large_entry_is_stored_and_searched_to_its_end(library):
    """More distinct words, more positions and a longer word than a full-text column of
    PostgreSQL accepts; SQLite has none of those limits, and the API states none."""
    client, user = library.client, library.user
    project = _register(client, user, "large")
    words = " ".join(f"w{n:06x}" for n in range(200_000))
    content = f"{words} {'x' * 5000} closing remark about zanzibar"
    entry = _post(client, user, "large", "large", content, [("fact", content)])
    for q in ("zanzibar", "w000000 zanzibar", '"closing remark about zanzibar"',
              "NEAR(closing zanzibar, 3)", "w030d3f"):
        page = _entries(client, user, project, q=q)["entries"]
        assert [e["id"] for e in page] == [entry]
        assert page[0]["content_md"] == content
        assert [i["match"] for i in _items(client, user, project, entry, q=q)] == [True]
    assert _entries(client, user, project, q='"zanzibar about"')["entries"] == []


# --------------------------------------------------------------------------- #
# Search outside the scope (D25)                                               #
# --------------------------------------------------------------------------- #
# Every signed-in user may read every project, so no request over HTTP has a smaller scope.
# These call what the routes call, on the store the running server filled.
@pytest.fixture
def store(library, monkeypatch):
    """A connection opened as the server opens its own: with that environment and no more."""
    environment = library.deployment.environment()
    for name in list(os.environ):
        monkeypatch.delenv(name)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    try:
        conn = db.connect()
    except Exception as exc:
        failed = library.deployment.redact(f"{type(exc).__name__}: {exc}")
    else:
        failed = None
    # Raised here: the frames of the product hold the URL as plain text.
    assert failed is None, failed
    yield conn
    conn.close()


def test_a_search_outside_the_scope_finds_nothing_and_hints_at_nothing(library, store):
    hidden = library.project
    for q, any_term in (("server", False), ("server absent", True)):
        def found(scope, q=q, any_term=any_term):
            rows, more = search.search_entries(store, scope, hidden, q, any_term=any_term,
                                               limit=1)
            return len(rows), more

        # Three entries match, so a count made before the scope would say there is more.
        assert found(access.EVERYTHING) == found(access.only({hidden})) == (1, True)
        assert found(access.only({library.elsewhere})) == found(access.only(())) == (0, False)
    for project in (hidden, 2**40):
        with pytest.raises(search.InvalidQuery):
            search.search_entries(store, access.only(()), project, '"unbalanced')


@pytest.mark.parametrize("q, any_term, served", [
    ("server", False, (True, None)),
    ("server", True, (True, None)),                     # the item holds the only word
    ("server absent", False, (False, None)),
    ("server absent", True, (True, "any_term")),        # only the fallback finds it
])
def test_a_search_of_items_outside_the_scope_finds_nothing(library, store, q, any_term, served):
    def found(scope):
        return [(item["match"], item.get("match_mode")) for item in items.items_for_entries(
            store, scope, library.elsewhere, [library.itemized], q=q, any_term=any_term)]

    assert found(access.EVERYTHING) == found(access.only({library.elsewhere})) == [served]
    assert found(access.only({library.project})) == found(access.only(())) == []


@pytest.mark.parametrize("wrong", [None, True, frozenset({1})], ids=["None", "True", "set"])
def test_a_search_with_anything_but_a_scope_is_an_error(library, store, wrong):
    # One word has no any-term reading: that search asks the store nothing, and still checks.
    for q, any_term in (("server", False), ("server", True), ("server absent", True)):
        with pytest.raises((AttributeError, TypeError)):
            search.search_entries(store, wrong, library.project, q, any_term=any_term)
        with pytest.raises((AttributeError, TypeError)):
            items.items_for_entries(store, wrong, library.elsewhere, [library.itemized], q=q,
                                    any_term=any_term)


# --------------------------------------------------------------------------- #
# Restart                                                                      #
# --------------------------------------------------------------------------- #
def test_a_restart_with_the_same_settings_keeps_everything(deployment):
    ana = deployment.add_user("ana")
    line = "- [decision] Keep the día."
    with deployment.serve() as client:
        alpha = _register(client, ana, "alpha")
        old = _post(client, ana, "alpha", "s-1", line, [("decision", line)], extract="said")
        new = _post(client, ana, "alpha", "s-2", line, [("decision", line)])
        _ok(client.post("/api/item-links", headers=ana, json={
            "from": f"{new}.1", "to": f"{old}.1", "kind": "supersedes"}), 201)
        browser = _sign_in(client, ana)
        paths = [f"/api/projects/{alpha}/entries", f"/api/projects/{alpha}/entries?q=dia",
                 f"/api/projects/{alpha}/items?entry_ids={old},{new}&q=dia",
                 f"/api/entries/{old}/extract", "/api/projects", "/api/stats", "/api/me"]
        before = [_ok(client.get(path, headers=ana)) for path in paths]
        assert [e["id"] for e in before[0]["entries"]] == [new, old]
        assert sorted(e["id"] for e in before[1]["entries"]) == [old, new]
        assert [i["status"] for i in before[2]["items"]] == ["superseded", "current"]

    # Another working directory: only the settings lead back to the data.
    deployment.workdir = deployment.root / "elsewhere"
    deployment.workdir.mkdir()
    assert _people(deployment) == [["yes", "ana", "member"]]
    with deployment.serve() as client:
        assert [_ok(client.get(path, headers=ana)) for path in paths] == before
        assert client.get("/ui/", headers=browser).status_code == 200
        _refused(client.post("/api/entries", headers=ana, json=_entry("alpha", "s-1", line)),
                 409, "duplicate_entry")
        assert _post(client, ana, "alpha", "s-3", "after the restart") > new


# --------------------------------------------------------------------------- #
# The disposable PostgreSQL itself                                             #
# --------------------------------------------------------------------------- #
def _container_on(port: int) -> str:
    """By port, never by URL: pytest prints the arguments of a function that fails."""
    listed = pg_support.local_docker()(
        "ps", "--no-trunc", "--filter", f"label={pg_support.LABEL}",
        "--format", "{{.ID}} {{.Ports}}").stdout.splitlines()
    found = [line.split()[0] for line in listed if f" 127.0.0.1:{port}->5432/tcp" in line]
    assert len(found) == 1
    return found[0]


def _inspect(container: str, template: str) -> subprocess.CompletedProcess:
    return pg_support.local_docker()("container", "inspect", "-f", template, container)


def _tables(conn) -> list[str]:
    return [row[0] for row in conn.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname = 'public'").fetchall()]


def test_each_postgres_block_is_its_own_empty_database():
    import psycopg

    with postgres() as one, postgres() as two:
        containers = [_container_on(urlsplit(url).port) for url in (one, two)]
        assert [urlsplit(url).hostname for url in (one, two)] == ["127.0.0.1", "127.0.0.1"]
        assert [_inspect(c, "{{len .Mounts}}").stdout.strip() for c in containers] == ["0", "0"]
        with psycopg.connect(one) as conn, psycopg.connect(two) as other:
            assert conn.info.server_version // 10000 == 17
            assert _tables(conn) == [] and _tables(other) == []
            conn.execute("CREATE TABLE kept (word TEXT)")
            conn.execute("INSERT INTO kept VALUES ('día')")
            conn.commit()
            assert _tables(other) == []
        with psycopg.connect(one) as again:
            assert again.execute("SELECT word FROM kept").fetchall() == [("día",)]
    for container in containers:
        assert "No such container" in _inspect(container, "{{.Id}}").stderr


def test_the_url_wins_over_the_libpq_settings_of_the_machine(monkeypatch):
    import psycopg

    # Each of them alone stops a client that has only the URL.
    machine = {"PGSERVICE": "absent", "PGSSLMODE": "require", "PGOPTIONS": "-c absent=1"}
    for name, value in machine.items():
        monkeypatch.setenv(name, value)
    with postgres() as url, psycopg.connect(url) as conn:
        assert conn.execute("SELECT 1").fetchone() == (1,)
    assert {name: os.environ[name] for name in machine} == machine


def test_a_url_does_not_show_when_a_test_fails():
    with postgres() as url:
        password = urlsplit(url).password
        shown = repr(url) + repr({"env": [url]}) + repr(SimpleNamespace(url=url))
    assert bool(password not in shown and str(url) not in shown)
    assert "<secret>" in shown and url.startswith("postgresql://loom:")


def test_a_failing_block_leaves_no_container_and_keeps_its_own_error():
    with pytest.raises(ZeroDivisionError):
        with postgres() as url:
            container = _container_on(urlsplit(url).port)
            raise ZeroDivisionError
    assert "No such container" in _inspect(container, "{{.Id}}").stderr


@pytest.mark.parametrize("gate, outcome", [
    ("", pytest.skip.Exception), ("1", pytest.fail.Exception)])
def test_a_missing_docker_skips_and_fails_the_gate(tmp_path, monkeypatch, gate, outcome):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("LOOM_GATE", gate)
    with pytest.raises(outcome, match="docker is not installed"):
        with postgres():
            raise AssertionError("no server can be here")


@pytest.fixture(params=["DOCKER_HOST", "DOCKER_CONTEXT"])
def select_engine(request, tmp_path, monkeypatch):
    """Point Docker at an endpoint through that variable, with no other Docker setting."""
    def select(endpoint: str) -> None:
        monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path))
        for name in ("DOCKER_HOST", "DOCKER_CONTEXT"):
            monkeypatch.delenv(name, raising=False)
        if request.param == "DOCKER_CONTEXT":
            subprocess.run(["docker", "context", "create", "chosen", "--docker",
                            f"host={endpoint}"], capture_output=True, timeout=60, check=True)
            endpoint = "chosen"
        monkeypatch.setenv(request.param, endpoint)

    pg_support.local_docker()       # without one there is nothing to select
    return select


@pytest.mark.parametrize("gate, outcome", [
    ("", pytest.skip.Exception), ("1", pytest.fail.Exception)])
def test_an_engine_that_is_not_on_a_local_socket_is_never_contacted(
        select_engine, monkeypatch, gate, outcome):
    # A listener on loopback stands for the engine elsewhere: it would see any connection.
    with socket.socket() as elsewhere:
        elsewhere.bind(("127.0.0.1", 0))
        elsewhere.listen()
        elsewhere.setblocking(False)
        select_engine(f"tcp://127.0.0.1:{elsewhere.getsockname()[1]}")
        monkeypatch.setenv("LOOM_GATE", gate)
        with pytest.raises(outcome, match="not on a local Unix socket"):
            with postgres():
                raise AssertionError("no server can be here")
        with pytest.raises(BlockingIOError):
            elsewhere.accept()


def test_a_local_engine_works_however_it_is_selected(select_engine):
    select_engine(pg_support.local_endpoint())
    with postgres() as url:
        assert _inspect(_container_on(urlsplit(url).port), "{{.State.Running}}").stdout == "true\n"
