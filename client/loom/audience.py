"""Confirmed audience of a protected project (docs/qualification/audience.md).

The server says who reads a project, under an opaque ``revision``. A person confirms one
exact revision for one client and profile with ``loom audience --confirm``, and the server
accepts an entry of a protected project only with that revision. Here: the answer of the
server, checked, and the record of the projects that wait, for ``loom status``. Nothing in
this module confirms, and a capture pass never does.
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass

# Cycle by design, as in ``undelivered``: used only at call time.
from loom import processor
from loom.config import Config

#: The identity of the scheduled Claude Code capture.
CLAUDE_CLIENT, CLAUDE_PROFILE = "claude", "default"
CLIENT_RE = re.compile(r"[a-z][a-z0-9-]{0,31}")
# No dash: the last dash of ``<client>-<profile id>`` always separates the two.
PROFILE_RE = re.compile(r"[a-z0-9]{1,64}")
#: The status of an entry or a confirmation whose revision is absent, old or not confirmed.
CONFIRMATION_REQUIRED = 412
#: The outcome of work that waits for the person. It keeps the marker and counts no attempt.
PAUSED = "paused_audience"
NOT_CONFIRMED, REFUSED = "not_confirmed", "refused_by_server"
UNREADABLE = "audience answer unreadable"
PAUSED_FILE = "audience_paused.json"


class AudienceRefused(Exception):
    """The server answered with ``status``, which is not a 200."""

    def __init__(self, status: int):
        super().__init__(f"GET /api/audience returned {status}")
        self.status = status


class AudienceUnreadable(Exception):
    """A 200 that does not say what the contract says. Never read as "open"."""


@dataclass(frozen=True)
class Audience:
    protected: bool
    readers: tuple[str, ...] = ()
    revision: str = ""
    confirmed: bool = False


def fetch(api, remote: str, client: str, profile: str) -> Audience:
    """Who reads ``remote`` now, and whether this client and profile confirmed it.

    Raises :class:`AudienceRefused`, :class:`AudienceUnreadable` or ``ServerUnreachable``.
    """
    resp = api.audience(remote, client, profile)
    if resp.status_code != 200:
        raise AudienceRefused(resp.status_code)
    try:
        body = resp.json()
    except ValueError:
        raise AudienceUnreadable(UNREADABLE) from None
    if isinstance(body, dict) and body.get("protected") is False:
        return Audience(False)
    if (not isinstance(body, dict) or body.get("protected") is not True
            or not isinstance(body.get("revision"), str) or not body["revision"]
            or type(body.get("confirmed")) is not bool
            or not isinstance(body.get("readers"), list)
            or not all(isinstance(reader, str) for reader in body["readers"])):
        raise AudienceUnreadable(UNREADABLE)
    return Audience(True, tuple(body["readers"]), body["revision"], body["confirmed"])


def is_listed_protected(projects: list[dict], remote: str) -> bool:
    """What a project listing says. A cached one can be old: the server's 412 decides."""
    return any(p.get("canonical_remote") == remote and p.get("audience_protected") is True
               for p in projects)


def entry_field(client: str, profile: str, revision: str) -> dict:
    """The ``audience`` of ``POST /api/entries``. Added at the send and never stored with
    a prepared entry: the revision can change while the entry waits."""
    return {"client": client, "profile": profile, "revision": revision}


def paused_detail(remote: str, client: str, profile: str, reason: str) -> str:
    return f"{remote} client={client} profile={profile} reason={reason}"


# --- what `loom status` shows -------------------------------------------------------------
def record_paused(cfg: Config, sessions: Mapping[str, int]) -> None:
    """Replace the record by what this pass left waiting (project → sessions). ``since``
    stays from the first pass. A diagnostic: it never fails a pass."""
    path = cfg.loom_home / PAUSED_FILE
    try:
        if not sessions:
            path.unlink(missing_ok=True)
            return
        previous, now = read_paused(cfg), processor._now_iso()
        processor._atomic_write_json(path, {"at": now, "projects": {
            remote: {"since": previous.get(remote, {}).get("since") or now, "sessions": count}
            for remote, count in sessions.items()}})
    except OSError:
        pass


def read_paused(cfg: Config) -> dict[str, dict]:
    """Project → ``{"since", "sessions"}``; ``{}`` with no record or an unreadable one."""
    try:
        data = json.loads((cfg.loom_home / PAUSED_FILE).read_text(encoding="utf-8"))
        projects = data["projects"]
        return {remote: row for remote, row in projects.items() if isinstance(row, dict)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}
