"""What must hold on SQLite and on PostgreSQL alike when two requests overlap, and which
integrity fault is a duplicate. Each test runs on both, with real connections."""
import os
import sqlite3
import threading
import time
from contextlib import closing
from urllib.parse import urlsplit, urlunsplit

import pytest
from fastapi.testclient import TestClient

from server import admin, app, db, extracts, search, storage

REMOTE = "github.com/acme/alpha"
AUTH = {"Authorization": "Bearer t1"}


@pytest.fixture(scope="module")
def cluster():
    from server.tests.pg_support import postgres

    with postgres() as url:
        yield url


@pytest.fixture(params=["sqlite", "postgresql"])
def client(request, tmp_path, monkeypatch):
    """The API on an empty database of its own, with one user and one project."""
    for name in (storage.BACKEND_ENV, storage.URL_ENV, storage.FILE_ENV):
        monkeypatch.delenv(name, raising=False)
    if request.param == "sqlite":
        monkeypatch.setenv("LOOM_DB", str(tmp_path / "loom.db"))
    else:
        import psycopg

        cluster = request.getfixturevalue("cluster")
        name = f"both_{abs(hash(request.node.name))}"
        with psycopg.connect(cluster, autocommit=True) as conn:
            conn.execute(f"CREATE DATABASE {name} TEMPLATE template0 LOCALE 'en_US.utf8'")
        monkeypatch.setenv("LOOM_DATABASE_URL",
                           urlunsplit(urlsplit(cluster)._replace(path=f"/{name}")))
    monkeypatch.setenv("LOOM_CLIENT_IP_SOURCE", "fly-client-ip")
    monkeypatch.setenv("FLY_APP_NAME", "loom-test")
    with TestClient(app.app, raise_server_exceptions=False) as test_client:
        with closing(db.connect()) as conn:
            conn.execute("INSERT INTO users (name, email, token_hash, created_at) VALUES "
                         "('dev1', 'dev1@example.test', ?, '2026-01-01T00:00:00Z')",
                         (db.hash_token("t1"),))
            conn.commit()
        assert _post(test_client, "projects", remote_url=REMOTE).status_code == 201
        yield test_client


def _post(client, route: str, **body):
    return client.post(f"/api/{route}", headers=AUTH, json=body)


def _entry(client, number: int, text: str = "text", **fields):
    return _post(client, "entries", project_remote=REMOTE, session_id=f"s{number}",
                 content_hash=f"h{number}", content_md=text, **fields)


def _run(function, *args) -> tuple[threading.Thread, list]:
    answers = []
    thread = threading.Thread(target=lambda: answers.append(function(*args)))
    thread.start()
    return thread, answers


def _watch_for_a_writer(monkeypatch):
    """``arrived(thread)``: has the writer that starts from now on asked for the write lock?
    It answers when the database has seen the request, or ``False`` when ``thread`` ends
    without one. The database itself says so: SQLite traces each statement as it starts,
    and PostgreSQL lists who waits for a lock."""
    if storage.FILE_ENV in os.environ:
        asked, connect = threading.Event(), sqlite3.connect

        def traced(*args, **kwargs):
            conn = connect(*args, **kwargs)
            conn.set_trace_callback(lambda sql: asked.set() if sql.lstrip().upper().startswith(
                ("BEGIN IMMEDIATE", "INSERT", "UPDATE", "DELETE")) else None)
            return conn

        monkeypatch.setattr(sqlite3, "connect", traced)
        has_asked = asked.is_set
    else:
        def has_asked() -> bool:
            with closing(db.connect()) as conn:
                return conn.execute(
                    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted "
                    "AND database = (SELECT oid FROM pg_database "
                    "WHERE datname = current_database())").fetchone()[0] == 1

    def arrived(thread: threading.Thread) -> bool:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if has_asked():
                return True
            if not thread.is_alive():
                return has_asked()
            time.sleep(0.01)
        return False

    return arrived


# --------------------------------------------------------------------------- #
# D22: nothing keeps an extract after the switch to off                        #
# --------------------------------------------------------------------------- #
def test_an_upload_that_waited_for_the_switch_to_off_keeps_no_extract(client, monkeypatch):
    """The upload starts while the project keeps extracts, and gets the write lock after
    the purge has committed."""
    first = _entry(client, 1, extract="said before").json()["id"]
    with closing(db.connect()) as purge:
        storage.begin_write(purge)
        purge.execute("UPDATE projects SET store_extracts = 0")
        assert extracts.purge(purge, 1) == 1
        arrived = _watch_for_a_writer(monkeypatch)
        upload, answers = _run(lambda: _entry(client, 2, extract="said during"))
        assert arrived(upload), "the upload never asked for the write lock"
        assert upload.is_alive() and answers == []            # it waits for the write lock
        purge.commit()
    upload.join(30)
    assert (answers[0].status_code, answers[0].json()["extract_stored"]) == (201, False)
    for entry in (first, answers[0].json()["id"]):
        assert client.get(f"/api/entries/{entry}/extract", headers=AUTH).status_code == 404


def test_a_purge_that_starts_during_an_upload_removes_its_extract_too(client, monkeypatch):
    """The purge starts after the upload has read the switch, and before it stores."""
    now, purges, waited = db.iso_now, [], []

    def iso_now():
        if not purges:
            arrived = _watch_for_a_writer(monkeypatch)
            purges.append(_run(admin.main, ["extracts", "--remote", REMOTE, "off", "--purge"]))
            waited.append(arrived(purges[0][0]) and purges[0][0].is_alive())
        return now()

    monkeypatch.setattr(db, "iso_now", iso_now)
    stored = _entry(client, 1, extract="said during")
    assert stored.status_code == 201
    assert waited == [True], "the purge did not wait for the upload to end"
    purges[0][0].join(30)
    assert purges[0][1] == [0]
    assert client.get(f"/api/entries/{stored.json()['id']}/extract",
                      headers=AUTH).status_code == 404


# --------------------------------------------------------------------------- #
# One search answers from one committed state                                  #
# --------------------------------------------------------------------------- #
def _between(monkeypatch, module, name: str, action) -> None:
    """Run ``action`` once, just before the server reaches ``module.name``; both real."""
    reached, done = getattr(module, name), []

    def paused(*args, **kwargs):
        if not done:
            done.append(True)
            action()
        return reached(*args, **kwargs)

    monkeypatch.setattr(module, name, paused)


def _search(client, route: str = "entries", **params):
    return client.get(f"/api/projects/1/{route}", headers={**AUTH, "X-Loom-Source": "cli"},
                      params={"q": "charlie delta", "fallback": "any_term", **params})


def test_a_commit_between_the_strict_search_and_its_fallback_is_not_seen(client, monkeypatch):
    _between(monkeypatch, search, "any_term_expression",
             lambda: _entry(client, 1, "charlie delta").raise_for_status())
    assert _search(client).json() == {"entries": [], "has_more": False}
    later = _search(client).json()["entries"]
    assert [(e["content_md"], e.get("match_mode")) for e in later] == [("charlie delta", None)]
    # The recall events are written after the view, on the same connection.
    with closing(db.connect()) as conn:
        assert [row[0] for row in conn.execute(
            "SELECT result_count FROM recall_events ORDER BY id")] == [0, 1]


@pytest.mark.parametrize("params", [{}, {"q": None}], ids=["ranked", "listing"])
def test_a_commit_between_the_hits_and_their_links_is_not_seen(client, monkeypatch, params):
    old = _entry(client, 1, "charlie delta").json()["id"]

    def supersede():
        new = _entry(client, 2, "echo").json()["id"]
        _post(client, "links", from_entry=new, to_entry=old,
              kind="supersedes").raise_for_status()

    _between(monkeypatch, app, "_with_links", supersede)
    params = {**{"q": "charlie delta"}, **params}
    params = {key: value for key, value in params.items() if value is not None}

    def statuses():
        found = client.get("/api/projects/1/entries", headers=AUTH, params=params).json()
        return [(e["id"], e["status"], e["links_in"] == []) for e in found["entries"]
                if e["id"] == old]

    assert statuses() == [(old, "current", True)]
    assert statuses() == [(old, "superseded", False)]


def test_a_commit_during_a_search_of_items_is_not_seen(client, monkeypatch):
    def entry(number):
        return _entry(client, number, "- decision: charlie delta", items=[
            {"item_type": "decision", "labelled": True, "text_md": "- decision: charlie delta"}
        ]).json()["id"]

    from server import items

    old = entry(1)

    def supersede():
        _post(client, "item-links", **{"from": f"{entry(2)}.1", "to": f"{old}.1",
                                       "kind": "supersedes"}).raise_for_status()

    _between(monkeypatch, items, "_search", supersede)
    for status in ("current", "superseded"):
        found = _search(client, "items", entry_ids=str(old)).json()["items"]
        assert [(item["match"], item["status"]) for item in found] == [(True, status)]


# --------------------------------------------------------------------------- #
# Only the expected unique key is a duplicate                                  #
# --------------------------------------------------------------------------- #
def _add_unique(table: str, column: str) -> None:
    """A unique key this version does not know. Its name holds the expected column's, so a
    test of part of a name would take it for that key."""
    with closing(db.connect()) as conn:
        storage.begin_write(conn)
        conn.execute(f"CREATE UNIQUE INDEX {table}_content_hash_feedback_hash_email_{column} "
                     f"ON {table} ({column})")
        conn.commit()


def test_another_unique_key_is_a_fault_and_never_a_duplicate(client, capsys):
    pairs = [_entry(client, n, f"- fact: {n}", model=f"m{n}", items=[
        {"item_type": "fact", "labelled": True, "text_md": f"- fact: {n}"}]).json()["id"]
        for n in range(1, 5)]
    a, b, c, d = pairs
    for table, column in (("entry_links", "rationale"), ("item_links", "rationale"),
                          ("entries", "model"), ("recall_feedback", "note"),
                          ("projects", "name"), ("users", "name")):
        _add_unique(table, column)

    def twice(send) -> list[int]:
        return [send(n).status_code for n in (0, 1)]

    assert twice(lambda n: _post(client, "links", from_entry=(b, d)[n], to_entry=(a, c)[n],
                                 kind="duplicates", rationale="same")) == [201, 500]
    assert twice(lambda n: _post(client, "item-links", **{
        "from": f"{(b, d)[n]}.1", "to": f"{(a, c)[n]}.1", "kind": "duplicates",
        "rationale": "same"})) == [201, 500]
    assert twice(lambda n: _entry(client, 10 + n, model="same")) == [201, 500]
    assert twice(lambda n: _post(client, "feedback", project_id=1, item=f"{pairs[n]}.1",
                                 verdict="useful", note="same")) == [201, 500]
    assert twice(lambda n: _post(client, "projects", remote_url=f"github.com/acme/p{n}",
                                 name="same")) == [201, 500]
    with closing(db.connect()) as conn:
        assert [conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in
                ("entry_links", "item_links", "entries", "recall_feedback", "projects")
                ] == [1, 1, 5, 1, 2]
    # And the operator's command does not blame the address.
    with pytest.raises(storage.INTEGRITY_ERRORS):
        admin.main(["adduser", "--name", "dev1", "--email", "new@example.test"])
    assert "already exists" not in capsys.readouterr().err
    assert admin.main(["adduser", "--name", "dev9", "--email", "dev1@example.test"]) == 1
    assert "already exists" in capsys.readouterr().err


def test_a_unique_key_of_another_table_is_a_fault_and_never_a_duplicate(client):
    """A trigger on ``entries`` writes to an audit table, and the violation is there."""
    with closing(db.connect()) as conn:
        storage.begin_write(conn)
        conn.execute("CREATE TABLE capture_audit (content_hash TEXT UNIQUE)")
        conn.execute("INSERT INTO capture_audit VALUES ('taken')")
        if storage.is_postgres(conn):
            conn.execute("CREATE FUNCTION audit() RETURNS trigger LANGUAGE plpgsql AS "
                         "$$ BEGIN INSERT INTO capture_audit VALUES ('taken'); RETURN NEW; END $$")
            conn.execute("CREATE TRIGGER audited BEFORE INSERT ON entries "
                         "FOR EACH ROW EXECUTE FUNCTION audit()")
        else:
            conn.execute("CREATE TRIGGER audited BEFORE INSERT ON entries "
                         "BEGIN INSERT INTO capture_audit VALUES ('taken'); END")
        conn.commit()
    refused = _entry(client, 1)
    assert (refused.status_code, refused.json()["error"]) == (500, "internal_error")
    with closing(db.connect()) as conn:
        assert conn.execute("SELECT count(*) FROM entries").fetchone()[0] == 0
