"""Summaries whose entry has not reached the server yet (DESIGN.md §4.2, step 9).

The summary is the one part of an entry that costs a model call; the rest is rebuilt from
the transcript on every pass. So the processor stores it before the POST and, when the
POST fails, the next pass over the same delta posts it instead of asking the model again —
the same reason ``loom curate`` keeps its intent log.

One file per summary, ``<LOOM_HOME>/undelivered/<content_hash>.json``. The hash covers the
delta, its range, the model and the prompt version, so a summary is found only by the
delta it was made from. The payload is NOT stored: a replay is built, scanned and posted by
the same code as a first attempt.

The files hold session content: mode 0600 in a 0700 directory, and none outlives the
marker it waits on or the project being enabled on this machine (D9; step 9 names the
exceptions). Losing one costs a model call and nothing else, so no failure here reaches the
capture: a directory that cannot be listed, an entry of it that cannot be examined, or a
file that cannot be deleted, is one ``undelivered_not_pruned`` line in the log. Every
function runs under the processor's lock, except :func:`discard_not_enabled`, which needs
none.
"""
from __future__ import annotations

import json
import os
from collections.abc import Collection
from pathlib import Path

# Cycle by design, as in ``sweep``: used only at call time.
from loom import processor, projects_local
from loom.config import CAPTURE_MODE_OPT_IN, Config

UNDELIVERED_DIR = "undelivered"


def _path(cfg: Config, content_hash: str) -> Path:
    return cfg.loom_home / UNDELIVERED_DIR / f"{content_hash}.json"


def _read(path: Path) -> dict | None:
    """The record in ``path`` when it is one this module wrote for that name, else ``None``."""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    if (isinstance(record, dict) and isinstance(record.get("summary"), str)
            and path.name == f"{record.get('content_hash')}.json"):
        return record
    return None


def store(cfg: Config, *, content_hash: str, project_remote: str, session_id: str,
          covered_from: str | None, covered_to: str | None, summary: str) -> None:
    """Store ``summary`` durably, replacing an earlier one for the same delta.

    Raises ``OSError`` when it cannot be written; the caller posts the entry anyway.
    """
    path = _path(cfg, content_hash)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    # Written through ``mkstemp``, so the file is 0600 from its first byte.
    processor._atomic_write_json(path, {
        "content_hash": content_hash,
        "project_remote": project_remote,
        "session_id": session_id,
        "covered_from": covered_from,
        "covered_to": covered_to,
        "model": cfg.model,
        "prompt_version": cfg.prompt_version,
        "stored_at": processor._now_iso(),
        "summary": summary,
    })


def load(cfg: Config, content_hash: str) -> str | None:
    """The stored summary of exactly this delta, or ``None`` (none, or unreadable)."""
    record = _read(_path(cfg, content_hash))
    return record["summary"] if record else None


def discard(cfg: Config, session_id: str, *, keep: str | None = None) -> None:
    """Delete the session's stored summaries, except the one for the hash ``keep``."""
    for path in _files(cfg):
        record = _read(path)
        if (record and record.get("session_id") == session_id
                and record["content_hash"] != keep):
            _unlink(cfg, path)


def discard_not_enabled(cfg: Config) -> None:
    """In ``opt_in`` mode, delete every file not known to belong to a project enabled on
    this machine: the condition of the local gate (step 3b), without the server.

    Safe without the lock: a pass that is posting holds its summary in memory, and one
    whose file is gone summarizes again. The temporary file of a pass that is storing a
    summary goes too: that pass logs ``summary_not_stored`` and posts.
    """
    if cfg.capture_mode != CAPTURE_MODE_OPT_IN:
        return
    for path in _files(cfg):
        remote = (_read(path) or {}).get("project_remote")
        if (not isinstance(remote, str)
                or projects_local.state_of(cfg, remote) != projects_local.ENABLED):
            _unlink(cfg, path)


def prune(cfg: Config, pending: Collection[str]) -> None:
    """Delete every file that no session in ``pending`` waits on.

    ``pending`` is the sessions with a marker in the queue. What goes is the summary of a
    marker that was parked or removed by hand, a file nobody can read, and the temporary
    file of a pass killed while writing one.
    """
    for path in _files(cfg):
        record = _read(path)
        if record is None or str(record.get("session_id")) not in pending:
            _unlink(cfg, path)


def _files(cfg: Config) -> list[Path]:
    files: list[Path] = []
    try:
        # `scandir` tells a file apart in a directory whose files cannot be reached.
        with os.scandir(cfg.loom_home / UNDELIVERED_DIR) as found:
            for entry in found:
                try:
                    if entry.is_file():
                        files.append(Path(entry))
                except OSError as exc:    # a link that points to itself; the rest is listed
                    _log_not_pruned(cfg, exc)
    except FileNotFoundError:    # nothing was ever stored
        pass
    except OSError as exc:
        _log_not_pruned(cfg, exc)
    return files


def _unlink(cfg: Config, path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        _log_not_pruned(cfg, exc)


def _log_not_pruned(cfg: Config, exc: OSError) -> None:
    processor._log(cfg, "undelivered", "undelivered_not_pruned", type(exc).__name__)
