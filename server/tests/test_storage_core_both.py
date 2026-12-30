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

from server import admin, app, db, extracts, feedback, search, storage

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
    return _post(client, "entries", **{
        "project_remote": REMOTE, "session_id": f"s{number}", "content_hash": f"h{number}",
        "content_md": text, **fields})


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


# --------------------------------------------------------------------------- #
# Any text, of any length, in any field                                        #
# --------------------------------------------------------------------------- #
LONG = "".join(db.hash_token(str(n)) for n in range(4_000))      # 256,000 bytes, no pattern
ODD = ["\x00", "\x01", "\x01\x01", "\x01\x02", "\x00\x01 é\x02", LONG, LONG[:-1] + "g", LONG + "\x00"]


def test_every_field_gives_back_the_text_it_was_sent(client):
    for number, odd in enumerate(ODD, 1):
        decision = f"- decision: {odd[:300]}x"
        sent = {"session_id": odd, "covered_from": odd, "covered_to": odd, "model": odd,
                "prompt_version": odd, "content_hash": odd, "extract": odd}
        made = _entry(client, 0, f"{odd}\n{decision}", **sent, items=[
            {"item_type": "decision", "labelled": True, "text_md": decision}])
        assert (made.status_code, made.json()) == (201, {"id": number, "extract_stored": True})
        listed = client.get("/api/projects/1/entries", headers=AUTH,
                            params={"limit": 1}).json()["entries"][0]
        assert {key: listed[key] for key in ("id", "content_md", "session_id", "covered_from",
                                             "covered_to")} == {
            "id": number, "content_md": f"{odd}\n{decision}", "session_id": odd,
            "covered_from": odd, "covered_to": odd}
        assert client.get("/api/projects/1/items", headers=AUTH, params={
            "entry_ids": number}).json()["items"][0]["text_md"] == decision
        assert client.get(f"/api/entries/{number}/extract",
                          headers=AUTH).json()["extract"] == odd
    with closing(db.connect()) as conn:
        assert [tuple(row) for row in conn.execute(
            "SELECT content_hash, model, prompt_version FROM entries ORDER BY id")] == [
            (odd, odd, odd) for odd in ODD]


def test_each_key_tells_every_text_apart_and_knows_a_repeat(client, capsys):
    """Every text is new once and a repeat after that, and a repeat stores nothing."""
    def entry(odd):
        return _entry(client, 1, content_hash=odd)

    def remote(odd):
        return _post(client, "projects", remote_url=f"https://h.test/a/{odd}/b", name="n")

    def path(odd):
        return _post(client, "projects", path=f"/w/{odd}", hostname="h", name="n")

    def hostname(odd):
        return _post(client, "projects", path="/w", hostname=f"{odd}.", name="n")

    for send, error in ((entry, "duplicate_entry"), (remote, "already_registered"),
                        (path, "already_registered"), (hostname, "already_registered")):
        # A remote is compared in lower case, and these differ in more than that.
        assert [send(odd).status_code for odd in ODD] == [201] * len(ODD), send.__name__
        for odd in ODD:
            again = send(odd)
            assert (again.status_code, again.json()["error"]) == (409, error)
    for expected, said in ((0, "User created"), (1, "already exists")):
        for odd in ODD:
            assert admin.main(["adduser", "--name", odd, "--email", f"{odd}@h.test"]) == expected
            printed = capsys.readouterr()
            assert said in printed.out + printed.err
    with closing(db.connect()) as conn:
        assert [conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in
                ("entries", "projects", "project_paths", "users")] == [8, 1 + 3 * 8, 2 * 8, 1 + 8]


def test_a_project_is_looked_up_by_its_exact_remote(client):
    long = LONG[:20_000]                             # what the test's client takes in a URL
    for odd in ("a\x00", "a\x01", long):
        made = _post(client, "projects", remote_url=f"https://h.test/{odd}/r").json()["id"]
        found = client.get("/api/projects", headers=AUTH,
                           params={"remote": f"https://h.test/{odd}/r"})
        assert (found.status_code, found.json()["project"]["id"]) == (200, made)
    for absent in ("a\x00\x00", "a\x01\x01", "a\x01\x02", long[:-1] + "g"):
        assert client.get("/api/projects", headers=AUTH, params={
            "remote": f"https://h.test/{absent}/r"}).status_code == 404


def test_a_text_that_was_not_committed_is_no_duplicate(client):
    key = LONG + "\x00\x01"
    with closing(db.connect()) as conn:
        storage.begin_write(conn)
        conn.execute("INSERT INTO entries (project_id, user_id, session_id, content_md, "
                     "content_hash, created_at) VALUES (1, 1, 's', 'c', ?, 't')", (key,))
        conn.rollback()
    assert [_entry(client, 1, content_hash=key).status_code for _ in range(3)] == [201, 409, 409]


@pytest.mark.parametrize("other_key", ["model", "session_id"])
def test_a_repeat_of_another_long_key_is_a_fault_whatever_the_text(client, other_key):
    """A key this version does not know, on a text of any kind: the entry is not stored, so
    the answer cannot be that it already was."""
    with closing(db.connect()) as conn:
        storage.begin_write(conn)
        on = storage.digest(other_key) if storage.is_postgres(conn) else other_key
        conn.execute(f"CREATE UNIQUE INDEX entries_content_hash_{other_key} ON entries ({on})")
        conn.commit()
    for number, odd in enumerate(ODD):
        first, second = (_entry(client, 0, **{"session_id": f"{number}.{n}", other_key: odd,
                                              "content_hash": f"{number}.{n}"}) for n in (0, 1))
        assert (first.status_code, second.status_code) == (201, 500)
        assert LONG[:64] not in second.text
    with closing(db.connect()) as conn:
        assert conn.execute("SELECT count(*) FROM entries").fetchone()[0] == len(ODD)


@pytest.mark.parametrize("q, found", [
    # Text: a NUL or a U+0001 separates words, as any control character does.
    ("alpha", [1, 2, 4]), ("beta", [1, 2]), ('"alpha beta"', [1, 2]), ("alphabeta", [3]),
    ("omega", [1]), ("retry", [1]),
    # Query: FTS5 reads a C string, so an expression ends at a NUL ...
    ("alph*\x00 zzz", [1, 2, 3, 4]), ("(alpha)\x00\"", [1, 2, 4]), ('"beta"\x00', [1, 2]),
    # ... and a bare word is quoted, so a NUL in it leaves the quote open.
    ("alpha\x00beta", 422), ("alpha\x00", 422), ("\x00", 422), ('"alpha\x00beta"', 422),
    ("\x00alph*", 422),
    # U+0001 is a character of a word that has no letter, alone or inside quotes.
    ("alpha\x01beta", [1, 2]), ('"alpha\x01beta"', [1, 2]), ("\x01", []), ("alpha \x01", [1, 2, 4]),
])
def test_a_search_finds_the_same_entries_around_control_characters(client, q, found):
    decision = "- decision: Retry\x00now"
    for number, text in enumerate((f"alpha\x00beta \x01\x01 omega\n{decision}", "alpha\x01beta",
                                   "alphabeta", "alpha"), 1):
        _entry(client, number, text, items=[{"item_type": "decision", "labelled": True,
                                             "text_md": decision}] if number == 1 else None)
    answer = client.get("/api/projects/1/entries", headers=AUTH, params={"q": q})
    items = client.get("/api/projects/1/items", headers=AUTH, params={"q": q, "entry_ids": 1})
    if found == 422:
        assert [(a.status_code, a.json()["error"]) for a in (answer, items)] == [
            (422, "invalid_query")] * 2
        return
    assert (answer.status_code, items.status_code) == (200, 200)
    assert sorted(entry["id"] for entry in answer.json()["entries"]) == found
    assert [item["match"] for item in items.json()["items"]] == [q == "retry"]


# --------------------------------------------------------------------------- #
# "Already stored" is said only of what is stored                              #
# --------------------------------------------------------------------------- #
# The columns of each table that a copy of its first row needs.
COPIED = {
    "entries": "project_id, user_id, session_id, content_md, content_hash, created_at",
    "projects": "canonical_remote, name, created_at",
    "project_paths": "project_id, user_id, path, hostname, created_at",
    "entry_links": "from_entry, to_entry, kind, created_at",
    "item_links": "from_item, to_item, kind, created_by, created_at",
    "recall_feedback": "user_id, project_id, item_id, verdict, note, feedback_hash, created_at",
    "users": "name, email, token_hash, created_at",
}


def _on_insert(when: str, table: str, statement: str) -> None:
    """``statement`` runs before or after each insert of a request into ``table``."""
    with closing(db.connect()) as conn:
        storage.begin_write(conn)
        if storage.is_postgres(conn):
            conn.execute("CREATE FUNCTION synced() RETURNS trigger LANGUAGE plpgsql AS "
                         f"$$ BEGIN {statement}; RETURN NEW; END $$")
            conn.execute(f"CREATE TRIGGER synced {when} INSERT ON {table} FOR EACH ROW "
                         "WHEN (pg_trigger_depth() = 0) EXECUTE FUNCTION synced()")
        else:
            conn.execute(f"CREATE TRIGGER synced {when} INSERT ON {table} "
                         f"BEGIN {statement}; END")
        conn.commit()


def _without_trigger(table: str) -> None:
    with closing(db.connect()) as conn:
        storage.begin_write(conn)
        conn.execute("DROP TRIGGER synced" + (f" ON {table}" if storage.is_postgres(conn) else ""))
        conn.commit()


def _rows(table: str) -> int:
    with closing(db.connect()) as conn:
        return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


@pytest.fixture
def sender(client, capsys):
    """``send(table, n)``: the request that stores text number ``n`` in ``table``, and what
    it answers: ``stored``, ``duplicate`` or ``fault``."""
    for number in range(1, 5):
        _entry(client, number, f"- fact: {number}", items=[
            {"item_type": "fact", "labelled": True, "text_md": f"- fact: {number}"}])

    def adduser(n: int) -> str:
        try:
            code = admin.main(["adduser", "--name", "n", "--email", f"{n}@example.test"])
        except storage.INTEGRITY_ERRORS:
            code = 500
        said = capsys.readouterr()
        assert ("already exists" in said.err) == (code == 1)
        assert ("TOKEN" in said.out) == (code == 0)
        return {0: "stored", 1: "duplicate", 500: "fault"}[code]

    def send(table: str, n: int) -> str:
        if table == "users":
            return adduser(n)
        pair = {1: (2, 1), 2: (4, 3), 3: (3, 1)}[n]
        route, body, duplicate = {
            "entries": ("entries", {"project_remote": REMOTE, "session_id": "s",
                                    "content_md": "c", "content_hash": f"key {n}"},
                        "duplicate_entry"),
            "projects": ("projects", {"remote_url": f"github.com/acme/p{n}"},
                         "already_registered"),
            "project_paths": ("projects", {"path": f"/w/{n}", "hostname": "h"},
                              "already_registered"),
            "entry_links": ("links", {"from_entry": pair[0], "to_entry": pair[1],
                                      "kind": "supersedes"}, "duplicate_link"),
            "item_links": ("item-links", {"from": f"{pair[0]}.1", "to": f"{pair[1]}.1",
                                          "kind": "supersedes"}, "duplicate_link"),
            "recall_feedback": ("feedback", {"project_id": 1, "item": f"{n}.1",
                                             "verdict": "useful", "note": "n"},
                                "duplicate_feedback"),
        }[table]
        answer = _post(client, route, **body)
        if answer.status_code == 201:
            return "stored"
        assert (answer.status_code, answer.json()["error"]) in (
            (409, duplicate), (500, "internal_error"))
        return "duplicate" if answer.status_code == 409 else "fault"

    return send


@pytest.mark.parametrize("table", COPIED)
def test_a_repeat_that_a_trigger_writes_is_not_a_repeat_of_the_request(sender, table):
    """The trigger inserts a copy of a stored row, so the key that is violated is the very
    one the request may repeat, and the text of the request is stored nowhere."""
    assert [sender(table, 1), sender(table, 1)] == ["stored", "duplicate"]
    with closing(db.connect()) as conn:
        stored = conn.execute(f"SELECT max(id) FROM {table}").fetchone()[0]
    before = _rows(table), _rows("projects")
    _on_insert("BEFORE", table, f"INSERT INTO {table} ({COPIED[table]}) "
                                f"SELECT {COPIED[table]} FROM {table} WHERE id = {stored}")
    assert [sender(table, 2), sender(table, 2)] == ["fault", "fault"]
    assert sender(table, 1) == "duplicate"           # this one is stored, trigger or not
    assert (_rows(table), _rows("projects")) == before
    _without_trigger(table)
    assert [sender(table, 2), sender(table, 2)] == ["stored", "duplicate"]
    assert _rows(table) == before[0] + 1


@pytest.mark.parametrize("table, then", [("entries", "entry_items"),
                                         ("project_paths", "project_paths")])
def test_a_row_that_was_only_in_the_failed_transaction_is_not_stored(client, table, then):
    """The row of the request is inserted, and the statement after it repeats that very row.
    Its key is there until the rollback, and nowhere after it."""
    def send():
        if table == "project_paths":
            return _post(client, "projects", path="/w", hostname="h").status_code
        return _entry(client, 1, "- fact: x", items=[
            {"item_type": "fact", "labelled": True, "text_md": "- fact: x"}]).status_code

    projects = _rows("projects")
    row = "id = NEW.entry_id" if then == "entry_items" else "id = NEW.id"
    _on_insert("AFTER", then, f"INSERT INTO {table} ({COPIED[table]}) "
                              f"SELECT {COPIED[table]} FROM {table} WHERE {row}")
    assert [send(), send()] == [500, 500]
    assert (_rows(table), _rows("projects")) == (0, projects)
    _without_trigger(then)
    assert [send(), send()] == [201, 409]


def test_a_revoked_link_is_not_the_active_one(client, sender):
    """The pair was linked and taken back. A trigger repeats another active link."""
    assert [sender("item_links", 2), sender("item_links", 1)] == ["stored", "stored"]
    assert _post(client, "item-links/2/revoke", reason="wrong").status_code == 200
    _on_insert("BEFORE", "item_links", f"INSERT INTO item_links ({COPIED['item_links']}) "
               f"SELECT {COPIED['item_links']} FROM item_links WHERE id = 1")
    assert sender("item_links", 1) == "fault"
    _without_trigger("item_links")
    assert [sender("item_links", 1), sender("item_links", 1)] == ["stored", "duplicate"]


@pytest.mark.parametrize("odd", ["a\x00", "a\x01", "back\\slash \\x41", LONG + "\x00"],
                         ids=["nul", "u+0001", "backslash", "long"])
def test_the_exact_text_decides_whatever_it_holds(client, odd):
    _entry(client, 1, content_hash="stored")
    assert [_entry(client, 1, content_hash=odd).status_code for _ in range(2)] == [201, 409]
    _on_insert("BEFORE", "entries", f"INSERT INTO entries ({COPIED['entries']}) "
               f"SELECT {COPIED['entries']} FROM entries WHERE id = 1")
    assert [_entry(client, 1, content_hash=text).status_code
            for text in (odd, odd + "\x01", "stored")] == [409, 500, 409]


def test_what_is_stored_is_looked_up_outside_any_transaction(client):
    """Inside one, the row that is about to be rolled back would be found. The caller's
    work is not touched by the refusal."""
    _entry(client, 1, content_hash="stored")
    sql = ("INSERT INTO entries (project_id, user_id, session_id, content_md, content_hash, "
           "created_at) VALUES (1, 1, 's', 'c', ?, 't')")
    with closing(db.connect()) as conn:
        storage.begin_write(conn)
        conn.execute(sql, ("mine",))
        with pytest.raises(storage.INTEGRITY_ERRORS) as refused:
            conn.execute(sql, ("stored",))
        with pytest.raises(storage.Error, match="transaction"):
            storage.already_stored(conn, refused.value, "entries", "stored")
        assert conn.in_transaction
        conn.commit()
        assert storage.already_stored(conn, refused.value, "entries", "stored") is True
        assert storage.already_stored(conn, refused.value, "entries", "absent") is False
        assert storage.already_stored(conn, refused.value, "users", "dev1@example.test") is False
    assert _rows("entries") == 2


@pytest.mark.parametrize("begin", [True, False], ids=["begun", "begun-by-its-write"])
@pytest.mark.parametrize("note", ["said", "new"], ids=["duplicate", "new"])
def test_feedback_does_not_end_the_transaction_of_its_caller(client, sender, note, begin):
    """It commits and rolls back what it writes, so it takes no part in a transaction that
    is already open: the caller's writes are neither kept nor lost by it."""
    def say(conn, note):
        return feedback.insert(conn, user_id=1, project_id=1, item_id=1, verdict="useful",
                               note=note, created_at="2026-01-01T00:00:00Z")

    def name(conn):
        return conn.execute("SELECT name FROM users WHERE id = 1").fetchone()[0]

    with closing(db.connect()) as conn, closing(db.connect()) as other:
        say(conn, "said")
        for ends, kept in ((conn.rollback, "dev1"), (conn.commit, "renamed")):
            if begin:
                storage.begin_write(conn)
            conn.execute("UPDATE users SET name = 'renamed' WHERE id = 1")
            with pytest.raises(storage.ERRORS) as refused:
                say(conn, note)
            assert not isinstance(refused.value, storage.INTEGRITY_ERRORS)
            assert conn.in_transaction
            assert (name(conn), name(other)) == ("renamed", "dev1")
            assert conn.execute("SELECT count(*) FROM recall_feedback").fetchone()[0] == 1
            ends()
            assert name(other) == kept
        # Outside a transaction it works as ever, on this connection and on a new one.
        with pytest.raises(feedback.Duplicate):
            say(conn, "said")
        assert not conn.in_transaction
        assert say(conn, "new") > 0 and not conn.in_transaction
    with closing(db.connect()) as conn:
        with pytest.raises(feedback.Duplicate):
            say(conn, "new")
        assert say(conn, "newer") > 0
    assert _rows("recall_feedback") == 3
    assert [sender("recall_feedback", 2), sender("recall_feedback", 2)] == ["stored", "duplicate"]


@pytest.mark.parametrize("cause, created_at, sqlite_says, postgresql_says", [
    ("no table", "2026-01-01T00:00:00Z", "no such table: recall_feedback", "SQLSTATE 42P01"),
    ("a value of no type", object(), "type 'object' is not supported", "ProgrammingError"),
    ("a text that is not Unicode", "\ud800", "surrogates not allowed", "surrogates not allowed"),
], ids=["no-table", "no-type", "not-unicode"])
def test_feedback_that_fails_gives_the_write_lock_back(
        client, sender, cause, created_at, sqlite_says, postgresql_says):
    """Whatever the failure, and while the connection that failed stays open."""
    def say(conn, note, created_at="2026-01-01T00:00:00Z"):
        return feedback.insert(conn, user_id=1, project_id=1, item_id=1, verdict="useful",
                               note=note, created_at=created_at)

    def rename(conn, old, new):
        """A write of another connection, which does not wait for the lock."""
        if storage.is_postgres(conn):
            conn.begin(wait_ms=200)
        else:
            conn.execute("PRAGMA busy_timeout = 200")
            storage.begin_write(conn)
        conn.execute(f"ALTER TABLE {old} RENAME TO {new}")
        conn.execute("UPDATE users SET name = ? WHERE id = 1", (new,))
        conn.commit()

    with closing(db.connect()) as conn, closing(db.connect()) as other:
        if cause == "no table":
            rename(other, "recall_feedback", "held")
        for _ in range(2):
            with pytest.raises((*storage.ERRORS, UnicodeEncodeError)) as failed:
                say(conn, "n", created_at)
            assert (postgresql_says if storage.is_postgres(conn) else sqlite_says) in str(
                failed.value)
            assert not isinstance(failed.value, storage.INTEGRITY_ERRORS)
            assert not conn.in_transaction
        if cause == "no table":
            assert sender("recall_feedback", 2) == "fault"
            rename(other, "held", "recall_feedback")
        else:
            rename(other, "recall_feedback", "held")
            rename(other, "held", "recall_feedback")
        assert conn.execute("SELECT name FROM users WHERE id = 1").fetchone()[0] == (
            "recall_feedback")
        assert conn.execute("SELECT count(*) FROM recall_feedback").fetchone()[0] == 0
        # The connection that failed works again, and knows a repeat.
        assert say(conn, "n") > 0
        with pytest.raises(feedback.Duplicate):
            say(conn, "n")
        assert not conn.in_transaction
    assert [sender("recall_feedback", 2), sender("recall_feedback", 2)] == ["stored", "duplicate"]
