"""Private files of the offline capture engine (:mod:`loom.portable`).

Everything is below ``<LOOM_HOME>/sources/`` (directories 0700, files 0600), and nothing here
reads or writes a file of the Claude Code profile served today::

    sources/lock                      one pass at a time for each LOOM_HOME
    sources/executors.json            quota and sign-in pauses, by executor
    sources/<client>-<profile id>/
        consents.json                 the person's answers; written by allow/refuse only
        cutoffs.json                  consent revisions and lower bounds, never a grant
        suspended.json                consents that a pass suspended
        calls.json                    model calls of one UTC day, counted before each call
        projects/                     the project each session belongs to, for good
        queue/ failed/                markers: ids and times, no session text
        undelivered/                  the prepared delivery of a session, sent again as it is
        receipts/                     unresolved delivery hashes and ranges, never text
        checkpoints/                  how far each session was settled
        quarantine/ log/

A file that exists and cannot be understood raises :class:`StateUnreadable`: a lost
checkpoint or call count is never read as "none". The layout is private to the engine until
there is evidence of the native clients.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, fields
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from loom import processor
from loom.config import Config

SOURCES_DIR = "sources"
_SESSION_DIRS = ("projects", "queue", "failed", "undelivered", "receipts", "checkpoints", "quarantine")


class StateUnreadable(Exception):
    """A state file is damaged. The message names the kind of file and never its content."""


class UnsafePath(Exception):
    """A directory of the engine is a link or is not a directory."""


def escape(part: str) -> str:
    """One identity component: UTF-8 percent escaping with no safe separator."""
    return quote(part, safe="")


def file_name(session_id: str) -> str:
    """The file name of a session: a digest, so no id can be a path, be too long, or
    collide with another one on a file system that ignores case."""
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest() + ".json"


def private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise UnsafePath(path.name)
    path.chmod(0o700)
    return path


@contextmanager
def file_lock(path: Path, *, wait: bool) -> Iterator[bool]:
    """An exclusive ``flock`` on ``path``; yields ``False`` when another process has it."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        os.close(fd)


def read_object(path: Path, kind: str) -> dict | None:
    """The JSON object in ``path``; ``None`` only when there is no file."""
    try:
        data = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        raise StateUnreadable(f"{kind} file unreadable") from None
    if not isinstance(data, dict):
        raise StateUnreadable(f"{kind} file unreadable")
    return data


@dataclass
class SourceConfig(Config):
    """The installed config with the per-session directories of one source.

    ``loom_home`` stays the real one, so the scanner and the prompt are the installed ones,
    and the processor's helpers write below ``source_dir``.
    """

    source_dir: Path | None = None

    @classmethod
    def of(cls, cfg: Config, source_dir: Path, model: str) -> "SourceConfig":
        values = {f.name: getattr(cfg, f.name) for f in fields(Config)}
        return cls(**{**values, "model": model, "source_dir": source_dir})

    @property
    def queue_dir(self) -> Path:
        return self.source_dir / "queue"

    @property
    def failed_dir(self) -> Path:
        return self.source_dir / "failed"

    @property
    def quarantine_dir(self) -> Path:
        return self.source_dir / "quarantine"

    @property
    def log_dir(self) -> Path:
        return self.source_dir / "log"


@dataclass(frozen=True)
class Checkpoint:
    """How far a session is settled: its first ``turns`` finished turns, and their digest."""

    turns: int
    last_turn_id: str | None
    prefix_sha256: str

    @classmethod
    def parse(cls, data: object, kind: str) -> "Checkpoint":
        try:
            found = cls(data["turns"], data["last_turn_id"], data["prefix_sha256"])
        except (KeyError, TypeError):
            raise StateUnreadable(f"{kind} file unreadable") from None
        if (type(found.turns) is not int or found.turns < 0
                or not isinstance(found.prefix_sha256, str)):
            raise StateUnreadable(f"{kind} file unreadable")
        return found


class SourceStore:
    """The files of one source. All but the consents belong to the pass that has the lock."""

    def __init__(self, cfg: SourceConfig):
        self.dir = cfg.source_dir

    def open(self) -> None:
        """Make the directories, and remove what a killed pass was still writing."""
        private_dir(self.dir.parent)
        private_dir(self.dir)
        for name in (*_SESSION_DIRS, "log"):
            private_dir(self.dir / name)
        for name in _SESSION_DIRS:
            for left in (self.dir / name).glob(".loom-*.tmp"):
                left.unlink(missing_ok=True)

    def path(self, kind: str, name: str) -> Path:
        return self.dir / kind / name

    # --- consents: written by the person's commands, read by the pass ------------------
    def _cutoffs(self) -> dict[str, dict]:
        records = read_object(self.dir / "cutoffs.json", "cutoffs") or {}
        for record in records.values():
            try:
                if (not isinstance(record["id"], str) or type(record["refused"]) is not bool
                        or datetime.fromisoformat(record["floor"]).tzinfo is None):
                    raise ValueError
            except (TypeError, KeyError, ValueError):
                raise StateUnreadable("cutoffs file unreadable") from None
        return records

    def consents(self) -> dict[str, dict]:
        answers = read_object(self.dir / "consents.json", "consents") or {}
        cutoffs = self._cutoffs()
        # A restored or interrupted write never revives a superseded grant.
        return {key: answer for key, answer in answers.items()
                if key in cutoffs and answer.get("id") == cutoffs[key]["id"]}

    def edit_consent(self, project: str, change) -> None:
        """Replace the record of ``project`` by ``change(previous record or {})``."""
        private_dir(self.dir.parent)
        private_dir(self.dir)
        with file_lock(self.dir / "consents.lock", wait=True):
            consents = self.consents()
            cutoffs = self._cutoffs()
            previous = cutoffs.get(project, {})
            answer = change({"floor": previous.get("floor"),
                             "state": "disabled" if previous.get("refused") else None})
            # Persist the restriction before the grant. After a crash between
            # writes there is no matching permission, but the cutoff survives.
            cutoffs[project] = {"id": answer["id"], "refused": answer["state"] == "disabled",
                                "floor": answer["floor"] or answer["since"]}
            processor._atomic_write_json(self.dir / "cutoffs.json", cutoffs)
            consents[project] = answer
            processor._atomic_write_json(self.dir / "consents.json", consents)

    # --- suspended consents ------------------------------------------------------------
    def suspension(self, project: str, consent_id: str) -> str | None:
        record = (read_object(self.dir / "suspended.json", "suspended") or {}).get(project)
        if isinstance(record, dict) and record.get("consent") == consent_id:
            return record.get("reason")
        return None

    def suspend(self, project: str, consent_id: str, reason: str) -> None:
        suspended = read_object(self.dir / "suspended.json", "suspended") or {}
        suspended[project] = {"consent": consent_id, "reason": reason}
        processor._atomic_write_json(self.dir / "suspended.json", suspended)

    # --- model calls of the day --------------------------------------------------------
    def calls(self, day: str) -> tuple[str, int]:
        """``(day, calls)`` to count on. A clock that goes back keeps the later day."""
        data = read_object(self.dir / "calls.json", "calls")
        if data is None:
            return day, 0
        stored, calls = data.get("day"), data.get("calls")
        if not isinstance(stored, str) or type(calls) is not int:
            raise StateUnreadable("calls file unreadable")
        return (stored, calls) if stored >= day else (day, 0)

    def count_call(self, day: str) -> None:
        day, calls = self.calls(day)
        processor._atomic_write_json(self.dir / "calls.json", {"day": day, "calls": calls + 1})

    # --- markers -----------------------------------------------------------------------
    def markers(self) -> list[tuple[Path, dict | None]]:
        """The queue, oldest first. ``None`` for a marker that cannot be understood."""
        found = []
        for path in (self.dir / "queue").glob("*.json"):
            try:
                marker = read_object(path, "queue")
            except StateUnreadable:
                marker = None
            if marker is not None and not all(
                    isinstance(marker.get(key), str)
                    for key in ("session", "project", "consent", "since", "marked_at")):
                marker = None
            found.append((path, marker))
        return sorted(found, key=lambda m: ((m[1] or {}).get("marked_at", ""), m[0].name))

    def is_known(self, name: str) -> bool:
        """The session waits in the queue, or is parked until the person recovers it."""
        return self.path("queue", name).exists() or self.path("failed", name).exists()

    def remove_marker(self, name: str) -> None:
        self.path("queue", name).unlink(missing_ok=True)
        self.path("failed", name).unlink(missing_ok=True)

    # --- the project of a session ------------------------------------------------------
    def project(self, name: str) -> str | None:
        """The canonical project the session was first queued for; ``None`` when it never
        was. A session that has work and no record is damaged, not new."""
        data = read_object(self.path("projects", name), "projects")
        if data is None:
            if self.is_known(name) or any(self.path(kind, name).exists()
                                          for kind in ("checkpoints", "undelivered", "receipts")):
                raise StateUnreadable("projects file unreadable")
            return None
        if not isinstance(data.get("project"), str):
            raise StateUnreadable("projects file unreadable")
        return data["project"]

    def bind(self, name: str, project: str) -> None:
        processor._atomic_write_json(self.path("projects", name), {"project": project})

    # --- checkpoint and prepared delivery ----------------------------------------------
    def checkpoint(self, name: str) -> Checkpoint | None:
        data = read_object(self.path("checkpoints", name), "checkpoints")
        return None if data is None else Checkpoint.parse(data, "checkpoints")

    def settle(self, name: str, checkpoint: Checkpoint) -> None:
        """The checkpoint first: a crash after it finds a delivery that is already covered."""
        processor._atomic_write_json(self.path("checkpoints", name), vars(checkpoint))
        self.discard_prepared(name)

    def prepared(self, name: str) -> dict | None:
        receipt = read_object(self.path("receipts", name), "receipts")
        data = (receipt if receipt is not None
                else read_object(self.path("undelivered", name), "undelivered"))
        if data is None:
            return None
        try:
            if receipt is not None or "receipt" in data:
                if not isinstance(data["receipt"], str) or not data["receipt"]:
                    raise ValueError
                return {"project": str(data["project"]), "receipt": data["receipt"],
                        "checkpoint": Checkpoint.parse(data["checkpoint"], "undelivered")}
            return {"project": str(data["project"]), "payload": dict(data["payload"]),
                    "label_fallbacks": int(data["label_fallbacks"]),
                    "first_at": datetime.fromisoformat(data["first_at"]),
                    "checkpoint": Checkpoint.parse(data["checkpoint"], "undelivered")}
        except (KeyError, TypeError, ValueError):
            raise StateUnreadable("undelivered file unreadable") from None

    def prepare(self, name: str, prepared: dict) -> None:
        processor._atomic_write_json(self.path("undelivered", name), {
            **prepared, "first_at": prepared["first_at"].isoformat(),
            "checkpoint": vars(prepared["checkpoint"])})

    def hold_receipt(self, name: str, prepared: dict) -> None:
        """Write the text-free receipt first. If interrupted, it takes precedence."""
        processor._atomic_write_json(self.path("receipts", name), {
            "project": prepared["project"], "receipt": prepared["payload"]["content_hash"],
            "checkpoint": vars(prepared["checkpoint"])})

        self.path("undelivered", name).unlink(missing_ok=True)

    def forget_text(self, name: str) -> None:
        prepared = self.prepared(name)
        if prepared and "receipt" not in prepared:
            self.hold_receipt(name, prepared)
        else:
            self.path("undelivered", name).unlink(missing_ok=True)

    def discard_prepared(self, name: str) -> None:
        self.path("undelivered", name).unlink(missing_ok=True)
        self.path("receipts", name).unlink(missing_ok=True)

    def discard_prepared_of(self, project: str) -> None:
        """The person said no: their prepared text does not wait for the next pass."""
        for path in (self.dir / "undelivered").glob("*.json"):
            try:
                data = read_object(path, "undelivered") or {}
            except StateUnreadable:
                continue
            if data.get("project") == project:
                self.forget_text(path.name)
