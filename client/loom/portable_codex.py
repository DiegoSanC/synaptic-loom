"""Codex threads as normalized turns. **Not a reader: nothing loads this module.**

It holds what Loom knows of one format: the ``Thread`` and ``Turn`` objects of the app-server
protocol, as ``codex app-server generate-json-schema`` exports them in :data:`SCHEMA_VERSION`.
It opens no file, starts no process and finds no profile. The caller gives the objects.

R1 and R2 are blocked for Codex, so ``portable.py`` must get no source that uses this. The
evidence and the missing proofs are in ``docs/qualification/codex.md``.

What the caller must give :func:`records`: all the pages of ``thread/turns/list``, with
``sortDirection: "asc"`` and ``itemsView: "full"``. The defaults of the protocol are the
opposite order and a summary.
"""
from __future__ import annotations

import os
from collections.abc import Sequence
from datetime import datetime, timezone

from loom.portable import Record, Session, Turn
from loom.portable_store import escape
from loom.transcript_adapter import AdapterError

SCHEMA_VERSION = "0.180.0"
#: The value for ``codex exec --thread-source`` in a future executor.
OWN_THREAD_SOURCE = "loom-summarizer"

_STATUSES = ("completed", "interrupted", "failed", "inProgress")
_INPUTS_WITHOUT_TEXT = ("image", "localImage", "audio", "localAudio", "skill", "mention")
#: Every other item of the schema. A type that is not here is an error: it could hold text.
_OTHER_ITEMS = (
    "hookPrompt", "functionCallOutput", "plan", "reasoning", "commandExecution", "fileChange",
    "mcpToolCall", "dynamicToolCall", "collabAgentToolCall", "subAgentActivity", "webSearch",
    "imageView", "sleep", "imageGeneration", "enteredReviewMode", "exitedReviewMode",
    "contextCompaction")


def session(thread: dict, *, account: str) -> Session:
    """The session of one ``Thread``. ``account`` is the caller's: the schema has no mark
    that is always there. ``roots`` are the directories as the client names them."""
    source = thread.get("threadSource")
    if source is not None and not isinstance(source, str):
        raise AdapterError("thread: threadSource is not text")
    roots = [_directory(thread.get("cwd"))]
    # Only in the experimental schema. Without it, a second directory is not visible.
    for environment in _list(thread.get("environments") or [], "thread: environments"):
        roots.append(_directory(_field(environment, "cwd")))
        roots += map(_directory, _list(_field(environment, "runtimeWorkspaceRoots"),
                                       "thread: runtimeWorkspaceRoots"))
    return Session(id=_text(thread.get("id"), "thread: id"), roots=tuple(dict.fromkeys(roots)),
                   account=account, idle_since=_time(thread.get("updatedAt"), "thread: updatedAt"),
                   summarizer=source == OWN_THREAD_SOURCE)


def records(thread: dict, turns: Sequence[dict]) -> list[Turn | Record]:
    """The messages of ``turns``, oldest first, up to the first open turn. One Codex turn
    gives one :class:`Turn` for each message, all with the start time of the Codex turn."""
    if thread.get("forkedFromId") is not None or thread.get("parentThreadId") is not None:
        raise AdapterError("thread: it can hold copied turns, and the schema does not mark them")
    found: list[Turn | Record] = []
    seen: set[str] = set()
    previous = None
    for position, turn in enumerate(_list(turns, "turns"), 1):
        where = f"turn {position}"
        turn_id = _text(_field(turn, "id"), f"{where}: id")
        if not turn_id or turn_id in seen:
            raise AdapterError(f"{where}: id is empty or repeated")
        seen.add(turn_id)
        status = _field(turn, "status")
        if status not in _STATUSES:
            raise AdapterError(f"{where}: unknown status")
        if status == "inProgress" or (status != "completed" and turn.get("completedAt") is None):
            found.append(Turn(escape(turn_id), "user", "",
                              datetime.fromtimestamp(0, timezone.utc), completed=False))
            break
        at = _time(turn.get("startedAt"), f"{where}: startedAt")
        if previous is not None and at < previous:
            raise AdapterError(f"{where}: it starts before the turn that precedes it")
        previous = at
        if turn.get("itemsView", "full") != "full":
            raise AdapterError(f"{where}: its items are not loaded")
        for index, item in enumerate(_list(turn.get("items"), f"{where}: items"), 1):
            found.append(_item(item, turn_id, at, f"{where} item {index}"))
    return found


def _item(item: object, turn_id: str, at: datetime, where: str) -> Turn | Record:
    kind = _field(item, "type")
    if kind in _OTHER_ITEMS:
        return Record(kind)
    if kind == "userMessage":
        role, text = "user", _input_text(item.get("content"), where)
    elif kind == "agentMessage":
        role, text = "assistant", _text(item.get("text"), f"{where}: text")
    else:
        raise AdapterError(f"{where}: unknown type")
    item_id = _text(item.get("id"), f"{where}: id")
    if not text.strip():
        return Record(kind)
    return Turn(f"{escape(turn_id)}/{escape(item_id)}", role, text, at)


def _input_text(content: object, where: str) -> str:
    parts = []
    for part in _list(content, f"{where}: content"):
        kind = _field(part, "type")
        if kind == "text":
            parts.append(_text(part.get("text"), f"{where}: text"))
        elif kind not in _INPUTS_WITHOUT_TEXT:
            raise AdapterError(f"{where}: unknown input type")
    return "\n".join(parts)


# --- shapes. The message of an error has a position and never a value ---------------------
def _field(value: object, name: str) -> object:
    if not isinstance(value, dict):
        raise AdapterError(f"no object with {name}")
    return value.get(name)


def _list(value: object, where: str) -> Sequence:
    if not isinstance(value, (list, tuple)):
        raise AdapterError(f"{where}: not a list")
    return value


def _text(value: object, where: str) -> str:
    try:
        if isinstance(value, str) and value.encode("utf-8") is not None:
            return value
    except UnicodeEncodeError:
        pass
    raise AdapterError(f"{where}: no valid text")


def _directory(value: object) -> str:
    path = _text(value, "thread: directory")
    if not os.path.isabs(path):
        raise AdapterError("thread: directory is not absolute")
    return path


def _time(value: object, where: str) -> datetime:
    """Unix seconds. ``bool`` is an ``int`` in Python and is not a time."""
    if type(value) is int and value > 0:
        try:
            return datetime.fromtimestamp(value, timezone.utc)
        except (OverflowError, ValueError, OSError):
            pass
    raise AdapterError(f"{where}: no valid time")
