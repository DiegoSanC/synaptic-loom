"""D25 — which projects a request may touch, for one action.

Every function that queries project data for an ``/api`` route takes a :class:`Scope` as a
required argument and applies :meth:`Scope.where` inside its SQL, before it counts, orders
or limits. A project outside the scope then answers what a project that does not exist
answers, because it is the same query that finds neither.
A helper that is handed ids such a query has just returned (``links.links_for_entries``)
takes no scope.

:func:`scope` is the one place that produces a scope for a request. Every signed-in user
may touch every project, so it answers :data:`EVERYTHING`.
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass

from starlette.requests import Request

SEE = "see"                    # the project exists: listing, lookup, a registration conflict
READ = "read"                  # entries, items, links, feedback, totals
READ_EXTRACT = "read_extract"  # the redacted extract of an entry (D22)
WRITE = "write"                # an entry; feedback
CURATE = "curate"              # links, their revocation, and an entry that is a digest
ACTIONS = frozenset({SEE, READ, READ_EXTRACT, WRITE, CURATE})

# `where` puts its column in the SQL text, so it takes a column name and nothing else.
_COLUMN_RE = re.compile(r"[a-z_]+(\.[a-z_]+)?")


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

    def where(self, column: str) -> tuple[str, tuple]:
        """An SQL condition that ``column``, a project id, is in scope; its parameters.

        ``column`` is a literal of the calling module, never input. One parameter carries
        any number of projects, so no scope can meet SQLite's limit on them.
        """
        if not _COLUMN_RE.fullmatch(column):
            raise ValueError(f"not a column name: {column!r}")
        if self.everything:
            return "1", ()
        return (f"{column} IN (SELECT value FROM json_each(?))",
                (json.dumps(sorted(self.project_ids)),))


EVERYTHING = Scope(True, frozenset())


def only(project_ids: Iterable[int]) -> Scope:
    """The scope of exactly these projects; of none, when there are none."""
    return Scope(False, frozenset(project_ids))


def scope(conn: sqlite3.Connection, request: Request, action: str) -> Scope:
    """The projects the signed-in user of ``request`` may do ``action`` on: all of them.

    A request that passed no authentication gate has no user and gets no scope.
    """
    if action not in ACTIONS:
        raise ValueError(f"unknown action: {action!r}")
    if getattr(request.state, "user_id", None) is None:
        raise PermissionError("no signed-in user: this request has no scope")
    return EVERYTHING
