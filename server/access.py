"""D25, D27 — which projects a request may touch, for one action.

Every function that queries project data for an ``/api`` route or a ``/ui`` page takes a
:class:`Scope` as a required argument and applies :meth:`Scope.where` inside its SQL, before
it counts, orders or limits. A project outside the scope then answers what a project that
does not exist answers, because it is the same query that finds neither.
A helper that is handed ids such a query has just returned (``links.links_for_entries``)
takes no scope.

:func:`scope` is the one place that produces a scope for a request. It answers
:data:`EVERYTHING`, unless a server plugin gave :func:`use` a :class:`Policy`: then it asks
that policy. A policy whose rules limit access also calls :func:`require`, so that no server
without it starts on the same database (:func:`verify`).
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from typing import Protocol

from starlette.requests import Request

from server import storage

SEE = "see"                    # the project exists: listing, lookup, a registration conflict
READ = "read"                  # entries, items, links, feedback, totals
READ_EXTRACT = "read_extract"  # the redacted extract of an entry (D22)
WRITE = "write"                # an entry; feedback
CURATE = "curate"              # links, their revocation, and an entry that is a digest
ACTIONS = frozenset({SEE, READ, READ_EXTRACT, WRITE, CURATE})

# The version of the optional audience contract (:class:`AudiencePolicy`, DESIGN §6.2). A
# plugin reads it to know that the server asks for confirmations.
AUDIENCE_VERSION = 1

# `where` puts its column in the SQL text, so it takes a column name and nothing else.
_COLUMN_RE = re.compile(r"[a-z_]+(\.[a-z_]+)?")


class Where(tuple):
    """An SQL condition and its parameters, in SQLite's text; :meth:`on` gives the text of
    a connection's database. PostgreSQL refuses SQLite's as a type error, so a query that
    forgets ``on`` fails there and cannot widen a scope."""

    postgresql: tuple[str, tuple]

    def on(self, conn: storage.Connection) -> tuple[str, tuple]:
        return self.postgresql if storage.is_postgres(conn) else self


@dataclass(frozen=True, slots=True)
class Scope:
    """An immutable set of projects. Build one with :func:`only`, or use
    :data:`EVERYTHING`; no other value, ``None`` included, stands for either."""

    everything: bool
    project_ids: frozenset[int]

    def __post_init__(self) -> None:
        if type(self.everything) is not bool or type(self.project_ids) is not frozenset:
            raise TypeError("a Scope is EVERYTHING or only(<project ids>)")
        if any(type(project_id) is not int for project_id in self.project_ids):
            raise TypeError("a project id is an int")
        if self.everything and self.project_ids:
            raise ValueError("a Scope is everything or a set of projects, not both")

    def __contains__(self, project_id: int) -> bool:
        """Is the project in scope? It says nothing about whether the project exists."""
        return self.everything or project_id in self.project_ids

    def where(self, column: str) -> Where:
        """An SQL condition that ``column``, a project id, is in scope; its parameters.

        ``column`` is a literal of the calling module, never input. One parameter carries
        any number of projects, so no scope can meet SQLite's limit on them.
        """
        if not _COLUMN_RE.fullmatch(column):
            raise ValueError(f"not a column name: {column!r}")
        ids = sorted(self.project_ids)
        if self.everything:
            condition = Where(("1", ()))
            condition.postgresql = ("TRUE", ())
        else:
            condition = Where((f"{column} IN (SELECT value FROM json_each(?))",
                               (json.dumps(ids),)))
            condition.postgresql = (f"{column} = ANY(CAST(? AS BIGINT[]))", (ids,))
        return condition


EVERYTHING = Scope(True, frozenset())


def only(project_ids: Iterable[int]) -> Scope:
    """The scope of exactly these projects; of none, when there are none."""
    return Scope(False, frozenset(project_ids))


class Policy(Protocol):
    """What a server plugin provides to decide which projects a user reaches (D27).

    ``name`` identifies the policy, and ``version`` is raised when it learns a kind of rule
    that an older copy would misread: :func:`verify` compares both with what the database
    asks for.
    """

    name: str
    version: int

    def scope(self, conn: storage.Connection, user_id: int, action: str) -> Scope:
        """The projects ``user_id`` may do ``action`` on: :data:`EVERYTHING`, or
        :func:`only` of their ids. It is called on every request, from several threads, on
        the request's own connection, which it only reads. For an action it does not know
        it answers ``only(())``.

        The call runs inside a transaction, so that everything one decision reads on
        ``conn`` is one state of the database; what a policy reads elsewhere is not part of
        it. The policy only reads, reads every cursor to its end (an unfinished one can make
        a later write of the request fail), and leaves the transaction and its savepoints
        alone. One that ends the transaction, with a commit, a rollback or ``with conn:``, is
        an error and gives no scope. That undoes nothing it has committed: only what is not
        committed yet is rolled back.

        ``conn`` is a `storage.Connection` of the store the operator selected (D28), and its
        SQL is not translated: a policy that supports both asks `storage.is_postgres`. On
        PostgreSQL the transaction that :func:`scope` opens is read-only, so a write in it
        fails."""


class AudiencePolicy(Policy, Protocol):
    """A policy that also says who reads a protected project (D27; DESIGN §6.2, "Audience of
    a project"). A policy has all three methods or none; with none, no project is protected.

    The core calls them with positional arguments and controls the transaction: a method
    never commits or rolls back, and only :meth:`confirm_audience` writes.
    """

    def audience_protected(self, conn: storage.Connection, project_id: int) -> bool:
        """Does an entry for this project need a confirmation?"""

    def audience(self, conn: storage.Connection, project_id: int, user_id: int, client: str,
                 profile: str) -> dict:
        """``{"protected": True, "readers": ["name <email>", …], "revision": "opaque",
        "confirmed": bool}`` of a protected project. The revision is a fresh one after every
        change of the effective readers; ``confirmed`` is about this user, client, profile
        and the current revision."""

    def confirm_audience(self, conn: storage.Connection, project_id: int, user_id: int,
                         client: str, profile: str, revision: str) -> bool:
        """Record the confirmation, or answer ``False`` if ``revision`` is not current."""


_AUDIENCE_METHODS = ("audience_protected", "audience", "confirm_audience")

# The policy in use and the plugin that provided it; `None` on a server without one. It is the
# process's, and nothing resets it: `refuse_another_load` keeps it to one application.
_in_use: tuple[Policy, str] | None = None


def use(policy: Policy) -> None:
    """Ask ``policy`` for every scope. A server plugin calls this from ``register(app)``.

    There is one policy: a second call raises, which stops the start (D21), and so does a
    call from anywhere else, such as a running server's request.
    """
    global _in_use
    from server import db    # here, because `db` imports the modules that import this one
    plugin = db.current_plugin()
    if plugin is None:
        raise RuntimeError("access.use was called outside a plugin's register(app)")
    _check(policy.name, policy.version)
    methods = [getattr(policy, name, None) for name in _AUDIENCE_METHODS]
    if any(method is not None for method in methods) and not all(map(callable, methods)):
        raise TypeError(f"access policy {policy.name!r} needs all of "
                        f"{', '.join(_AUDIENCE_METHODS)} as methods, or none")
    if _in_use is not None:
        first, provider = _in_use
        raise RuntimeError(f"access policy {policy.name!r} of plugin {plugin!r} cannot be "
                           f"used: policy {first.name!r} of plugin {provider!r} already is")
    _in_use = policy, plugin


def refuse_another_load() -> None:
    """Raise while a policy is in use. `plugins.load` calls this before it looks for a plugin.

    A second application of the same process would be answered by the policy of the first,
    whatever is installed by then, and would start on a database that requires it.
    """
    if _in_use is not None:
        policy, provider = _in_use
        raise RuntimeError("server plugins cannot be loaded again in this process: access "
                           f"policy {policy.name!r} of plugin {provider!r} is in use")


def _check(name: str, version: int) -> None:
    if type(name) is not str or not name or type(version) is not int:
        raise TypeError("an access policy has a name and an integer version")


def scope(conn: storage.Connection, request: Request, action: str) -> Scope:
    """The projects the signed-in user of ``request`` may do ``action`` on: all of them, or
    those the policy in use answers.

    The policy is asked on every request and no answer is kept. A request is judged by the
    rules of one moment (:func:`_one_state`): a change that commits after it counts from the
    next request. Every action is kept within :data:`SEE`: a client finds a
    project by its listing, so there is no use in writing to one it cannot see. A
    request that passed no authentication gate has no user and gets no scope.
    """
    if action not in ACTIONS:
        raise ValueError(f"unknown action: {action!r}")
    user_id = getattr(request.state, "user_id", None)
    if user_id is None:
        raise PermissionError("no signed-in user: this request has no scope")
    if _in_use is None:
        return EVERYTHING
    policy = _in_use[0]
    with _one_state(conn, policy):
        allowed = _ask(policy, conn, user_id, SEE)
        if action != SEE:
            allowed = _both(allowed, _ask(policy, conn, user_id, action))
    return allowed


@contextmanager
def _one_state(conn: storage.Connection, policy: Policy) -> Iterator[None]:
    """Every read of the block sees one state of the database. With one state for each read,
    a change of the rules between two of them could allow what they deny before it and after
    it.

    The transaction is :func:`storage.read_view`'s: it takes no write lock, and a writer does
    not wait for it. It is rolled back before the route goes on, because a write on a
    connection that still reads an older state is refused. A transaction that the caller has
    open is used as it is, and stays open: inside :func:`storage.read_view` or
    :func:`storage.begin_write` it gives one state on either store. The savepoint is how the
    end of either is noticed, also when the policy has opened another one since. On
    PostgreSQL it also makes a caller's transaction usable again after a query that failed.
    """
    with nullcontext() if conn.in_transaction else storage.read_view(conn):
        conn.execute("SAVEPOINT access_decision")
        try:
            yield
        finally:
            try:
                conn.execute("ROLLBACK TO access_decision")
                conn.execute("RELEASE access_decision")
            except (sqlite3.OperationalError, storage.Error) as exc:
                raise RuntimeError(f"access policy {policy.name!r} ended the transaction of "
                                   "the decision") from exc


def _ask(policy: Policy, conn: storage.Connection, user_id: int, action: str) -> Scope:
    """The policy's own answer, or an error that nothing turns into another answer: a
    policy that raised an `HTTPException` would otherwise choose the status."""
    try:
        answer = policy.scope(conn, user_id, action)
    except Exception as exc:
        raise RuntimeError(f"access policy {policy.name!r} failed for {action!r}") from exc
    if type(answer) is not Scope:
        raise TypeError(f"access policy {policy.name!r} answered {type(answer).__name__} "
                        f"for {action!r}, not a Scope")
    return answer


def _both(one: Scope, other: Scope) -> Scope:
    """The projects that are in both scopes."""
    if one.everything:
        return other
    return one if other.everything else only(one.project_ids & other.project_ids)


# --------------------------------------------------------------------------- #
# The audience of a project (optional)                                         #
# --------------------------------------------------------------------------- #
def _audience_policy() -> AudiencePolicy | None:
    policy = None if _in_use is None else _in_use[0]
    return None if getattr(policy, "audience", None) is None else policy


def audience_in_use() -> bool:
    """Can a project of this server be protected?"""
    return _audience_policy() is not None


def _call(policy: AudiencePolicy, method: str, *args):
    """The method's answer. Its exception never reaches a route as it is: an integrity error
    would be read there as a duplicate."""
    try:
        return getattr(policy, method)(*args)
    except Exception as exc:
        raise RuntimeError(f"access policy {policy.name!r} failed in {method}") from exc


def _malformed(policy: AudiencePolicy, method: str) -> TypeError:
    # Without the answer: it holds names and addresses.
    return TypeError(f"access policy {policy.name!r} gave a malformed answer to {method}")


def _is_protected(policy: AudiencePolicy, conn: storage.Connection, project_id: int) -> bool:
    answer = _call(policy, "audience_protected", conn, project_id)
    if type(answer) is not bool:
        raise _malformed(policy, "audience_protected")
    return answer


def protected(conn: storage.Connection, project_ids: Iterable[int]) -> frozenset[int]:
    """Those of these projects whose entries need a confirmed audience."""
    policy = _audience_policy()
    if policy is None:
        return frozenset()
    with _one_state(conn, policy):
        return frozenset(project_id for project_id in project_ids
                         if _is_protected(policy, conn, project_id))


def audience(conn: storage.Connection, project_id: int, user_id: int, client: str,
             profile: str) -> dict:
    """``{"protected": False}``, or the policy's answer once its shape has been checked."""
    policy = _audience_policy()
    if policy is None:
        return {"protected": False}
    with _one_state(conn, policy):
        if not _is_protected(policy, conn, project_id):
            return {"protected": False}
        answer = _call(policy, "audience", conn, project_id, user_id, client, profile)
    if (type(answer) is not dict
            or set(answer) != {"protected", "readers", "revision", "confirmed"}
            or answer["protected"] is not True
            or type(answer["confirmed"]) is not bool
            or type(answer["revision"]) is not str or not answer["revision"]
            or type(answer["readers"]) is not list
            or any(type(reader) is not str for reader in answer["readers"])):
        raise _malformed(policy, "audience")
    return answer


def confirm_audience(conn: storage.Connection, project_id: int, user_id: int, client: str,
                     profile: str, revision: str) -> bool:
    """Record that the user confirms ``revision`` for this source, if it is the current one.

    It belongs in the caller's :func:`storage.begin_write`, which the caller commits on
    ``True`` and rolls back on anything else.
    """
    if not conn.in_transaction:
        raise RuntimeError("access.confirm_audience belongs in the caller's write transaction")
    if audience(conn, project_id, user_id, client, profile).get("revision") != revision:
        return False
    policy = _audience_policy()
    conn.execute("SAVEPOINT audience_confirmation")
    answer = _call(policy, "confirm_audience", conn, project_id, user_id, client, profile,
                   revision)
    try:    # as in `_one_state`: how the end of the transaction is noticed
        conn.execute("RELEASE audience_confirmation")
    except (sqlite3.OperationalError, storage.Error) as exc:
        raise RuntimeError(f"access policy {policy.name!r} ended the transaction of "
                           "the confirmation") from exc
    if type(answer) is not bool:
        raise _malformed(policy, "confirm_audience")
    return answer


# --------------------------------------------------------------------------- #
# The policy a database requires                                               #
# --------------------------------------------------------------------------- #
# At most one row: rules that limit who reaches what are in this database, and a server
# without the policy that reads them would answer everything.
_REQUIREMENT_DDL = (
    "CREATE TABLE IF NOT EXISTS access_requirement ("
    "id INTEGER PRIMARY KEY CHECK (id = 1), "
    "policy TEXT NOT NULL, "
    "min_version INTEGER NOT NULL, "
    "set_at TEXT NOT NULL)"
)


def ensure_access_schema(conn: sqlite3.Connection) -> None:
    """Idempotent: the ``access_requirement`` table, on SQLite (``pg_schema`` has
    PostgreSQL's). A presence check first, so that a start and an ``admin.py`` command on a
    migrated database take no write lock."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                    "AND name = 'access_requirement'").fetchone() is not None:
        return
    conn.execute(_REQUIREMENT_DDL)


def requirement(conn: storage.Connection) -> storage.Row | None:
    """The requirement's ``policy``, ``min_version`` and ``set_at``, if there is one."""
    return conn.execute(
        "SELECT policy, min_version, set_at FROM access_requirement").fetchone()


def require(conn: storage.Connection, name: str, version: int) -> None:
    """Record that a server starts on this database only with policy ``name``, at
    ``version`` or later.

    A policy's plugin calls this inside the transaction that writes a rule limiting access,
    so that no committed rule lacks its requirement. It never commits, never lowers the
    version, and refuses to replace one policy by another.
    """
    from server import db    # here, as in `use`
    _check(name, version)
    if not conn.in_transaction:
        raise RuntimeError("access.require belongs in the transaction that writes the rule")
    conn.execute(
        "INSERT INTO access_requirement (id, policy, min_version, set_at) "
        "VALUES (1, ?, ?, ?) "
        "ON CONFLICT (id) DO UPDATE SET min_version = excluded.min_version, "
        "set_at = excluded.set_at WHERE access_requirement.policy = excluded.policy "
        "AND access_requirement.min_version < excluded.min_version",
        (name, version, db.iso_now()))
    required = requirement(conn)[0]
    if required != name:
        raise RuntimeError(f"this database already requires the access policy {required!r}, "
                           f"so it cannot require {name!r}")


def verify(conn: storage.Connection) -> None:
    """Refuse to start on a database that requires a policy other than the one in use."""
    required = requirement(conn)
    if required is None:
        return
    name, version = required[0], required[1]
    policy = None if _in_use is None else _in_use[0]
    if policy is None or policy.name != name or policy.version < version:
        in_use = "none" if policy is None else f"{policy.name!r}, version {policy.version}"
        raise RuntimeError(
            f"this database requires the access policy {name!r}, version {version} or later; "
            f"the policy in use is {in_use}. Install the server plugin that provides it "
            "(RUNBOOK §2, \"A database that requires an access policy\")")
