"""Connections (stdlib sqlite3 or psycopg, no ORM) and the idempotent schema of each.

- Which database: `storage.settings`, the same for app.py and admin.py. An explicit path is
  always that SQLite file.
- PostgreSQL: `pg_schema.ensure`. Everything below is about SQLite, except the last point.
- WAL + foreign_keys ON + busy_timeout on every connection (safe concurrent writes).
- The schema is applied only if it does not exist yet (schema.sql uses CREATE TABLE
  without IF NOT EXISTS; we honour that and do not rewrite it — DESIGN.md §6.1).
- Block T extends the schema ADDITIVELY, without touching schema.sql: `init_db` calls
  the per-module idempotent DDL (`search.ensure_search_schema`,
  `links.ensure_links_schema`, `items.ensure_items_schema`, `auth.ensure_auth_schema`,
  `ui_auth.ensure_ui_schema`, `recall.ensure_recall_schema`,
  `feedback.ensure_feedback_schema`, `auth_events.ensure_auth_events_schema`,
  `access.ensure_access_schema`, `extracts.ensure_extracts_schema`)
  after applying the base schema, so an existing pilot database gains the new objects
  on the next start.
- A column on an existing table goes through `ensure_column`, DESIGN §6.4's migration rule
  (D20 adds `users.role` and `ui_sessions.kind` this way, D22 `projects.store_extracts`;
  `entries.occurred_at` and `item_links.origin` came the same way).
- On both, a server plugin's own tables go through `extend_schema` (D26), after every core
  step.
"""
import hashlib
import inspect
import os
import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path

from server import (access, auth, auth_events, extracts, feedback, items, links, pg_schema,
                    recall, search, storage, ui_auth)

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
_BUSY_TIMEOUT_MS = storage.WRITE_WAIT_MS


def connect(path: str | os.PathLike | None = None) -> storage.Connection:
    """Open a connection to the SQLite file ``path``, else to the configured database.

    One connection per operation/request. SQLite gets WAL, foreign_keys ON and
    busy_timeout: WAL allows concurrent readers + a single writer, and busy_timeout absorbs
    write contention without corrupting or raising.
    """
    if path and storage.holds_url(os.fsdecode(path)):
        raise ValueError("a path names a SQLite file, and this one is a URL")
    chosen = storage.SQLite(os.fsdecode(path)) if path else storage.settings(os.environ)
    if isinstance(chosen, storage.PostgreSQL):
        return storage.open_postgres(chosen)
    conn = sqlite3.connect(chosen.path, timeout=_BUSY_TIMEOUT_MS / 1000)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
    return conn


def apply_schema(conn: sqlite3.Connection) -> None:
    """Apply schema.sql only if the tables do not exist yet (idempotent)."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'"
    ).fetchone()
    if exists is None:
        conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        conn.commit()


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return any(row[1] == column for row in conn.execute(f"PRAGMA table_info({table})"))


def ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str,
                  backfill: str | None = None) -> bool:
    """Add ``column`` to ``table`` unless it is there — DESIGN §6.4's migration rule.

    ``definition`` must make the column nullable or give it a constant ``DEFAULT`` (SQLite
    refuses anything else in ``ADD COLUMN``). The presence check is repeated inside
    ``BEGIN IMMEDIATE``: the server and an ``admin.py`` run can both read "missing" and
    queue for the write lock, and the second one must then find the column, not add it
    twice. ``backfill`` runs in the same transaction as the ``ALTER``, so a committed
    column always has its backfill; it must still be written to be re-runnable (``WHERE
    <column> IS NULL``). Returns whether the column was added. Like the ``ensure_*``
    functions, it never commits a transaction it did not open.
    """
    if _has_column(conn, table, column):
        return False
    outermost = not conn.in_transaction
    if outermost:
        conn.execute("BEGIN IMMEDIATE")
    try:
        added = not _has_column(conn, table, column)
        if added:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            if backfill is not None:
                conn.execute(backfill)
    except BaseException:
        if outermost:
            conn.rollback()
        raise
    if outermost:
        conn.commit()
    return added


def ensure_entry_columns(conn: sqlite3.Connection) -> None:
    """``entries.occurred_at``: when the last message the entry covers was written, as the
    client states it (`iso_now`'s form). ``NULL`` = unknown, and so is every older row:
    the time is only in the transcript, so there is nothing to backfill it from."""
    ensure_column(conn, "entries", "occurred_at", "TEXT")


# Server plugins' schema functions (D26), each with its plugin's name, in load order. They
# last as long as the process: nothing removes one, and `plugins.load` refuses a second
# load once there is one.
_extensions: list[tuple[str, Callable[[storage.Connection], object]]] = []
_registering: str | None = None     # the plugin whose `register(app)` is running
_initialised = False                # whether `init_db` has run the extensions


@contextmanager
def registering(plugin: str) -> Iterator[None]:
    """Name the plugin whose ``register(app)`` runs in the block (`plugins.load`), so that
    an error in what it hands to `extend_schema` or to `access.use` can name it."""
    global _registering
    _registering = plugin
    try:
        yield
    finally:
        _registering = None


def extended_by() -> list[str]:
    """The plugins that extend the schema in this process, in load order."""
    return list(dict.fromkeys(plugin for plugin, _ in _extensions))


def current_plugin() -> str | None:
    """The plugin whose ``register(app)`` is running, or ``None``."""
    return _registering


def extend_schema(ensure: Callable[[storage.Connection], object]) -> None:
    """Run ``ensure(conn)`` after the core's own schema steps, each time `init_db` runs.

    A server plugin calls this from ``register(app)`` to keep its own tables (D26).
    ``ensure`` is a plain function, neither asynchronous nor a generator, and it follows
    DESIGN §6.4's rules, as the core's ``ensure_*`` functions do: it is idempotent, and it
    never commits or rolls back a transaction it did not open. An exception in it, a
    transaction or a write it leaves unfinished, or, on SQLite, a changed ``foreign_keys``
    or ``journal_mode`` stops the start and names the plugin; what is unfinished is rolled
    back, and what is already committed stays in the database.
    It creates only objects whose names start with the plugin's name, which the database
    can use without the plugin, and never alters or drops a core table: a plugin is trusted
    code, so nothing here checks that.

    ``conn`` is a `storage.Connection` of the store the operator selected (D28), and its SQL
    is not translated: a plugin that supports both asks `storage.is_postgres`. This works on
    either one, and on PostgreSQL a change of the schema needs its ``begin_write``::

        storage.begin_write(conn)
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS example_notes (body TEXT NOT NULL)")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    """
    if _initialised:
        raise RuntimeError("extend_schema was called after the schema was initialised, so "
                           "its function would never run: call it from register(app)")
    if _registering is None:
        raise RuntimeError("extend_schema was called outside a plugin's register(app)")
    _extensions.append((_registering, ensure))


def _settings(conn: storage.Connection) -> dict[str, object]:
    """The two settings of `connect` that a later plugin, or the file, would inherit. They
    are SQLite's: PostgreSQL has neither."""
    if storage.is_postgres(conn):
        return {}
    cursor = conn.cursor()
    cursor.row_factory = None
    return {name: cursor.execute(f"PRAGMA {name}").fetchall()[0][0]
            for name in ("foreign_keys", "journal_mode")}


def _refuse_lazy(result: object) -> None:
    """Raise if ``result`` is what an asynchronous or a generator function returns: its body
    has not run, and nothing here runs it."""
    if inspect.isawaitable(result) or inspect.isasyncgen(result):
        raise RuntimeError("it is asynchronous, and nothing awaits it")
    if inspect.isgenerator(result):
        raise RuntimeError("it is a generator, and nothing runs it")


def _refuse_unfinished(conn: storage.Connection) -> None:
    """Raise if a transaction is open on ``conn``, or a statement has a write to finish.

    On PostgreSQL the state of the transaction says it all: every write is in one, and a
    failed one counts as open. On SQLite ``in_transaction`` misses a write whose
    ``RETURNING`` rows are unread, when `sqlite3` opened no transaction for it. SQLite
    refuses to commit while it is pending, and an unread ``SELECT`` does not count. The
    transaction ended here is the empty one begun here. When its end is refused, it is open
    and holds the write, for `_abandon` to roll back.
    """
    if storage.is_postgres(conn) and conn.raw.closed:   # its state would read as open
        raise RuntimeError("it left the connection closed")
    if conn.in_transaction:
        raise RuntimeError("it left a transaction open")
    if storage.is_postgres(conn):
        return
    conn.execute("BEGIN")
    try:
        conn.execute("COMMIT")
    except sqlite3.OperationalError as exc:
        raise RuntimeError("it left a write unfinished") from exc


def _abandon(conn: storage.Connection) -> None:
    """Roll back what is unfinished on ``conn``, and close it. What was committed stays.

    On SQLite, closing alone is not enough while a cursor exists: an open transaction keeps
    its lock, and a write with no transaction is committed when its cursor goes. ``BEGIN``
    puts that write in a transaction, which ``ROLLBACK`` can end.
    """
    with suppress(*storage.ERRORS):     # the function may have closed the connection
        if storage.is_postgres(conn):
            conn.rollback()
        else:
            if not conn.in_transaction:
                conn.execute("BEGIN")
            conn.execute("ROLLBACK")
    conn.close()


def _run_extensions(conn: storage.Connection) -> None:
    """Every plugin's schema function, in load order. Each one is called with no
    transaction open and with the settings `connect` gave the connection."""
    global _initialised
    _initialised = True
    for plugin, ensure in _extensions:
        # What the function returns is kept until the checks are done: it can hold the only
        # reference to a cursor, and SQLite commits an unfinished write when its cursor goes.
        result = None
        try:
            before = _settings(conn)
            result = ensure(conn)
            _refuse_lazy(result)
            _refuse_unfinished(conn)
            for name, value in _settings(conn).items():
                if value != before[name]:
                    raise RuntimeError(f"it changed {name} from {before[name]} to {value}")
        except BaseException as exc:
            _abandon(conn)
            if inspect.iscoroutine(result):
                result.close()      # or Python warns that it was never awaited
            if not isinstance(exc, Exception):
                raise               # a request to exit goes on as it is
            raise RuntimeError(f"server plugin {plugin!r} failed to extend the schema: "
                               f"{exc}") from exc


def init_db(path: str | os.PathLike | None = None) -> storage.Connection:
    """Connect and ensure the schema. Returns the connection (the caller closes it).

    The additive Block-T DDL runs on every call (it is idempotent): a database created
    before Block T gets `entries_fts` + its backfill, `entry_item_types` and
    `entry_links` here, which is why `schema.sql` never had to change.
    """
    conn = connect(path)
    if storage.is_postgres(conn):
        try:
            pg_schema.ensure(conn)
        except BaseException:
            conn.close()
            raise
        _run_extensions(conn)               # server plugins' own tables (D26): last
        return conn
    apply_schema(conn)
    ensure_entry_columns(conn)
    search.ensure_search_schema(conn)
    links.ensure_links_schema(conn)
    items.ensure_items_schema(conn)
    auth.ensure_auth_schema(conn)
    ui_auth.ensure_ui_schema(conn)          # references device_tokens: after auth
    recall.ensure_recall_schema(conn)
    feedback.ensure_feedback_schema(conn)   # references entry_items: after items
    auth_events.ensure_auth_events_schema(conn)
    access.ensure_access_schema(conn)
    extracts.ensure_extracts_schema(conn)   # references entries and projects
    _run_extensions(conn)                   # server plugins' own tables (D26): last
    return conn


# SQLite's INTEGER and PostgreSQL's BIGINT are signed 64-bit values: no row id is larger.
MAX_ROW_ID = 2**63 - 1


def is_row_id(value: int) -> bool:
    """Whether a path id can name a row at all. A path parameter is an unbounded Python
    int, and SQLite cannot even bind one past int64 (``OverflowError`` → 500); every
    route with an id answers such an id as it answers an unknown one."""
    return 1 <= value <= MAX_ROW_ID


def hash_token(token: str) -> str:
    """sha256 hex of the Bearer token — what gets stored in users.token_hash."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def iso_now() -> str:
    """UTC ISO-8601 timestamp with Z suffix, second precision (e.g. 2026-07-25T09:00:00Z)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_UTC_TIMESTAMP_RE = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.[0-9]{1,9})?(?:Z|\+00:00)")


def utc_timestamp(value: str) -> str:
    """``value`` in `iso_now`'s form, or ``ValueError`` when it is no UTC timestamp.

    A fraction of a second is dropped, so every stored time has one spelling and two of
    them compare as text.
    """
    found = _UTC_TIMESTAMP_RE.fullmatch(value)
    if found is None:
        raise ValueError("not a UTC timestamp")
    # Parsed and written again: a month 13 or a 30 February is a ValueError.
    return datetime.fromisoformat(found[1]).isoformat() + "Z"
