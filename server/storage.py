"""The storage boundary: which database the server uses, and the little that differs.

:func:`settings` reads the deployment's choice, and both processes (``server.app`` and
``server.admin``) go through it for every connection:

- ``LOOM_DB_BACKEND``: ``postgresql`` (the default) or ``sqlite``.
- ``LOOM_DATABASE_URL``: ``postgresql://…`` or ``postgres://…``. It is a secret: no
  ``repr``, message or traceback of this module holds any part of it.
- ``LOOM_DB``: the SQLite file. On its own it selects SQLite, so a deployment that has
  always set it needs nothing new.

Anything ambiguous is a :class:`ConfigError`. Nothing falls back to another store.

PostgreSQL holds neither a NUL character in a text nor a long text in a unique index, and
SQLite holds both. So a PostgreSQL connection stores text in the form of ``pg_text``, and the
unique keys that take a caller's text are on its SHA-256 (:func:`digest`).

A SQLite connection is the native ``sqlite3.Connection``. A PostgreSQL one is a
:class:`PostgresConnection`, which offers the part of that interface the server uses, with
the same rules: a read opens no transaction, a write opens one, one writer at a time, and a
statement that fails undoes itself only. It does not translate SQL. A statement both
databases accept is written once, and the others are written twice, at the call site, behind
:func:`is_postgres`; only the ``?`` of a bound parameter is spelled for the driver.
"""
from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from functools import lru_cache
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import psycopg

BACKEND_ENV, URL_ENV, FILE_ENV = "LOOM_DB_BACKEND", "LOOM_DATABASE_URL", "LOOM_DB"
BACKENDS = ("postgresql", "sqlite")
DEFAULT_FILE = "./loom.db"            # of `LOOM_DB_BACKEND=sqlite` alone

# How long a write waits for the writer before it (SQLite's `busy_timeout`).
WRITE_WAIT_MS = 5000
# How long one host may take to accept a connection: unless the URL says otherwise, and at
# most. libpq waits for ever when it is told 0 or less.
_CONNECT_TIMEOUT_S, _CONNECT_TIMEOUT_MAX_S = 5, 30
# A process that hangs inside a write gives the lock back.
_IDLE_WRITE_MS = 30_000
MIN_POSTGRES = 17                     # the version the suite runs
# The one-writer lock of a Loom database, held to the end of a transaction. The number has
# no meaning; it only has to be the same in every Loom process.
_WRITER_LOCK = 0x6C6F6F6D


class Error(Exception):
    """A storage failure. No message holds a value of a row, a parameter or the URL."""


class ConfigError(Error):
    """The configuration does not name exactly one usable database."""


class ConnectionFailed(Error):
    """PostgreSQL did not accept the connection."""


class ReadOnly(Error):
    """A write outside :meth:`PostgresConnection.begin`."""


class LockTimeout(Error):
    """A lock another transaction holds was not released in time."""


class IntegrityError(Error):
    """PostgreSQL's constraint violations. ``violated`` is where a unique one was (schema,
    table and index), and ``key`` the index of Loom's own tables that it is, if it is one."""

    violated: tuple[str, str, str] | None = None
    key: tuple[str, str, str] | None = None     # its table, its name, and what it is on


# What an `except` names to cover both databases.
ERRORS = (sqlite3.Error, Error)
INTEGRITY_ERRORS = (sqlite3.IntegrityError, IntegrityError)


# --------------------------------------------------------------------------- #
# Settings                                                                     #
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class SQLite:
    path: str


@dataclass(frozen=True, slots=True)
class PostgreSQL:
    url: str = field(repr=False)


def settings(environ: Mapping[str, str]) -> SQLite | PostgreSQL:
    """The database ``environ`` selects, or :class:`ConfigError`."""
    for name in (BACKEND_ENV, URL_ENV, FILE_ENV):
        if name in environ and not environ[name].strip():
            raise ConfigError(f"{name} is set but empty: give it a value or unset it")
    backend, url, path = (environ.get(name) for name in (BACKEND_ENV, URL_ENV, FILE_ENV))
    if backend is not None and backend not in BACKENDS:
        raise ConfigError(f"{BACKEND_ENV} must be one of: {', '.join(BACKENDS)}")
    if url is not None and path is not None:
        raise ConfigError(f"{URL_ENV} (PostgreSQL) and {FILE_ENV} (SQLite) are both set: "
                          "keep only the one this server uses")
    if backend == "sqlite" and url is not None:
        raise ConfigError(f"{BACKEND_ENV}=sqlite does not go with {URL_ENV}: unset one")
    if backend == "postgresql" and path is not None:
        raise ConfigError(f"{BACKEND_ENV}=postgresql does not go with {FILE_ENV}: unset one")
    if path is not None and holds_url(path):
        raise ConfigError(f"{FILE_ENV} is the path of a SQLite file, and it holds a URL: "
                          f"a PostgreSQL URL goes in {URL_ENV}")
    if backend == "sqlite" or path is not None:
        return SQLite(path or DEFAULT_FILE)
    if url is None:
        raise ConfigError(f"no database is configured: set {URL_ENV} to a PostgreSQL URL, "
                          f"or {FILE_ENV} to the path of a SQLite file")
    _check_url(url)
    return PostgreSQL(url)


# ``Path`` turns the ``//`` of a URL into ``/``, and a URL joined to a directory is not at
# the start. A directory whose name ends in ``postgres:`` looks the same, and is refused.
_URL_IN_A_PATH = re.compile(r"://|postgres(ql)?(\+\w+)?:/", re.IGNORECASE)


def holds_url(path: str) -> bool:
    """Is a URL where the path of a SQLite file belongs? SQLite would create a file of that
    name, password included."""
    return _URL_IN_A_PATH.search(path) is not None


def _check_url(url: str) -> None:
    """Refuse a URL libpq cannot read or would complete with a default of its own."""
    if not url.startswith(("postgresql://", "postgres://")):
        raise ConfigError(f"{URL_ENV} must start with postgresql:// or postgres://")
    driver = _driver()
    try:
        parts = driver.conninfo.conninfo_to_dict(url)
    except driver.Error:
        parts = None
    # Raised here and not in the handler: libpq quotes the URL in the error it replaces.
    if parts is None or not all(port.isdigit() for port in
                                str(parts.get("port") or "5432").split(",")):
        raise ConfigError(f"{URL_ENV} is not a valid PostgreSQL URL (a special character in "
                          "the password must be percent-encoded)")
    if not re.fullmatch(r"-?[0-9]{1,18}", str(parts.get("connect_timeout", 0))):
        raise ConfigError(f"the connect_timeout of {URL_ENV} must be a number of seconds")
    if not (parts.get("host") or parts.get("hostaddr")) or not parts.get("dbname"):
        raise ConfigError(f"{URL_ENV} must name a host and a database")


def _driver():
    """psycopg, imported when PostgreSQL is selected: a SQLite server does not need it."""
    try:
        import psycopg
    except ImportError:
        psycopg = None
    if psycopg is None:
        raise ConfigError("PostgreSQL needs the psycopg driver: install the 'server' extra")
    return psycopg


# --------------------------------------------------------------------------- #
# PostgreSQL                                                                   #
# --------------------------------------------------------------------------- #
class PostgresRow(tuple):
    """A row read by position or by column name, as ``sqlite3.Row`` is."""

    __slots__ = ()
    _positions: dict[str, int] = {}

    def keys(self) -> list[str]:
        return list(self._positions)

    def __getitem__(self, key):
        if isinstance(key, str):
            if key not in self._positions:
                raise IndexError("No item with that key")
            key = self._positions[key]
        return tuple.__getitem__(self, key)


@lru_cache(maxsize=256)
def _row_type(names: tuple[str, ...]) -> type[PostgresRow]:
    positions: dict[str, int] = {}
    for position, name in enumerate(names):
        positions.setdefault(name, position)
    return type("PostgresRow", (PostgresRow,), {"__slots__": (), "_positions": positions})


def _row_factory(cursor) -> Callable[[Sequence[Any]], tuple]:
    return _row_type(tuple(column.name for column in cursor.description or ()))


@lru_cache(maxsize=512)
def _bind(sql: str) -> str:
    """``sql`` with each ``?`` outside a quoted literal spelled ``%s`` for the driver."""
    pieces = sql.replace("%", "%%").split("'")
    pieces[::2] = [piece.replace("?", "%s") for piece in pieces[::2]]
    return "'".join(pieces)


def _is_write(sql: str) -> bool:
    return sql.lstrip()[:6].upper() in ("INSERT", "UPDATE", "DELETE")


class PostgresConnection:
    """One psycopg connection behind the part of ``sqlite3.Connection`` the server uses."""

    __slots__ = ("raw",)

    def __init__(self, raw: psycopg.Connection) -> None:
        self.raw = raw                       # autocommit: only `begin` opens a transaction

    @property
    def in_transaction(self) -> bool:
        return self.raw.info.transaction_status != _driver().pq.TransactionStatus.IDLE

    def begin(self, wait_ms: int = WRITE_WAIT_MS) -> None:
        """Open a transaction as the only writer, SQLite's ``BEGIN IMMEDIATE``.

        Under the lock each statement reads everything already committed (READ COMMITTED),
        and ids are handed out in commit order. A wait longer than ``wait_ms`` is an
        :class:`LockTimeout`, and no transaction is left open.
        """
        if self.in_transaction:
            raise Error("cannot start a transaction within a transaction")
        try:
            self.call(lambda raw: raw.execute(
                "BEGIN ISOLATION LEVEL READ COMMITTED READ WRITE; "
                f"SET LOCAL lock_timeout = {int(wait_ms)}; "
                f"SET LOCAL idle_in_transaction_session_timeout = {_IDLE_WRITE_MS}; "
                f"SELECT pg_advisory_xact_lock({_WRITER_LOCK})"))
        except BaseException:
            self.rollback()
            raise

    def snapshot(self, function: Callable, *args, **kwargs):
        """:meth:`call` with every statement of ``function`` reading one committed state."""
        if self.in_transaction:
            return self.call(function, *args, **kwargs)
        with read_view(self):
            return self.call(function, *args, **kwargs)

    def execute(self, sql: str, params: Sequence = ()) -> psycopg.Cursor:
        return self._run("execute", sql, tuple(params))

    def executemany(self, sql: str, rows: Iterable[Sequence]) -> psycopg.Cursor:
        return self._run("executemany", sql, [tuple(row) for row in rows])

    def _run(self, method: str, sql: str, params) -> psycopg.Cursor:
        cursor = self.raw.cursor(row_factory=_row_factory)
        run = getattr(cursor, method)
        if not _is_write(sql):
            self.call(lambda raw: run(_bind(sql), params))
            return cursor
        if not self.in_transaction:
            self.begin()
        # A savepoint: PostgreSQL would otherwise refuse the rest of the transaction after
        # a duplicate, and the caller may own work in it that is still good.
        self.call(lambda raw: raw.execute("SAVEPOINT loom_statement"))
        try:
            self.call(lambda raw: run(_bind(sql), params))
        except BaseException as exc:
            with suppress(Error):            # the first error is the one to report
                self.call(lambda raw: raw.execute(
                    "ROLLBACK TO SAVEPOINT loom_statement; RELEASE SAVEPOINT loom_statement"))
                violated = getattr(exc, "violated", None)
                if violated:
                    exc.key = self.call(
                        lambda raw: raw.execute(_OWN_KEY, violated).fetchone())
            raise
        self.call(lambda raw: raw.execute("RELEASE SAVEPOINT loom_statement"))
        return cursor

    def call(self, function: Callable, *args, **kwargs):
        """``function(raw connection, …)`` with the driver's errors replaced by this
        module's, which hold no value of a row, a parameter or the URL."""
        driver = _driver()
        try:
            return function(self.raw, *args, **kwargs)
        except driver.Error as exc:
            error, trace = _translated(exc, driver), exc.__traceback__
        # Outside the handler, so the original does not travel along as `__context__`.
        raise error.with_traceback(trace)

    def commit(self) -> None:
        if self.raw.info.transaction_status == _driver().pq.TransactionStatus.INERROR:
            # PostgreSQL answers this COMMIT with a rollback and no error.
            self.rollback()
            raise Error("the transaction had failed, so it was rolled back, not committed")
        self.call(lambda raw: raw.commit())

    def rollback(self) -> None:
        if not self.raw.closed:
            self.call(lambda raw: raw.rollback())

    def close(self) -> None:
        self.raw.close()                     # an open transaction is rolled back


# The SQLSTATE classes whose primary message names objects of the schema or a state of the
# server, never a value. A syntax error (42601) can quote a search, so it is not one.
_PLAIN_CLASSES = ("08", "23", "25", "40", "42", "53", "54", "55", "57")


def _translated(exc: psycopg.Error, driver) -> Error:
    state = exc.sqlstate
    if state is None:
        if isinstance(exc, driver.DataError):
            return Error("PostgreSQL: the driver refused a value")
        return Error(f"PostgreSQL: {type(exc).__name__} (no SQLSTATE: the connection or "
                     "the driver failed)")
    message = f"PostgreSQL: {type(exc).__name__} (SQLSTATE {state})"
    if state[:2] in _PLAIN_CLASSES and state != "42601" and exc.diag.message_primary:
        message += f": {exc.diag.message_primary}"
    if isinstance(exc, driver.IntegrityError):
        error, at = IntegrityError(message), exc.diag
        if state == "23505" and at.schema_name and at.table_name and at.constraint_name:
            error.violated = (at.schema_name, at.table_name, at.constraint_name)
        return error
    return {"55P03": LockTimeout, "25006": ReadOnly}.get(state, Error)(message)


# What libpq says → what is said here. Its own text can quote parts of the URL.
_CONNECT_REASONS = (
    ("password authentication failed", "authentication failed"),
    ("no password supplied", "the server asks for a password"),
    ("does not exist", "the role or the database does not exist"),
    ("Connection refused", "connection refused"),
    ("timeout", "timed out"),
    ("translate host name", "the host name does not resolve"),
    ("resolve host", "the host name does not resolve"),
    ("certificate", "TLS certificate problem"),
    ("SSL", "TLS problem"),
    ("too many", "the server has no free connection"),
)


def open_postgres(chosen: PostgreSQL) -> PostgresConnection:
    driver = _driver()
    from server import pg_text  # function-level: it imports the driver and this module

    known = driver.conninfo.conninfo_to_dict(chosen.url)
    asked = int(known.get("connect_timeout", 0))
    timeout = min(asked, _CONNECT_TIMEOUT_MAX_S) if asked > 0 else _CONNECT_TIMEOUT_S
    try:
        raw = driver.connect(chosen.url, autocommit=True, prepare_threshold=None,
                             client_encoding="utf8", connect_timeout=timeout,
                             context=pg_text.ADAPTERS)
    except driver.Error as exc:
        raw, said = None, str(exc)
    if raw is not None:
        conn = PostgresConnection(raw)
        # `begin` alone opens a transaction that can write, so no write skips the lock.
        conn.call(lambda raw: raw.execute("SET default_transaction_read_only = on"))
        return conn
    reason = next((ours for theirs, ours in _CONNECT_REASONS if theirs in said),
                  "no further detail")
    raise ConnectionFailed(f"cannot connect to the PostgreSQL of {URL_ENV}: {reason}")


# --------------------------------------------------------------------------- #
# What a call site needs to serve both                                         #
# --------------------------------------------------------------------------- #
Connection = sqlite3.Connection | PostgresConnection
Row = sqlite3.Row | PostgresRow


def is_postgres(conn: Connection) -> bool:
    return isinstance(conn, PostgresConnection)


def describe(conn: Connection) -> str:
    """The startup line: the backend, and whether the connection is encrypted."""
    if is_postgres(conn):
        return f"backend=postgresql tls={'on' if conn.raw.pgconn.ssl_in_use else 'off'}"
    return "backend=sqlite"


def begin_write(conn: Connection) -> None:
    """Take the write lock now, before the reads a write depends on."""
    if is_postgres(conn):
        conn.begin()
    else:
        conn.execute("BEGIN IMMEDIATE")


@contextmanager
def read_view(conn: Connection) -> Iterator[None]:
    """Every read of the block sees one committed state, the one of its first read. The
    block writes nothing, and ``conn`` has no transaction open before it or after it."""
    if is_postgres(conn):
        conn.call(lambda raw: raw.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY"))
    else:
        conn.execute("BEGIN")
    try:
        yield
    finally:
        if is_postgres(conn):
            conn.rollback()
        elif conn.in_transaction:
            # In SQL: `rollback()` does nothing on a connection opened with `autocommit=True`.
            conn.execute("ROLLBACK")


def insert(conn: Connection, sql: str, params: Sequence) -> int:
    """Run one ``INSERT`` into a table with an ``id``; the new row's id."""
    if is_postgres(conn):
        return conn.execute(f"{sql} RETURNING id", params).fetchone()[0]
    return conn.execute(sql, params).lastrowid


def query(conn: Connection, sql: str, params: Sequence = ()) -> list[Row]:
    """Every row, readable by name also on a connection opened without a row factory."""
    if is_postgres(conn):
        return conn.execute(sql, params).fetchall()
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    try:
        return cursor.execute(sql, params).fetchall()
    finally:
        cursor.close()


def digest(column: str) -> str:
    """The SHA-256 of a text column of PostgreSQL, as an expression an index can have.

    An index entry holds about 2,700 bytes at most, and this is 32 whatever the text. The
    bytes hashed are those of the stored text: ``decode`` gives them back once each
    backslash is doubled, and unlike ``convert_to`` it is ``IMMUTABLE``, as an index needs.
    Spelled as PostgreSQL 17 prints it, because :func:`is_duplicate` compares the two. A
    version that printed it in another way would turn each expected ``409`` into a ``500``,
    never the reverse; the tests of a repeated entry fail then, so run them on a new version.
    """
    return f"sha256(decode(replace({column}, chr(92), repeat(chr(92), 2)), 'escape'::text))"


# The unique keys whose violation is an expected answer, as SQLite names them in its error,
# and each one in PostgreSQL: the name of its index, and what the index is on.
_KEYS = {
    "users.email": ("users_email_key", digest("email")),
    "projects.canonical_remote": ("projects_canonical_remote_key", digest("canonical_remote")),
    "project_paths.user_id, project_paths.hostname, project_paths.path": (
        "project_paths_user_id_hostname_path_key",
        f"user_id, {digest('hostname')}, {digest('path')}"),
    "entries.content_hash": ("entries_content_hash_key", digest("content_hash")),
    "entry_links.from_entry, entry_links.to_entry, entry_links.kind": (
        "entry_links_from_entry_to_entry_kind_key", "from_entry, to_entry, kind"),
    "item_links.from_item, item_links.to_item, item_links.kind": (
        "idx_item_links_active", "from_item, to_item, kind"),
    "recall_feedback.feedback_hash": ("recall_feedback_feedback_hash_key", "feedback_hash"),
}


# The index of a unique violation, if it is on a table that a plain name reaches, as in
# Loom's own statements: its table, its name, and what it is on as PostgreSQL prints it. An
# index name is unique in its schema only, so a trigger can violate one of the same name
# elsewhere, and one of the same name can be on something else.
_OWN_KEY = """
SELECT t.relname, x.relname, string_agg(
    pg_get_indexdef(i.indexrelid, place, false), ', ' ORDER BY place)
FROM pg_index i
JOIN pg_class x ON x.oid = i.indexrelid
JOIN pg_class t ON t.oid = i.indrelid
JOIN pg_namespace n ON n.oid = t.relnamespace
CROSS JOIN LATERAL generate_series(1, i.indnatts::int) place
WHERE n.nspname = %s AND t.relname = %s AND x.relname = %s AND pg_table_is_visible(t.oid)
GROUP BY t.relname, x.relname
"""


def is_duplicate(exc: Exception, table: str) -> bool:
    """Does this integrity error come from the expected unique key of ``table``?

    Any other violation, another unique key included, is a fault. This says which key was
    violated and not by which row: a trigger can write one too. Before it answers "already
    stored", a caller asks :func:`already_stored`, or reads the row again itself.
    """
    columns = next(key for key in _KEYS if key.startswith(f"{table}."))
    if isinstance(exc, IntegrityError):
        return exc.key == (table, *_KEYS[columns])
    return (getattr(exc, "sqlite_errorname", "") == "SQLITE_CONSTRAINT_UNIQUE"
            and str(exc) == f"UNIQUE constraint failed: {columns}")


# A row that is history does not count for its key.
_KEY_FILTERS = {"item_links": " AND revoked_at IS NULL"}


def already_stored(conn: Connection, exc: Exception, table: str, *values) -> bool:
    """Was a write refused because the expected unique key of ``table`` holds ``values``?

    ``values`` are what the request asked to store, in the order of the key's columns, and
    they are looked up as they are. Roll back first: inside the failed transaction this
    would also find a row of its own, which is about to disappear. The answer says nothing
    of the project the row belongs to.
    """
    if conn.in_transaction:
        raise Error("roll the transaction back before asking what is stored")
    if not is_duplicate(exc, table):
        return False
    key = next(key for key in _KEYS if key.startswith(f"{table}."))
    clauses, params = [], []
    for name, value in zip(key.split(", "), values, strict=True):
        column = name.partition(".")[2]
        clauses.append(f"{column} = ?")
        params.append(value)
        if is_postgres(conn) and digest(column) in _KEYS[key][1]:
            # What the index is on, so that it is used; the text above is what decides.
            clauses.append(f"{digest(column)} = {digest('CAST(? AS text)')}")
            params.append(value)
    return conn.execute(f"SELECT 1 FROM {table} WHERE {' AND '.join(clauses)}"
                        f"{_KEY_FILTERS.get(table, '')}", params).fetchone() is not None
