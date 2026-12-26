"""The PostgreSQL schema: the tables of ``schema.sql`` and of the ``ensure_*`` modules.

The same tables, columns and constraints as in SQLite, with these choices:

- every integer is ``BIGINT`` (SQLite's are 64-bit) and an id is an identity column, so ids
  grow and are never reused; a rolled-back insert leaves a gap;
- every text column compares as bytes (``COLLATE "C"``), as SQLite's do, so times and
  ``since`` order the same whatever the locale of the database;
- the closed vocabularies come from the modules that own them, as SQLite's CHECKs do;
- text is stored in the form of ``pg_text``, and ``loom_schema.text_format`` says which one;
- a unique key that takes a caller's text is an index on its digest, which has room for any
  length and keeps SQLite's rule for NULL. The two that are also looked up alone, the remote
  and the e-mail, have a hash index for it: it has no limit of length either.

:data:`MIGRATIONS` is append-only: step *n* takes a database from version *n* - 1 to *n*,
and ``loom_schema`` holds the version. A step is additive (DESIGN §6.4), so an older server
runs on a newer database and :func:`ensure` leaves a higher version as it finds it. The text
format is not a step: a database in another one, or that does not say, is refused, and nothing
converts it.
"""
from __future__ import annotations

import re

from server import extracts, feedback, links, recall, search, storage
from server.storage import digest

# A start waits for another start that is building the schema, longer than a write does.
_START_WAIT_MS = 60_000


def _one_of(column: str, values: tuple[str, ...]) -> str:
    return f"CHECK ({column} IN ({', '.join(repr(value) for value in values)}))"


_ID = "id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY"
_TEXT = 'TEXT COLLATE "C"'

_VERSION_1 = (
    f"""CREATE TABLE users ({_ID},
        name {_TEXT} NOT NULL, email {_TEXT} NOT NULL, token_hash {_TEXT} NOT NULL,
        active BIGINT DEFAULT 1, created_at {_TEXT} NOT NULL,
        role {_TEXT} NOT NULL DEFAULT 'member')""",
    f"CREATE UNIQUE INDEX users_email_key ON users ({digest('email')})",
    "CREATE INDEX idx_users_email ON users USING hash (email)",
    f"""CREATE TABLE projects ({_ID},
        canonical_remote {_TEXT}, name {_TEXT} NOT NULL,
        created_by BIGINT REFERENCES users(id), created_at {_TEXT} NOT NULL,
        store_extracts {extracts.PROJECTS_COLUMN_DDL.replace("INTEGER", "BIGINT")})""",
    f"""CREATE UNIQUE INDEX projects_canonical_remote_key
        ON projects ({digest('canonical_remote')})""",
    "CREATE INDEX idx_projects_remote ON projects USING hash (canonical_remote)",
    f"""CREATE TABLE project_paths ({_ID},
        project_id BIGINT NOT NULL REFERENCES projects(id),
        user_id BIGINT NOT NULL REFERENCES users(id),
        path {_TEXT} NOT NULL, hostname {_TEXT}, created_at {_TEXT} NOT NULL)""",
    f"""CREATE UNIQUE INDEX project_paths_user_id_hostname_path_key
        ON project_paths (user_id, {digest('hostname')}, {digest('path')})""",
    f"""CREATE TABLE entries ({_ID},
        project_id BIGINT NOT NULL REFERENCES projects(id),
        user_id BIGINT NOT NULL REFERENCES users(id),
        session_id {_TEXT} NOT NULL, covered_from {_TEXT}, covered_to {_TEXT},
        content_md {_TEXT} NOT NULL, content_hash {_TEXT} NOT NULL,
        model {_TEXT}, prompt_version {_TEXT}, created_at {_TEXT} NOT NULL,
        occurred_at {_TEXT})""",
    f"CREATE UNIQUE INDEX entries_content_hash_key ON entries ({digest('content_hash')})",
    "CREATE INDEX idx_entries_project_date ON entries (project_id, created_at DESC)",
    f"""CREATE TABLE entry_item_types (
        entry_id BIGINT NOT NULL REFERENCES entries(id),
        item_type {_TEXT} NOT NULL {_one_of("item_type", search.ITEM_TYPES)},
        UNIQUE (entry_id, item_type))""",
    "CREATE INDEX idx_entry_item_types_type ON entry_item_types (item_type, entry_id)",
    f"""CREATE TABLE entry_links ({_ID},
        from_entry BIGINT NOT NULL REFERENCES entries(id),
        to_entry BIGINT NOT NULL REFERENCES entries(id),
        kind {_TEXT} NOT NULL {_one_of("kind", links.LINK_KINDS)},
        rationale {_TEXT}, created_at {_TEXT} NOT NULL,
        UNIQUE (from_entry, to_entry, kind))""",
    "CREATE INDEX idx_entry_links_to ON entry_links (to_entry)",
    f"""CREATE TABLE entry_items ({_ID},
        entry_id BIGINT NOT NULL REFERENCES entries(id),
        ordinal BIGINT NOT NULL CHECK (ordinal >= 1),
        item_type {_TEXT} NOT NULL {_one_of("item_type", search.ITEM_TYPES)},
        labelled BIGINT NOT NULL CHECK (labelled IN (0, 1)),
        text_md {_TEXT} NOT NULL,
        UNIQUE (entry_id, ordinal))""",
    f"""CREATE TABLE item_links ({_ID},
        from_item BIGINT NOT NULL REFERENCES entry_items(id),
        to_item BIGINT NOT NULL REFERENCES entry_items(id),
        kind {_TEXT} NOT NULL {_one_of("kind", links.LINK_KINDS)},
        rationale {_TEXT}, created_by BIGINT NOT NULL REFERENCES users(id),
        created_at {_TEXT} NOT NULL, revoked_at {_TEXT},
        revoked_by BIGINT REFERENCES users(id), revoke_reason {_TEXT}, origin {_TEXT})""",
    """CREATE UNIQUE INDEX idx_item_links_active ON item_links (from_item, to_item, kind)
        WHERE revoked_at IS NULL""",
    "CREATE INDEX idx_item_links_to ON item_links (to_item)",
    f"""CREATE TABLE device_tokens ({_ID},
        user_id BIGINT NOT NULL REFERENCES users(id), token_hash {_TEXT} UNIQUE NOT NULL,
        device_name {_TEXT} NOT NULL, issued_at {_TEXT} NOT NULL, expires_at {_TEXT} NOT NULL,
        revoked_at {_TEXT}, replaced_by BIGINT REFERENCES device_tokens(id))""",
    "CREATE INDEX idx_device_tokens_user ON device_tokens (user_id)",
    "CREATE INDEX idx_device_tokens_replaced_by ON device_tokens (replaced_by)",
    f"""CREATE TABLE enrolment_codes ({_ID},
        user_id BIGINT NOT NULL REFERENCES users(id), code_hash {_TEXT} UNIQUE NOT NULL,
        created_at {_TEXT} NOT NULL, expires_at {_TEXT} NOT NULL, redeemed_at {_TEXT},
        device_token_id BIGINT REFERENCES device_tokens(id),
        kind {_TEXT} NOT NULL DEFAULT 'invite',
        created_by_user_id BIGINT REFERENCES users(id),
        issued_by_device_token_id BIGINT REFERENCES device_tokens(id))""",
    "CREATE INDEX idx_enrolment_codes_issuer ON enrolment_codes (issued_by_device_token_id)",
    f"""CREATE TABLE ui_login_codes ({_ID},
        user_id BIGINT NOT NULL REFERENCES users(id),
        device_token_id BIGINT REFERENCES device_tokens(id),
        code_hash {_TEXT} UNIQUE NOT NULL, created_at {_TEXT} NOT NULL,
        expires_at {_TEXT} NOT NULL, redeemed_at {_TEXT})""",
    f"""CREATE TABLE ui_sessions ({_ID},
        user_id BIGINT NOT NULL REFERENCES users(id),
        device_token_id BIGINT REFERENCES device_tokens(id),
        session_hash {_TEXT} UNIQUE NOT NULL, created_at {_TEXT} NOT NULL,
        expires_at {_TEXT} NOT NULL, kind {_TEXT} NOT NULL DEFAULT 'cli')""",
    "CREATE INDEX idx_ui_sessions_device ON ui_sessions (device_token_id)",
    f"""CREATE TABLE recall_events ({_ID},
        user_id BIGINT NOT NULL REFERENCES users(id),
        project_id BIGINT NOT NULL REFERENCES projects(id),
        source {_TEXT} NOT NULL {_one_of("source", recall.SOURCES)},
        query {_TEXT}, result_count BIGINT NOT NULL, created_at {_TEXT} NOT NULL)""",
    f"""CREATE TABLE recall_feedback ({_ID},
        user_id BIGINT NOT NULL REFERENCES users(id),
        project_id BIGINT NOT NULL REFERENCES projects(id),
        item_id BIGINT NOT NULL REFERENCES entry_items(id),
        verdict {_TEXT} NOT NULL {_one_of("verdict", feedback.VERDICTS)},
        note {_TEXT} NOT NULL, feedback_hash {_TEXT} NOT NULL, created_at {_TEXT} NOT NULL,
        CONSTRAINT recall_feedback_feedback_hash_key UNIQUE (feedback_hash))""",
    f"""CREATE TABLE auth_events ({_ID},
        ts {_TEXT} NOT NULL, actor_user_id BIGINT REFERENCES users(id),
        event {_TEXT} NOT NULL, target_type {_TEXT} NOT NULL, target_id BIGINT NOT NULL,
        client_ip {_TEXT})""",
    "CREATE INDEX idx_auth_events_target ON auth_events (target_type, target_id, ts)",
    f"""CREATE TABLE entry_extracts (
        entry_id BIGINT PRIMARY KEY REFERENCES entries(id),
        body BYTEA NOT NULL, chars BIGINT NOT NULL, created_at {_TEXT} NOT NULL)""",
)
# The access policy that the database requires (D27): at most one row.
_VERSION_2 = (
    f"""CREATE TABLE access_requirement (
        id BIGINT PRIMARY KEY CHECK (id = 1), policy {_TEXT} NOT NULL,
        min_version BIGINT NOT NULL, set_at {_TEXT} NOT NULL)""",
)
MIGRATIONS: tuple[tuple[str, ...], ...] = (_VERSION_1, _VERSION_2)

_TABLES = [name for step in MIGRATIONS for statement in step
           for name in re.findall(r"^CREATE TABLE (\w+)", statement)]


def ensure(conn: storage.PostgresConnection) -> None:
    """Create or complete the schema, in one transaction: all of it or nothing.

    The search tables are `pg_search.ensure`'s, in the same transaction: it also indexes
    what a restore left without its index. The version is read again under the write lock,
    so the server and an ``admin.py`` run that start together apply each step once. A
    complete database costs reads and no lock.
    """
    from server import pg_search, pg_text  # they import the driver, which SQLite does not need

    if conn.raw.info.server_version < storage.MIN_POSTGRES * 10_000:
        raise storage.ConfigError(f"PostgreSQL {storage.MIN_POSTGRES} or later is needed")
    if conn.execute("SHOW server_encoding").fetchone()[0] != "UTF8":
        raise storage.ConfigError("the PostgreSQL database must use the UTF8 encoding")
    if _version(conn) >= len(MIGRATIONS) and _search_is_complete(conn, pg_search.ensure):
        return
    conn.begin(wait_ms=_START_WAIT_MS)
    try:
        version = _version(conn)
        if version == 0:
            _refuse_foreign_tables(conn)
            conn.execute("CREATE TABLE loom_schema "
                         "(version BIGINT NOT NULL, text_format BIGINT NOT NULL)")
            conn.execute("INSERT INTO loom_schema (version, text_format) VALUES (0, ?)",
                         (pg_text.FORMAT,))
        for step in MIGRATIONS[version:]:
            for statement in step:
                conn.execute(statement)
        conn.execute("UPDATE loom_schema SET version = ?", (max(version, len(MIGRATIONS)),))
        conn.call(pg_search.ensure)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _search_is_complete(conn: storage.PostgresConnection, ensure_search) -> bool:
    """``pg_search.ensure`` only reads a complete index, so it succeeds in a read-only
    transaction exactly when there is nothing to build."""
    try:
        conn.snapshot(ensure_search)
    except storage.ReadOnly:
        return False
    return True


def _version(conn: storage.PostgresConnection) -> int:
    """The version of the schema in this database, 0 when Loom never built one. Raises
    :class:`storage.ConfigError` unless its text is in the format this server reads: in
    another one a text would read back wrong, and a stored entry would be stored again.

    Not ``to_regclass``: it answers from the session's catalog cache, so a start that
    waited for another one would still read "no such table" under the lock. A statement
    that names a table brings the cache up to date first.
    """
    from server import pg_text

    # The columns first: another program's table is refused before any value of it is read.
    ours = conn.execute(
        "SELECT count(a.attnum) FROM pg_class c LEFT JOIN pg_attribute a ON a.attrelid = c.oid "
        "AND a.attname IN ('version', 'text_format') AND a.atttypid = 'bigint'::regtype "
        "WHERE c.relname = 'loom_schema' AND pg_table_is_visible(c.oid) "
        "GROUP BY c.oid").fetchone()
    if ours is None:
        return 0
    rows = [] if ours[0] != 2 else conn.execute(
        "SELECT version, text_format FROM loom_schema LIMIT 2").fetchall()
    version, text_format = rows[0] if len(rows) == 1 else (None, None)
    if version is None or version < 1 or text_format != pg_text.FORMAT:
        raise storage.ConfigError(
            f"the PostgreSQL database does not say that its text is in text format "
            f"{pg_text.FORMAT}, the one this server reads. Nothing was changed and nothing "
            "converts it: use the server that wrote it, or give Loom an empty database")
    return version


def _refuse_foreign_tables(conn: storage.PostgresConnection) -> None:
    taken = [row[0] for row in conn.execute(
        "SELECT relname::text FROM pg_class WHERE relname = ANY(?) "
        "AND pg_table_is_visible(oid) ORDER BY 1", (_TABLES,))]
    if taken:
        raise storage.ConfigError(
            f"the PostgreSQL database already has tables Loom did not create "
            f"({', '.join(taken)}): give Loom a database of its own")
