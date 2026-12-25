"""The server's persistence on a real PostgreSQL 17 (`pg_support.postgres`).

One container serves the module, and each test gets its own empty database in it. The
expected values are literals; none comes from running SQLite next to it.
"""
import random
import threading
import zlib
from concurrent.futures import ThreadPoolExecutor
from itertools import count
from urllib.parse import urlsplit, urlunsplit

import pytest
from fastapi.testclient import TestClient

from server import access, admin, auth, auth_events, db, extracts, feedback, items, search, storage
from server.tests.pg_support import postgres

VARIABLES = ("LOOM_DB_BACKEND", "LOOM_DATABASE_URL", "LOOM_DB")
_NUMBERS = count(1)
# The tables with a unique key that a caller can expect to violate.
KEYED = ("users", "projects", "project_paths", "entries", "entry_links", "item_links",
         "recall_feedback")


@pytest.fixture(scope="module")
def cluster():
    with postgres() as url:
        yield url


@pytest.fixture
def url(cluster, monkeypatch):
    """An empty database of its own, and the configuration that selects it."""
    import psycopg

    name = f"t{next(_NUMBERS)}"
    with psycopg.connect(cluster, autocommit=True) as conn:
        # Not the C collation: an ORDER BY that relied on it would pass by luck.
        conn.execute(f"CREATE DATABASE {name} TEMPLATE template0 LOCALE 'en_US.utf8'")
    own = urlunsplit(urlsplit(cluster)._replace(path=f"/{name}"))
    for variable in VARIABLES:
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("LOOM_DATABASE_URL", own)
    monkeypatch.setenv("LOOM_CLIENT_IP_SOURCE", "fly-client-ip")
    monkeypatch.setenv("FLY_APP_NAME", "loom-test")
    return own


@pytest.fixture
def conn(url):
    connection = db.init_db()
    yield connection
    connection.close()


def _user(conn, name="dev1") -> int:
    return storage.insert(
        conn, "INSERT INTO users (name, email, token_hash, created_at) VALUES (?, ?, ?, ?)",
        (name, f"{name}@example.test", db.hash_token(name), "2026-01-01T00:00:00Z"))


def _count(conn, table: str) -> int:
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


# --------------------------------------------------------------------------- #
# Schema                                                                       #
# --------------------------------------------------------------------------- #
TABLES = {"users", "projects", "project_paths", "entries", "entry_item_types", "entry_items",
          "entry_links", "item_links", "device_tokens", "enrolment_codes", "ui_login_codes",
          "ui_sessions", "recall_events", "recall_feedback", "auth_events", "entry_extracts"}


def _tables(conn) -> set[str]:
    return {row["relname"] for row in conn.execute(
        "SELECT relname FROM pg_class WHERE relkind = 'r' "
        "AND relnamespace = 'public'::regnamespace")}


def test_init_twice_creates_the_schema_once_and_keeps_the_rows(url):
    first = db.init_db()
    assert TABLES <= _tables(first)
    assert _user(first) == 1
    first.commit()
    first.close()

    second = db.init_db()
    try:
        assert not second.in_transaction
        assert [tuple(row) for row in second.execute("SELECT id, name, active, role FROM users")
                ] == [(1, "dev1", 1, "member")]
        assert _count(second, "loom_schema") == 1
    finally:
        second.close()


def test_simultaneous_starts_on_an_empty_database_create_one_schema(url):
    def start(_):
        db.init_db().close()

    with ThreadPoolExecutor(6) as pool:
        list(pool.map(start, range(6)))
    conn = db.connect()
    try:
        assert TABLES <= _tables(conn) and _count(conn, "loom_schema") == 1
    finally:
        conn.close()


def test_the_columns_are_those_of_a_sqlite_database(conn, tmp_path):
    """Names, order aside, and nullability; ids and every other integer hold 64 bits."""
    lite = db.init_db(str(tmp_path / "reference.db"))
    try:
        expected = {table: {row["name"]: bool(row["notnull"] or row["pk"]) for row in
                            lite.execute(f"PRAGMA table_info({table})")} for table in TABLES}
    finally:
        lite.close()
    found: dict = {table: {} for table in TABLES}
    kinds = set()
    for row in conn.execute("SELECT table_name, column_name, is_nullable, data_type, "
                            "collation_name FROM information_schema.columns "
                            "WHERE table_schema = 'public'"):
        if row["table_name"] in found:
            found[row["table_name"]][row["column_name"]] = row["is_nullable"] == "NO"
            kinds.add((row["data_type"], row["collation_name"]))
    assert found == expected
    assert kinds == {("bigint", None), ("text", "C"), ("bytea", None)}


def test_a_second_start_takes_no_lock(url):
    db.init_db().close()
    holder = db.connect()
    try:
        holder.begin()
        db.init_db().close()              # would wait for `holder`, and fail after a minute
    finally:
        holder.close()


def test_a_role_without_privileges_owns_a_database(cluster, url, monkeypatch):
    import psycopg

    with psycopg.connect(cluster, autocommit=True) as conn:
        conn.execute("CREATE ROLE plain LOGIN PASSWORD 'plain'")
        conn.execute("CREATE DATABASE plain OWNER plain TEMPLATE template0")
        conn.execute("CREATE DATABASE latin TEMPLATE template0 ENCODING 'LATIN1' LOCALE 'C'")
    parts = urlsplit(cluster)
    monkeypatch.setenv("LOOM_DATABASE_URL", urlunsplit(parts._replace(
        netloc=f"plain:plain@{parts.hostname}:{parts.port}", path="/plain")))
    conn = db.init_db()
    assert _user(conn) == 1
    conn.close()
    monkeypatch.setenv("LOOM_DATABASE_URL", urlunsplit(parts._replace(path="/latin")))
    with pytest.raises(storage.ConfigError, match="UTF8"):
        db.init_db()


def test_a_database_that_holds_someone_elses_tables_is_refused_and_left_alone(url):
    conn = db.connect()
    conn.begin()
    conn.execute("CREATE TABLE users (id int, theirs text)")
    conn.commit()
    conn.close()
    with pytest.raises(storage.ConfigError, match="users"):
        db.init_db()
    conn = db.connect()
    try:
        assert _tables(conn) == {"users"}
    finally:
        conn.close()


def test_a_schema_step_that_fails_leaves_nothing(url, monkeypatch):
    from server import pg_schema

    monkeypatch.setattr(pg_schema, "MIGRATIONS",
                        (*pg_schema.MIGRATIONS, ("CREATE TABLE extra (id bigint)", "SELECT 1/0")))
    with pytest.raises(storage.Error):
        db.init_db()
    conn = db.connect()
    try:
        assert _tables(conn) == set()
    finally:
        conn.close()


def test_a_newer_step_is_applied_once_to_an_existing_database(url, monkeypatch):
    from server import pg_schema

    conn = db.init_db()
    _user(conn)
    conn.commit()
    conn.close()
    step = ("ALTER TABLE users ADD COLUMN nickname TEXT NOT NULL DEFAULT 'none'",)
    monkeypatch.setattr(pg_schema, "MIGRATIONS", (*pg_schema.MIGRATIONS, step))
    for _ in range(2):
        db.init_db().close()
    monkeypatch.undo()
    monkeypatch.setenv("LOOM_DATABASE_URL", url)
    conn = db.init_db()                    # and an older server still starts on it
    try:
        assert conn.execute("SELECT nickname FROM users").fetchone()[0] == "none"
    finally:
        conn.close()


@pytest.mark.parametrize("sql", [
    "INSERT INTO entry_items (entry_id, ordinal, item_type, labelled, text_md) "
    "VALUES (1, 0, 'fact', 1, 'x')",
    "INSERT INTO entry_items (entry_id, ordinal, item_type, labelled, text_md) "
    "VALUES (1, 1, 'opinion', 1, 'x')",
    "INSERT INTO entry_items (entry_id, ordinal, item_type, labelled, text_md) "
    "VALUES (1, 1, 'fact', 2, 'x')",
    "INSERT INTO entry_item_types (entry_id, item_type) VALUES (1, 'opinion')",
    "INSERT INTO entry_links (from_entry, to_entry, kind, created_at) VALUES (1, 1, 'x', 't')",
    "INSERT INTO recall_events (user_id, project_id, source, result_count, created_at) "
    "VALUES (1, 1, 'web', 0, 't')",
    "INSERT INTO entries (project_id, user_id, session_id, content_md, content_hash, "
    "created_at) VALUES (99, 1, 's', 'c', 'h9', 't')",
])
def test_the_constraints_are_enforced_and_are_not_duplicates(conn, sql):
    _user(conn)
    conn.execute("INSERT INTO projects (name, created_at) VALUES ('p', 't')")
    conn.execute("INSERT INTO entries (project_id, user_id, session_id, content_md, "
                 "content_hash, created_at) VALUES (1, 1, 's', 'c', 'h1', 't')")
    with pytest.raises(storage.IntegrityError) as refused:
        conn.execute(sql)
    assert not any(storage.is_duplicate(refused.value, table) for table in KEYED)


# --------------------------------------------------------------------------- #
# The connection keeps sqlite3's rules                                         #
# --------------------------------------------------------------------------- #
def test_rows_are_read_by_position_and_by_name(conn):
    _user(conn)
    row = conn.execute("SELECT id, name AS who, '?' AS mark, 100 % 7 AS rest FROM users "
                       "WHERE name = ?", ("dev1",)).fetchone()
    assert (row[0], row["who"], row["mark"], row["rest"]) == (1, "dev1", "?", 2)
    assert row.keys() == ["id", "who", "mark", "rest"]
    assert dict(row) == {"id": 1, "who": "dev1", "mark": "?", "rest": 2}
    assert tuple(row) == (1, "dev1", "?", 2)
    with pytest.raises(IndexError):
        row["missing"]


def test_a_read_opens_no_transaction_and_a_write_is_only_visible_once_committed(conn):
    other = db.connect()
    try:
        assert _count(conn, "users") == 0 and not conn.in_transaction
        _user(conn)
        assert conn.in_transaction and _count(other, "users") == 0
        conn.rollback()
        assert not conn.in_transaction and _count(conn, "users") == 0
        assert _user(conn) == 2                         # the rolled-back id is not reused
        conn.commit()
        assert _count(other, "users") == 1
    finally:
        other.close()


def test_a_duplicate_inside_a_callers_transaction_leaves_the_rest_of_it_good(conn):
    _user(conn, "first")
    with pytest.raises(storage.INTEGRITY_ERRORS) as refused:
        _user(conn, "first")
    assert [table for table in KEYED if storage.is_duplicate(refused.value, table)] == ["users"]
    assert conn.in_transaction
    _user(conn, "second")
    conn.commit()
    assert [row[0] for row in conn.execute("SELECT name FROM users ORDER BY id")] == [
        "first", "second"]


def test_an_error_holds_no_value(conn):
    conn.execute("INSERT INTO users (name, email, token_hash, created_at) "
                 "VALUES ('n', 'private@example.test', 'h', 't')")
    for sql, params in [
            ("INSERT INTO users (name, email, token_hash, created_at) VALUES (?, ?, ?, ?)",
             ("n", "private@example.test", "h", "t")),
            ("INSERT INTO users (name, email, created_at) VALUES (?, ?, ?)",
             ("n", "private@example.test", "t")),
            ("SELECT CAST(? AS BIGINT)", ("private@example.test",))]:
        with pytest.raises(storage.Error) as failed:
            conn.execute(sql, params)
        assert "private" not in str(failed.value) + repr(failed.value)
        assert failed.value.__context__ is None and failed.value.__cause__ is None


def test_a_wrong_password_is_reported_without_it(url, monkeypatch):
    parts = urlsplit(url)
    monkeypatch.setenv("LOOM_DATABASE_URL", urlunsplit(parts._replace(
        netloc=f"loom:not-the-pass@{parts.hostname}:{parts.port}")))
    with pytest.raises(storage.ConnectionFailed, match="authentication failed") as failed:
        db.connect()
    assert "not-the-pass" not in str(failed.value)


def test_a_primary_key_collision_is_a_fault_and_not_a_duplicate(conn):
    conn.execute("INSERT INTO users (id, name, email, token_hash, created_at) OVERRIDING "
                 "SYSTEM VALUE VALUES (1, 'a', 'a@example.test', 'h', 't')")
    with pytest.raises(storage.IntegrityError) as refused:
        _user(conn, "b")                                # the identity still starts at 1
    assert not any(storage.is_duplicate(refused.value, table) for table in KEYED)


def test_a_writer_waits_for_the_one_before_it_and_gives_up_in_time(conn, monkeypatch):
    other = db.connect()
    try:
        storage.begin_write(conn)
        with pytest.raises(storage.Error, match="55P03"):
            other.begin(wait_ms=100)
        assert not other.in_transaction
        conn.commit()
        storage.begin_write(other)
        other.rollback()
    finally:
        other.close()


# --------------------------------------------------------------------------- #
# The API                                                                      #
# --------------------------------------------------------------------------- #
@pytest.fixture
def client(url):
    from server.app import app

    with TestClient(app, base_url="https://testserver") as test_client:
        yield test_client


@pytest.fixture
def token(client):
    """`Authorization` of a user whose permanent token is `t1`."""
    conn = db.connect()
    try:
        conn.execute("INSERT INTO users (name, email, token_hash, created_at) VALUES "
                     "('dev1', 'dev1@example.test', ?, '2026-01-01T00:00:00Z')",
                     (db.hash_token("t1"),))
        conn.commit()
    finally:
        conn.close()
    return {"Authorization": "Bearer t1"}


REMOTE = "github.com/acme/alpha"
DECISION, FACT = "- decision: Retry the webhook", "- fact: The queue is durable"


def _entry(client, token, number: int, *, remote=REMOTE, **fields):
    body = {"project_remote": remote, "session_id": f"s{number}", "content_hash": f"h{number}",
            "content_md": f"entry {number}\n{DECISION} {number}\n{FACT} {number}", **fields}
    return client.post("/api/entries", headers=token, json=body)


def _with_items(number: int) -> dict:
    return {"items": [
        {"item_type": "decision", "labelled": True, "text_md": f"{DECISION} {number}"},
        {"item_type": "fact", "labelled": False, "text_md": f"{FACT} {number}"}]}


def test_registering_listing_and_looking_up_a_project(client, token):
    made = client.post("/api/projects", headers=token,
                       json={"remote_url": "git@github.com:acme/alpha.git"})
    assert (made.status_code, made.json()) == (201, {
        "id": 1, "canonical_remote": REMOTE, "name": "alpha", "store_extracts": True})
    again = client.post("/api/projects", headers=token,
                        json={"remote_url": "https://github.com/acme/alpha"})
    assert again.status_code == 409
    assert again.json()["project"]["id"] == 1 and again.json()["registered_by"] == "dev1"
    local = {"path": "/work/beta", "hostname": "laptop"}
    assert client.post("/api/projects", headers=token, json=local).json()["name"] == "beta"
    assert client.post("/api/projects", headers=token, json=local).status_code == 409
    listed = client.get("/api/projects", headers=token).json()["projects"]
    assert [(p["canonical_remote"], p["name"], p["created_by"]) for p in listed] == [
        (REMOTE, "alpha", "dev1"), (None, "beta", "dev1")]
    found = client.get("/api/projects", headers=token, params={"remote": REMOTE})
    assert found.json()["project"]["id"] == 1


@pytest.fixture
def project(client, token) -> int:
    return client.post("/api/projects", headers=token,
                       json={"remote_url": "git@github.com:acme/alpha.git"}).json()["id"]


def test_an_entry_is_stored_once_and_a_repeat_changes_nothing(client, token, project):
    first = _entry(client, token, 1, extract="what was said: ¿qué?", **_with_items(1),
                   occurred_at="2026-01-02T03:04:05Z")
    assert first.status_code == 201 and first.json()["extract_stored"] is True
    repeat = _entry(client, token, 1, **_with_items(1))
    assert (repeat.status_code, repeat.json()["error"]) == (409, "duplicate_entry")
    after = _entry(client, token, 2)
    assert after.status_code == 201 and after.json()["id"] > first.json()["id"]

    conn = db.connect()
    try:
        assert {table: _count(conn, table) for table in
                ("entries", "entry_items", "entry_item_types", "entry_extracts")} == {
            "entries": 2, "entry_items": 2, "entry_item_types": 2, "entry_extracts": 1}
    finally:
        conn.close()
    first_id = first.json()["id"]
    assert client.get(f"/api/entries/{first_id}/extract", headers=token).json() == {
        "entry_id": first_id, "extract": "what was said: ¿qué?", "chars": 20}
    listed = client.get(f"/api/projects/{project}/entries", headers=token).json()["entries"]
    assert [entry["session_id"] for entry in listed] == ["s2", "s1"]
    assert listed[1]["occurred_at"] == "2026-01-02T03:04:05Z" and "occurred_at" not in listed[0]


def test_the_listing_filters_before_it_limits(client, token, project):
    for number in range(1, 5):
        assert _entry(client, token, number,
                      **(_with_items(number) if number % 2 else {})).status_code == 201
    conn = db.connect()
    try:
        conn.executemany("UPDATE entries SET created_at = ? WHERE session_id = ?",
                         [(f"2026-01-0{n}T00:00:00Z", f"s{n}") for n in range(1, 5)])
        conn.commit()
    finally:
        conn.close()

    def sessions(**params):
        body = client.get(f"/api/projects/{project}/entries", headers=token,
                          params=params).json()
        return [entry["session_id"] for entry in body["entries"]], body["has_more"]

    assert sessions() == (["s4", "s3", "s2", "s1"], False)
    assert sessions(since="2999-01-01") == ([], False)
    assert sessions(limit=2) == (["s4", "s3"], True)
    assert sessions(type="fact", limit=1) == (["s3"], True)
    assert sessions(type="fact", limit=2) == (["s3", "s1"], False)
    # As bytes: under en_US a date sorts after its own midnight.
    assert sessions(since="2026-01-03") == (["s4", "s3"], False)
    assert sessions(since="2026-01-03T00:00:00Z") == (["s4"], False)


def test_links_change_the_served_status(client, token, project):
    old, new = (_entry(client, token, n, **_with_items(n)).json()["id"] for n in (1, 2))

    def link(kind, source=new, target=old):
        return client.post("/api/links", headers=token, json={
            "from_entry": source, "to_entry": target, "kind": kind})

    assert link("supersedes").status_code == 201
    assert link("supersedes").json()["error"] == "duplicate_link"
    assert link("duplicates").json()["error"] == "contradictory_link"
    assert link("supersedes", old, new).status_code == 422
    assert link("supersedes", new, 10**20).status_code == 404
    listed = client.get(f"/api/projects/{project}/entries", headers=token).json()["entries"]
    assert [entry["status"] for entry in listed] == ["current", "superseded"]

    def link_items(kind="supersedes"):
        return client.post("/api/item-links", headers=token, json={
            "from": f"{new}.1", "to": f"{old}.1", "kind": kind, "origin": "manual"})

    made = link_items()
    assert made.status_code == 201
    assert link_items().json()["error"] == "duplicate_link"
    assert link_items("duplicates").json()["error"] == "contradictory_link"
    found = client.get(f"/api/projects/{project}/items", headers=token,
                       params={"entry_ids": f"{old},{new}"}).json()["items"]
    assert [(i["entry_id"], i["ordinal"], i["item_type"], i["labelled"], i["status"])
            for i in found] == [
        (old, 1, "decision", True, "superseded"), (old, 2, "fact", False, "current"),
        (new, 1, "decision", True, "current"), (new, 2, "fact", False, "current")]
    revoke = f"/api/item-links/{made.json()['id']}/revoke"
    assert client.post(revoke, headers=token, json={"reason": "wrong"}).status_code == 200
    assert client.post(revoke, headers=token, json={"reason": "wrong"}).status_code == 409
    assert link_items("duplicates").status_code == 201


def test_feedback_recall_and_totals(client, token, project):
    entry = _entry(client, token, 1, **_with_items(1)).json()["id"]

    def say(verdict, note="n"):
        return client.post("/api/feedback", headers=token, json={
            "project_id": project, "item": f"{entry}.1", "verdict": verdict, "note": note})

    assert say("useful").status_code == 201
    assert say("useful").json()["error"] == "duplicate_feedback"
    assert say("stale").status_code == 201
    client.get(f"/api/projects/{project}/entries",
               headers={**token, "X-Loom-Source": "skill"})
    stats = client.get("/api/stats", headers=token).json()
    assert stats == {"since": None, "recalls": {"skill": 1, "cli": 0},
                     "feedback": {"useful": 1, "not_applicable": 0, "stale": 1},
                     "top_useful": [{"item": f"{entry}.1", "project": "alpha",
                                     "item_type": "decision", "useful": 1}]}
    assert client.get("/api/stats", headers=token,
                      params={"since": "2999-01-01"}).json()["top_useful"] == []


def test_a_machine_enrols_renews_and_opens_the_ui(client, token):
    conn = db.connect()
    try:
        _, _, code, _ = auth.invite(conn, "dev2@example.test", "dev2", 3600, role="admin")
    finally:
        conn.close()
    enrolled = client.post("/api/enroll", json={"code": code, "device_name": "laptop"})
    assert enrolled.status_code == 201 and enrolled.json()["user"]["name"] == "dev2"
    assert client.post("/api/enroll", json={"code": code, "device_name": "x"}).status_code == 401
    bearer = {"Authorization": f"Bearer {enrolled.json()['token']}"}
    renewed = client.post("/api/device-tokens/renew", headers=bearer)
    # A retry of a lost answer: the first successor dies and the second one lives.
    second = client.post("/api/device-tokens/renew", headers=bearer)
    assert (renewed.status_code, second.status_code) == (201, 201)
    assert client.get("/api/me", headers={
        "Authorization": f"Bearer {renewed.json()['token']}"}).status_code == 401
    live = {"Authorization": f"Bearer {second.json()['token']}"}
    assert client.get("/api/me", headers=live).json()["role"] == "admin"

    login = client.post("/api/ui-login", headers=live).json()["code"]
    assert client.post("/ui/session", json={"code": login}).status_code == 204
    assert client.post("/ui/session", json={"code": login}).status_code == 401
    for page in ("/ui/", "/ui/machines", "/ui/admin/users", "/ui/usage"):
        assert client.get(page).status_code == 200, page
    events = client.get("/api/me", headers=live).json()["events"]
    assert [event["event"] for event in events] == ["ui_signin"]

    conn = db.connect()
    try:
        assert auth.revoke(conn, 1) == 2                # any id names the whole chain
        assert auth.orphans(conn) == []
    finally:
        conn.close()
    assert client.get("/api/me", headers=live).status_code == 401
    assert client.get("/ui/").status_code == 401


def test_the_pages_of_a_project(client, token, project):
    old, new = (_entry(client, token, n, **_with_items(n)).json()["id"] for n in (1, 2))
    client.post("/api/item-links", headers=token, json={
        "from": f"{new}.1", "to": f"{old}.1", "kind": "supersedes"})
    login = client.post("/api/ui-login", headers=token).json()["code"]
    client.post("/ui/session", json={"code": login})
    page = f"/ui/projects/{project}"
    current = client.get(page).text
    assert "Retry the webhook 2" in current and "Retry the webhook 1" not in current
    for path in ("/ui/", f"{page}?tab=timeline&since=2026-01-01", f"{page}?tab=curation",
                 f"/ui/items/{old}.1", f"/ui/entries/{new}", "/ui/usage?since=all"):
        assert client.get(path).status_code == 200, path
    assert client.get(f"/ui/projects/{2**63 - 1}").status_code == 404


def test_text_postgresql_cannot_store_is_a_fault_like_any_other(token, project):
    """An open limitation of D28 (SQLite stores both), so this fixes no behaviour of its own:
    the API gets no new answer, the text is not shown, and nothing is stored."""
    from server.app import app

    unique = "".join(db.hash_token(str(n)) for n in range(100))     # 6,400 bytes, no pattern
    with TestClient(app, raise_server_exceptions=False) as client:
        for wrong in ({"content_md": "marker\x00"}, {"content_hash": unique}):
            refused = _entry(client, token, 1, **wrong)
            assert (refused.status_code, refused.json()["error"]) == (500, "internal_error")
            assert "marker" not in refused.text and unique[:64] not in refused.text
        listed = client.get(f"/api/projects/{project}/entries", headers=token)
        assert listed.json()["entries"] == []
        assert _entry(client, token, 1).status_code == 201


# --------------------------------------------------------------------------- #
# Failures in the middle of a write                                            #
# --------------------------------------------------------------------------- #
def _alter(conn, change: str) -> None:
    conn.begin()
    conn.execute(f"ALTER TABLE {change}")
    conn.commit()


@pytest.mark.parametrize("broken", ["entry_items", "entry_item_types", "entry_extracts",
                                    "entry_search_docs", "item_search_docs"])
def test_an_entry_whose_parts_cannot_be_stored_is_not_stored(url, client, token, project, broken):
    """A fault is a 500, never a 409 the client would read as "already stored" (F5)."""
    from server.app import app

    conn = db.connect()
    _alter(conn, f"{broken} ADD CONSTRAINT broken_content_hash CHECK (false)")
    with TestClient(app, base_url="https://testserver", raise_server_exceptions=False) as c:
        assert _entry(c, token, 1, extract="x", **_with_items(1)).status_code == 500
        assert _count(conn, "entries") == 0
        _alter(conn, f"{broken} DROP CONSTRAINT broken_content_hash")
        assert _entry(c, token, 1, extract="x", **_with_items(1)).status_code == 201
    conn.close()


def test_a_failed_transaction_is_not_reported_as_committed(conn):
    _user(conn)
    with pytest.raises(storage.Error):
        conn.execute("SELECT 1/0")
    with pytest.raises(storage.Error, match="rolled back"):
        conn.commit()
    assert not conn.in_transaction and _count(conn, "users") == 0


def test_a_write_that_skips_the_lock_is_refused(conn):
    with pytest.raises(storage.Error, match="25006"):
        conn.call(lambda raw: raw.execute("DELETE FROM users"))


def test_a_database_that_stops_answering_is_a_500_and_never_a_401(client, token, monkeypatch):
    from server.app import app

    monkeypatch.setenv("LOOM_DATABASE_URL", "postgresql://u:marker@127.0.0.1:1/marker")
    answer = TestClient(app, raise_server_exceptions=False).get("/api/me", headers=token)
    assert (answer.status_code, answer.json()["error"]) == (500, "internal_error")
    assert "marker" not in answer.text


def test_a_lost_connection_leaves_nothing_and_the_next_one_works(conn):
    _user(conn)
    other = db.connect()
    try:
        other.raw.execute("SELECT pg_terminate_backend(%s)", (conn.raw.info.backend_pid,))
        with pytest.raises(storage.Error):
            _user(conn, "dev2")
        conn.rollback()
        assert _count(other, "users") == 0
        _user(other, "dev3")
        other.commit()
    finally:
        other.close()


def test_functions_join_a_callers_transaction(conn):
    user = _user(conn)
    auth_events.record(conn, actor_user_id=None, event="promoted", target_type="user",
                       target_id=user)
    auth.set_role(conn, user, "admin", audit=auth.CLI_AUDIT)
    conn.rollback()
    assert _count(conn, "users") == 0 and _count(conn, "auth_events") == 0


# --------------------------------------------------------------------------- #
# Concurrency                                                                  #
# --------------------------------------------------------------------------- #
def test_simultaneous_entries_are_all_stored(client, token, project):
    """And an id that is visible never gets a lower one after it: curation keeps the
    highest id it has seen."""
    seen, done = [], threading.Event()

    def watch():
        own = db.connect()
        try:
            while not done.is_set():
                seen.append([row[0] for row in own.execute("SELECT id FROM entries ORDER BY id")])
        finally:
            own.close()

    watcher = threading.Thread(target=watch)
    watcher.start()
    try:
        with ThreadPoolExecutor(20) as pool:
            answers = list(pool.map(lambda n: _entry(client, token, n, **_with_items(n)),
                                    range(40)))
    finally:
        done.set()
        watcher.join()
    assert [answer.status_code for answer in answers] == [201] * 40
    assert all(later[:len(earlier)] == earlier for earlier, later in zip(seen, seen[1:]))
    conn = db.connect()
    try:
        assert _count(conn, "entries") == 40 and _count(conn, "entry_items") == 80
    finally:
        conn.close()


def test_the_same_write_sent_at_once_is_stored_once(client, token, project):
    target, source = (_entry(client, token, n, **_with_items(n)).json()["id"] for n in (1, 2))

    def race(send, sizes=8):
        with ThreadPoolExecutor(sizes) as pool:
            return sorted(answer.status_code for answer in pool.map(send, range(sizes)))

    assert race(lambda _: _entry(client, token, 9)) == [201] + [409] * 7
    assert race(lambda _: client.post("/api/projects", headers=token, json={
        "remote_url": "git@github.com:acme/raced.git"})) == [201] + [409] * 7
    # The two opposite kinds: exactly one relation is stored, whichever came first.
    kinds = ("supersedes", "duplicates")
    assert race(lambda n: client.post("/api/links", headers=token, json={
        "from_entry": source, "to_entry": target, "kind": kinds[n % 2]})) == [201] + [409] * 7
    assert race(lambda n: client.post("/api/item-links", headers=token, json={
        "from": f"{source}.1", "to": f"{target}.1", "kind": kinds[n % 2]})) == [201] + [409] * 7


# Each expected unique key: its table, its name and its columns.
UNIQUE_KEYS = [
    ("users", "users_email_key", "email"),
    ("projects", "projects_canonical_remote_key", "canonical_remote"),
    ("project_paths", "project_paths_user_id_hostname_path_key", "user_id, hostname, path"),
    ("entries", "entries_content_hash_key", "content_hash"),
    ("entry_links", "entry_links_from_entry_to_entry_kind_key", "from_entry, to_entry, kind"),
    ("item_links", "idx_item_links_active", "from_item, to_item, kind"),
    ("recall_feedback", "recall_feedback_feedback_hash_key", "feedback_hash"),
]


@pytest.mark.parametrize("other_table", [False, True], ids=["same-table-name", "other-table"])
@pytest.mark.parametrize("table, key, columns", UNIQUE_KEYS, ids=[k[0] for k in UNIQUE_KEYS])
def test_a_key_of_the_same_name_in_another_schema_is_a_fault(
        client, token, project, conn, capsys, table, key, columns, other_table):
    """Index names belong to a schema. A trigger writes to a table of another one, where a
    unique index has the very name, and even the columns, of the key the request may hit."""
    old, new = (_entry(client, token, n, **_with_items(n)).json()["id"] for n in (1, 2))
    link = {"kind": "supersedes"}

    def send() -> int:
        if table == "users":
            try:
                return admin.main(["adduser", "--name", "n", "--email", "n@example.test"])
            except storage.IntegrityError:
                return 500
        route, body = {
            "projects": ("projects", {"remote_url": "github.com/acme/new"}),
            "project_paths": ("projects", {"path": "/src/new", "hostname": "laptop"}),
            "entries": ("entries", {"project_remote": REMOTE, "session_id": "s", "content_md": "t",
                                    "content_hash": "new"}),
            "entry_links": ("links", {"from_entry": new, "to_entry": old, **link}),
            "item_links": ("item-links", {"from": f"{new}.1", "to": f"{old}.1", **link}),
            "recall_feedback": ("feedback", {"project_id": project, "item": f"{old}.1",
                                             "verdict": "useful", "note": "n"}),
        }[table]
        return faulty.post(f"/api/{route}", headers=token, json=body).status_code

    from server.app import app

    faulty = TestClient(app, raise_server_exceptions=False)
    audit = f"review_ext.{'capture_audit' if other_table else table}"
    typed = ", ".join(f"{column} text" for column in columns.split(", "))
    taken = ", ".join("'taken'" for _ in columns.split(", "))
    conn.begin()
    conn.execute("CREATE SCHEMA review_ext")
    conn.execute(f"CREATE TABLE {audit} ({typed})")
    conn.execute(f"CREATE UNIQUE INDEX {key} ON {audit} ({columns})")
    conn.execute(f"INSERT INTO {audit} VALUES ({taken})")
    conn.execute("CREATE FUNCTION review_ext.audit() RETURNS trigger LANGUAGE plpgsql AS "
                 f"$$ BEGIN INSERT INTO {audit} VALUES ({taken}); RETURN NEW; END $$")
    conn.execute(f"CREATE TRIGGER audited BEFORE INSERT ON {table} "
                 "FOR EACH ROW EXECUTE FUNCTION review_ext.audit()")
    conn.commit()
    before = _count(conn, table)
    assert send() == 500
    assert _count(conn, table) == before and "already exists" not in capsys.readouterr().err

    # The control: without the trigger the same request is stored, and its repeat refused.
    conn.begin()
    conn.execute(f"DROP TRIGGER audited ON {table}")
    conn.commit()
    assert [send(), send()] == ([0, 1] if table == "users" else [201, 409])
    assert _count(conn, table) == before + 1


def test_a_key_of_the_same_name_on_other_columns_is_a_fault(client, token, project, conn):
    from server.app import app

    conn.begin()
    conn.execute("ALTER TABLE entries DROP CONSTRAINT entries_content_hash_key")
    conn.execute("CREATE UNIQUE INDEX entries_content_hash_key ON entries (model)")
    conn.commit()
    faulty = TestClient(app, raise_server_exceptions=False)
    assert [_entry(faulty, token, n, model="same").status_code for n in (1, 2)] == [201, 500]
    assert _count(conn, "entries") == 1


def test_duplicates_are_known_in_a_schema_that_is_not_public(url, monkeypatch):
    """The operator can give Loom a schema of its own with ``search_path``."""
    import psycopg

    with psycopg.connect(url, autocommit=True) as owner:
        owner.execute("CREATE SCHEMA logbook")
        owner.execute(f"ALTER DATABASE {urlsplit(url).path[1:]} SET search_path TO logbook")
    own = db.init_db()
    try:
        _user(own, "first")
        with pytest.raises(storage.IntegrityError) as refused:
            _user(own, "first")
        assert [t for t in KEYED if storage.is_duplicate(refused.value, t)] == ["users"]
        assert own.in_transaction and _count(own, "logbook.users") == 1
    finally:
        own.close()


def test_a_code_is_redeemed_once(url):
    conn = db.init_db()
    _, _, code, _ = auth.invite(conn, "dev2@example.test", "dev2", 3600)
    conn.close()
    start = threading.Barrier(6)

    def redeem(n):
        own = db.connect()
        try:
            start.wait(10)
            return auth.redeem(own, code, f"laptop{n}")
        finally:
            own.close()

    with ThreadPoolExecutor(6) as pool:
        won = [body for body in pool.map(redeem, range(6)) if body is not None]
    assert len(won) == 1


def test_of_two_admins_that_leave_at_once_one_stays(conn):
    for name in ("a", "b"):
        auth.set_role(conn, _user(conn, name), "admin")
    conn.commit()
    start = threading.Barrier(2)

    def leave(name):
        own = db.connect()
        try:
            start.wait(10)
            auth.deactivate(own, f"{name}@example.test")
            return "left"
        except auth.LastAdmin:
            return "stayed"
        finally:
            own.close()

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(leave, ("a", "b"))) == ["left", "stayed"]


# --------------------------------------------------------------------------- #
# D25 — a project outside the scope does not exist                             #
# --------------------------------------------------------------------------- #
@pytest.fixture
def two_projects(client, token):
    """Projects 1 and 2 with two entries each; entry *n*'s item 1 is a decision."""
    for name in ("alpha", "beta"):
        client.post("/api/projects", headers=token,
                    json={"remote_url": f"git@github.com:acme/{name}.git"})
    ids = {}
    for number, name in enumerate(("alpha", "alpha", "beta", "beta"), 1):
        ids[number] = _entry(client, token, number, remote=f"github.com/acme/{name}",
                             extract=f"said {number}", **_with_items(number)).json()["id"]
    conn = db.connect()
    yield conn, ids
    conn.close()


def test_every_query_applies_the_scope_before_it_counts_or_limits(two_projects):
    from server import app, ui_queries

    conn, ids = two_projects
    alpha, nothing = access.only({1}), access.only(())
    for scope, projects in ((alpha, [1]), (nothing, []), (access.EVERYTHING, [1, 2])):
        assert [row["id"] for row in app._list_projects(conn, scope)] == projects
        assert sorted(p["id"] for p in ui_queries.overview(conn, scope)) == projects
        assert (app._project_by_remote(conn, scope, "github.com/acme/beta") is None) == (
            2 not in projects)
        assert (extracts.fetch(conn, scope, ids[3]) is None) == (2 not in projects)
        assert (items.find_item(conn, scope, f"{ids[3]}.1") is None) == (2 not in projects)
        assert app._projects_of_entries(conn, scope, ids[1], ids[3]) == {
            ids[n]: p for n, p in ((1, 1), (3, 2)) if p in projects}
        rows, more = search.list_entries(conn, scope, 2, limit=1)
        assert (len(rows), more) == ((1, True) if 2 in projects else (0, False))
        assert len(items.items_for_entries(conn, scope, 2, [ids[3]])) == (
            2 if 2 in projects else 0)
    with pytest.raises(items.LinkRefused, match="No item"):
        items.create_link(conn, alpha, from_id=f"{ids[4]}.1", to_id=f"{ids[3]}.1",
                          kind="supersedes", rationale=None, user_id=1, created_at="t")

    for number in (1, 3, 4):
        feedback.insert(conn, user_id=1, project_id=1 if number < 3 else 2,
                        item_id=items.find_item(conn, access.EVERYTHING, f"{ids[number]}.1")[0],
                        verdict="useful", note="n", created_at="2026-01-01T00:00:00Z")
    assert feedback.stats(conn, alpha, None)["feedback"]["useful"] == 1
    assert [row["item"] for row in feedback.stats(conn, alpha, None)["top_useful"]] == [
        f"{ids[1]}.1"]
    assert feedback.stats(conn, nothing, None)["top_useful"] == []


def test_a_value_that_is_not_a_scope_reaches_no_query(two_projects):

    conn, _ = two_projects
    for wrong in (None, 1, {1}):
        with pytest.raises((AttributeError, TypeError)):
            search.list_entries(conn, wrong, 1)
        with pytest.raises((AttributeError, TypeError)):
            search.search_entries(conn, wrong, 1, "webhook")


# --------------------------------------------------------------------------- #
# The admin CLI                                                                #
# --------------------------------------------------------------------------- #
def test_the_admin_commands_use_the_same_database(url, client, token, project, capsys):
    def run(*argv) -> str:
        code = admin.main(list(argv))
        said = capsys.readouterr()
        assert code == 0, said.err
        return said.out

    out = run("adduser", "--name", "dev2", "--email", "dev2@example.test")
    assert "id=2" in out
    bearer = out.split("cannot be recovered):\n")[1].split()[0]
    assert client.get("/api/me", headers={
        "Authorization": f"Bearer {bearer}"}).json()["name"] == "dev2"
    assert admin.main(["adduser", "--name", "x", "--email", "dev2@example.test"]) == 1
    assert "already exists" in capsys.readouterr().err

    run("promote", "--email", "dev2@example.test")
    assert admin.main(["demote", "--email", "dev2@example.test"]) == 1
    assert "last active admin" in capsys.readouterr().err
    code = run("invite", "--email", "dev3@example.test", "--name", "dev3").split(
        "useless afterwards):\n")[1].split()[0]
    assert client.post("/api/enroll", json={
        "code": code, "device_name": "laptop"}).status_code == 201
    assert "laptop" in run("listdevices")
    run("revokedevice", "--id", "1")
    assert "No orphaned" in run("revoke-orphans")
    run("deactivate", "--email", "dev3@example.test")
    users = run("listusers")
    assert [line.split()[2] for line in users.splitlines()[1:]] == ["dev1", "dev2", "dev3"]
    assert users.splitlines()[2].split()[-1] == "admin"


# Random text, so its compressed form is long: "long" is stored out of line.
EXTRACTS = {name: "".join(random.Random(name).choices("0123456789abcdef", k=size))
            for name, size in (("short", 400), ("long", 60_000), ("other", 60_000))}


def _where(conn, name: str) -> set[str]:
    """The live files of the table that hold the stored bytes of that extract: its own, or
    those of its out-of-line values. The plain text is never stored, so it is not looked for."""
    conn.raw.execute("CHECKPOINT")
    files = conn.execute(
        "SELECT pg_read_binary_file(pg_relation_filepath(oid)) AS main, "
        "pg_read_binary_file(pg_relation_filepath(reltoastrelid)) AS toast "
        "FROM pg_class WHERE oid = 'entry_extracts'::regclass").fetchone()
    # Long values are cut into chunks of less than 2,000 bytes.
    piece = zlib.compress(EXTRACTS[name].encode(), 9)[:150]
    return {place for place in ("main", "toast") if piece in files[place]}


OTHER = "github.com/example/other"
PURGE = ["extracts", "--remote", REMOTE, "off", "--purge"]


@pytest.fixture
def stored(client, token, project, conn):
    """The entry of each extract: "other" is of another project. The control of the tests
    below: their bytes are found before the purge."""
    assert client.post("/api/projects", headers=token,
                       json={"remote_url": OTHER}).status_code == 201
    ids = {name: _entry(client, token, n, extract=EXTRACTS[name],
                        remote=OTHER if name == "other" else REMOTE).json()["id"]
           for n, name in enumerate(EXTRACTS, 1)}
    assert [_where(conn, name) for name in EXTRACTS] == [{"main"}, {"toast"}, {"toast"}]
    return ids


def _served(client, token, ids) -> dict:
    """What the API gives for each extract: its text, or the status that refuses it."""
    answers = {name: client.get(f"/api/entries/{entry}/extract", headers=token)
               for name, entry in ids.items()}
    return {name: a.json()["extract"] if a.status_code == 200 else a.status_code
            for name, a in answers.items()}


PURGED = {"short": 404, "long": 404, "other": EXTRACTS["other"]}


@pytest.mark.parametrize("has_read, reason", [
    ("entry_extracts", "in use"),                # it holds a lock on the table
    ("projects", "3 deleted rows"),              # it only has a snapshot from before the purge
], ids=["lock", "snapshot"])
def test_a_purge_during_a_backup_hides_the_extracts_and_a_second_run_removes_the_bytes(
        client, token, stored, conn, capsys, has_read, reason):
    """`pg_dump` reads every table in one REPEATABLE READ transaction, and locks each one
    some time after it took its snapshot. The backup must hold what was there."""
    _entry(client, token, 4, extract="c")
    backup = db.connect()
    backup.raw.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
    backup.execute(f"SELECT count(*) FROM {has_read}").fetchone()
    exported = backup.execute("SELECT pg_export_snapshot()").fetchone()[0]

    assert admin.main(PURGE) == 1
    said = capsys.readouterr()
    assert "Deleted 3 stored extract(s).\n" in said.out and "Rewrote" not in said.out
    assert reason in said.err and "run the same command again" in said.err
    assert _where(conn, "short") == {"main"} and _where(conn, "long") == {"toast"}
    assert _served(client, token, stored) == PURGED
    assert _entry(client, token, 5, extract="b").json()["extract_stored"] is False
    # So does a worker of a parallel dump that starts on that snapshot only now.
    worker = db.connect()
    worker.raw.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
    worker.raw.execute(f"SET TRANSACTION SNAPSHOT '{exported}'")
    for dump in (backup, worker):
        assert [zlib.decompress(row[0]).decode() for row in dump.execute(
            "SELECT body FROM entry_extracts ORDER BY entry_id")] == [*EXTRACTS.values(), "c"]
        dump.close()

    assert admin.main(PURGE) == 0
    said = capsys.readouterr().out
    assert "Deleted 0 stored extract(s).\n" in said
    assert "write-ahead log" in said and "backups" in said
    assert [_where(conn, name) for name in EXTRACTS] == [set(), set(), {"toast"}]
    assert _served(client, token, stored) == PURGED
    assert admin.main(["extracts", "--remote", REMOTE, "on"]) == 0
    assert _entry(client, token, 6, extract="b").json()["extract_stored"] is True


def test_a_purge_with_nothing_in_its_way_finishes_at_once(client, token, stored, conn, capsys):
    assert admin.main(PURGE) == 0
    assert "Deleted 2 stored extract(s).\n" in capsys.readouterr().out
    assert [_where(conn, name) for name in EXTRACTS] == [set(), set(), {"toast"}]
    assert _served(client, token, stored) == PURGED


def test_a_rewrite_that_postgresql_only_warns_about_is_not_a_success(
        url, client, token, stored, conn, capsys, monkeypatch):
    """A role that may write the rows but does not own the table: PostgreSQL skips the
    rewrite with a warning, and no error."""
    import psycopg

    role = f"writer_{urlsplit(url).path[1:]}"
    with psycopg.connect(url, autocommit=True) as owner:
        owner.execute(f"CREATE ROLE {role} LOGIN PASSWORD 'writer'")
        owner.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public "
                      f"TO {role}")
    parts = urlsplit(url)
    monkeypatch.setenv("LOOM_DATABASE_URL", urlunsplit(parts._replace(
        netloc=f"{role}:writer@{parts.hostname}:{parts.port}")))
    assert admin.main(PURGE) == 1
    said = capsys.readouterr()
    assert "Rewrote" not in said.out and "did not confirm" in said.err
    assert _where(conn, "long") == {"toast"}


def test_a_rewrite_that_takes_too_long_stops_and_loses_nothing(
        client, token, stored, conn, capsys, monkeypatch):
    """The held lock makes it slow for certain, and the limit is below the wait for a lock."""
    monkeypatch.setattr(extracts, "_REWRITE_LIMIT_MS", 200)
    reader = db.connect()
    reader.raw.execute("BEGIN")
    reader.execute("SELECT count(*) FROM entry_extracts").fetchone()
    assert admin.main(PURGE) == 1
    said = capsys.readouterr()
    assert "Rewrote" not in said.out and "statement timeout" in said.err
    assert _served(client, token, stored) == PURGED
    reader.close()


def test_what_is_stored_is_there_after_a_restart(url, token, project, client):
    from server.app import app

    _entry(client, token, 1, **_with_items(1))
    with TestClient(app, base_url="https://testserver") as restarted:
        listed = restarted.get(f"/api/projects/{project}/entries", headers=token).json()
    assert [entry["session_id"] for entry in listed["entries"]] == ["s1"]


def test_old_auth_events_are_pruned_at_the_start(conn):
    conn.execute("INSERT INTO auth_events (ts, event, target_type, target_id) VALUES "
                 "('2001-01-01T00:00:00Z', 'promoted', 'user', 1), "
                 "('2999-01-01T00:00:00Z', 'promoted', 'user', 1)")
    conn.commit()
    assert auth_events.prune(conn) == 1
    assert _count(conn, "auth_events") == 1


# --------------------------------------------------------------------------- #
# Search is wired to the writes, the scopes and the start                      #
# --------------------------------------------------------------------------- #
def _found(client, token, project, q, **params) -> list[str]:
    answer = client.get(f"/api/projects/{project}/entries", headers=token,
                        params={"q": q, **params})
    assert answer.status_code == 200, answer.text
    return [entry["session_id"] for entry in answer.json()["entries"]]


def test_a_stored_entry_and_its_items_are_found_at_once(client, token, project):
    entry = _entry(client, token, 1, **_with_items(1)).json()["id"]
    assert _entry(client, token, 1, content_md="the unicorn").status_code == 409
    assert _found(client, token, project, "webhooks") == ["s1"]
    assert _found(client, token, project, "unicorn") == []
    assert _found(client, token, project, "webhook unicorn") == []
    assert _found(client, token, project, "webhook unicorn", fallback="any_term") == ["s1"]
    assert _found(client, token, project, "webhook", type="task") == []
    assert _found(client, token, project, "webhook", since="2999-01-01") == []
    hit = client.get(f"/api/projects/{project}/entries", headers=token,
                     params={"q": "durable"}).json()["entries"][0]
    assert hit["rank"] < 0 and "**durable**" in hit["snippet"] and hit["author"] == "dev1"
    items_ = client.get(f"/api/projects/{project}/items", headers=token,
                        params={"entry_ids": entry, "q": "durable"}).json()["items"]
    assert [item["match"] for item in items_] == [False, True]
    for path in ("entries", "items"):
        for wrong in ('"open', "a\x00b"):
            bad = client.get(f"/api/projects/{project}/{path}", headers=token,
                             params={"q": wrong, "entry_ids": entry})
            assert (bad.status_code, bad.json()["error"]) == (422, "invalid_query")


def test_a_search_reaches_only_a_project_in_scope(two_projects):

    conn, _ = two_projects
    for scope, hits in ((access.only({2}), 2), (access.only({1}), 0), (access.only(()), 0),
                        (access.EVERYTHING, 2)):
        rows, more = search.search_entries(conn, scope, 2, "webhook")
        assert (len(rows), more) == (hits, False)
    assert not conn.in_transaction


def test_a_start_indexes_what_a_restore_left_without_its_index(client, token, project):
    _entry(client, token, 1, **_with_items(1))
    conn = db.connect()
    conn.begin()
    conn.execute("DROP TABLE entry_search_docs, entry_search_terms")
    conn.commit()
    conn.close()
    db.init_db().close()
    assert _found(client, token, project, "webhook") == ["s1"]


@pytest.mark.parametrize("expression", ['"unbalanced', "webhook\x00"])
def test_a_malformed_search_is_refused_the_same_whatever_the_scope(conn, expression):
    for scope in (access.EVERYTHING, access.only({2}), access.only(())):
        with pytest.raises(search.InvalidQuery):
            search.search_entries(conn, scope, 1, expression)
    assert search.search_entries(conn, access.only({2}), 1, "webhook") == ([], False)


def test_a_commit_between_two_statements_of_a_search_is_all_in_or_all_out(
        client, token, project, conn, monkeypatch):
    """One search takes several statements. The rewritten text is found by neither state."""
    import psycopg

    entry = _entry(client, token, 1).json()["id"]
    found = search.search_entries(conn, access.EVERYTHING, project, "webhook")
    assert [row["id"] for row in found[0]] == [entry]
    run, ran = psycopg.Cursor.execute, []

    def execute(cursor, query, *args, **kwargs):
        result = run(cursor, query, *args, **kwargs)
        if cursor.connection is conn.raw and "FROM entries" in str(query):
            ran.append(query)
            if len(ran) == 1:
                other = db.connect()
                other.execute("UPDATE entries SET content_md = 'rewritten' WHERE id = ?", (entry,))
                other.commit()
                other.close()
        return result

    monkeypatch.setattr(psycopg.Cursor, "execute", execute)
    assert search.search_entries(conn, access.EVERYTHING, project, "webhook") == found
    assert len(ran) > 1
    assert conn.execute("SELECT content_md FROM entries").fetchone()[0] == "rewritten"
