"""Offline exercise: a person confirms one synthetic summary before anything else can use it.

This is option B of docs/qualification/summary-options.md. It is a simulation in memory. It has no
command, reads no transcript, stores nothing, sends nothing, and does not use Loom.

The caller injects the external decisions: the permission, the scan and the answer. An answer here
is a value that a program passed. **It does not prove who gave it, or that a person did.** The
digest identifies a version of the text and its context. It is not a signature.

The revision of a permission must change each time the permission changes. If a permission is
revoked and given again with the same revision, between two checks, the exercise cannot see it.
One thread uses an ``Exercise``.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from itertools import count

PROVENANCE = "manual-confirmation-simulated"
_revisions = count(1)              # one series for the process: two exercises never share a number


class Denied(Exception):
    """Nothing is approved, and the review is closed. The reason never contains the text.

    ``input``: not a synthetic summary, or a screen cannot show it exactly. ``permission``: absent,
    unknown, revoked or for another context. ``scan``: it did not pass. ``cancelled``: no explicit
    yes, or a cancel. ``stale``: the answer or the edit is not for an open review.
    """

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class SyntheticSummary:
    """Invented text and its context. The name is a declaration: no code can verify it."""
    text: str
    source: str
    project: str
    destination: str
    permission_revision: str


@dataclass(frozen=True)
class Permission:
    source: str
    project: str
    destination: str
    revision: str
    allowed: bool


@dataclass(frozen=True)
class Confirmation:
    preview_revision: int
    digest: str
    answer: object


@dataclass(frozen=True)
class Preview:
    summary: SyntheticSummary
    revision: int
    digest: str

    def screen(self) -> str:
        """All that the person approves. Each line of the text starts with a mark, no field does."""
        s = self.summary
        lines = s.text.split("\n")
        return "\n".join([
            "SIMULATION: nothing is sent or stored",
            f"Source: {s.source}",
            f"Project: {s.project}",
            f"Destination: {s.destination}",
            f"Permission revision: {s.permission_revision}",
            f"Preview: {self.revision}",
            f"SHA-256: {self.digest}",
            f"Text (lines: {len(lines)}, characters: {len(s.text)}):",
            *(f"| {line}" for line in lines),
            "Answer yes to approve this text for this destination. Any other answer cancels."])

    def answer(self, answer: object) -> Confirmation:
        return Confirmation(self.revision, self.digest, answer)


@dataclass(frozen=True)
class SimulatedApproval:
    """The result, in memory. It gives no right to send the text."""
    text: str
    source: str
    project: str
    destination: str
    permission_revision: str
    preview_revision: int
    digest: str
    provenance: str = field(default=PROVENANCE, init=False)


class Exercise:
    """At most one open review. Each call closes it, and only ``propose`` and ``edit`` open one.

    ``permission`` returns the current ``Permission``. ``scan`` returns ``True`` if the text is
    clean. Any other value, and any exception, is a denial.
    """

    def __init__(self, *, permission: Callable[[], object], scan: Callable[[str], object]):
        self._permission, self._scan = permission, scan
        self._active: Preview | None = None
        self._step = 0

    def propose(self, summary: SyntheticSummary) -> Preview:
        """Check the permission, then scan. Only then is there something to review."""
        step = self._close()
        if type(summary) is not SyntheticSummary or not _can_be_shown(summary):
            raise Denied("input")
        self._require_permission(summary, step)
        passed = _ask(self._scan, summary.text)
        self._require_current(step)
        if passed is not True:
            raise Denied("scan")
        self._active = Preview(summary, step, _digest(summary))
        return self._active

    def edit(self, text: str) -> Preview:
        """Replace the text: a new proposal, with its own scan and review."""
        if self._active is None:
            raise Denied("stale")
        return self.propose(replace(self._active.summary, text=text))

    def cancel(self) -> None:
        self._close()

    def decide(self, confirmation: Confirmation) -> SimulatedApproval:
        """Use one answer. Whatever it is, the review ends here."""
        preview = self._active
        step = self._close()
        if (preview is None or type(confirmation) is not Confirmation
                or (confirmation.preview_revision, confirmation.digest)
                != (preview.revision, preview.digest)):
            raise Denied("stale")
        if type(confirmation.answer) is not str or confirmation.answer != "yes":
            raise Denied("cancelled")
        s = preview.summary
        self._require_permission(s, step)
        return SimulatedApproval(s.text, s.source, s.project, s.destination,
                                 s.permission_revision, preview.revision, preview.digest)

    def _close(self) -> int:
        """End the review. The number is new in this process, also after an undo."""
        self._active, self._step = None, next(_revisions)
        return self._step

    def _require_current(self, step: int) -> None:
        if self._step != step:     # something closed the review while a check was running
            raise Denied("cancelled")

    def _require_permission(self, s: SyntheticSummary, step: int) -> None:
        now = _ask(self._permission)
        self._require_current(step)
        if (type(now) is not Permission or now.allowed is not True
                or (now.source, now.project, now.destination, now.revision)
                != (s.source, s.project, s.destination, s.permission_revision)):
            raise Denied("permission")


def _ask(external: Callable[..., object], *args: object) -> object:
    """An external decision. One that raises is no decision, and its message is dropped."""
    try:
        return external(*args)
    except Exception:
        return None


def _can_be_shown(s: SyntheticSummary) -> bool:
    """No hidden character: controls, direction marks, zero-width or special spaces, tabs."""
    context = (s.source, s.project, s.destination, s.permission_revision)
    return (all(type(part) is str and part.strip() for part in (s.text, *context))
            and all(part.isprintable() for part in (*context, *s.text.split("\n"))))


def _digest(s: SyntheticSummary) -> str:
    """SHA-256 of a compact JSON list in UTF-8: source, project, destination, permission, text."""
    parts = [s.source, s.project, s.destination, s.permission_revision, s.text]
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
                          .encode("utf-8")).hexdigest()
