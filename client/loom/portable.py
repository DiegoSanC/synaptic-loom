"""Offline capture engine for sources other than today's Claude Code profile.

Design: ``changes/2026-12-29-portable-client.md`` (E1 to E12) and "Portable capture boundary"
in DESIGN.md. The engine works on normalized turns and knows no native format, path or
command. **It enables no client**: this package has no reader and no executor, and no
command, setting, plugin or schedule loads this module. A real client needs R1 and R2 first.

The public seam
---------------
::

    engine = PortableCapture(cfg, sources=[Source(client, profile_id, reader, executor,
                                                  Limits(calls_per_day, input_chars))],
                             projects={resolved_root: canonical_remote}, api=ApiClient(...))
    engine.allow("codex:<profile id>", canonical_remote, since=..., account=...,
                 executor=ExecutorId(client, profile, model), include_waiting=False)
    engine.run_once()       # sweep() then process(), under one lock for each LOOM_HOME
    engine.refuse(key, canonical_remote)    # an explicit no: drops what waits
    engine.resume(key)                      # after a sign-in or a quota with no reset time
    engine.recover(key, session_id)         # puts a parked session back in the queue

The caller supplies :class:`Reader`, :class:`Executor`, ``projects`` (registered projects
only, from a registry it could read) and ``api`` (``post_entry``, as ``ApiClient``). A pass
returns a :class:`PassReport`; the same lines go to the ``log/`` of the source.

``protected`` names the projects whose listing has ``audience_protected``; ``api`` then also
needs ``audience``. Their work waits (``paused_audience``) before the model and before each
send until a person confirms the current readers for this client and profile. An engine
never confirms. Give a new listing to each engine: an old one costs one refused send.

Outcomes beyond those of the processor: ``paused_source``, ``paused_executor``,
``paused_quota``, ``paused_budget``, ``paused_audience`` and ``withheld_*`` keep the marker
and count no attempt.

A session belongs to the project it was first queued for. If its root later gives another
one, all its work waits (``withheld_project_changed``) until the root gives the first one
again; consent for both projects does not move it.

Not supported
-------------
- Resetting a checkpoint. A session with ``history_changed`` stays parked.
- Moving a session to another project, or seeing a move from before it was first queued.
- The extract of D22 and the plugins of D23: an entry is posted without ``extract`` and is
  handed to no plugin.
- ``loom status``, ``loom doctor`` and ``loom push-quarantine`` do not see ``sources/``.
- Skipping an unchanged session without reading it: each sweep reads every settled session
  of a project with consent.
- Splitting a long delta: input over the limit is parked.
"""
from __future__ import annotations

import hashlib
import json
import os
import uuid
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NoReturn, Protocol

from loom import audience, okf, processor, scan_engine, secret_scan
from loom.api_client import ServerUnreachable
from loom.config import Config
from loom.portable_store import (
    SOURCES_DIR, Checkpoint, SourceConfig, SourceStore, StateUnreadable, escape, file_lock,
    file_name, private_dir, read_object)
from loom.transcript_adapter import (
    AdapterError, Delta, Msg, render_for_summarizer, utc_timestamp)

_ROLES = ("user", "assistant")
#: What :meth:`Reader.problem` may answer. ``profile_changed`` also suspends the consents.
SOURCE_PROBLEMS = ("unsupported_version", "root_missing", "profile_changed")


# --- what a reader gives ------------------------------------------------------------------
@dataclass(frozen=True)
class Turn:
    """One turn. ``id`` and ``at`` (with a zone) come from the client, never from Loom.
    ``copied``: the client copied it from another session. Not ``completed``: the turn is
    open or half written, and it and all that follows wait."""

    id: str
    role: str
    text: str
    at: datetime
    copied: bool = False
    completed: bool = True


@dataclass(frozen=True)
class Record:
    """Something in the session that is not a turn, as a compaction. Ignored."""

    kind: str


@dataclass(frozen=True)
class Session:
    """``roots``: resolved project directories. ``account``: an opaque mark of the account
    signed in to the profile NOW. ``idle_since``: the last change. ``summarizer``: it ran
    with ``LOOM_SUMMARIZER=1``. ``own_directory``: it ran in ``LOOM_HOME``."""

    id: str
    roots: tuple[str, ...]
    account: str
    idle_since: datetime
    summarizer: bool = False
    own_directory: bool = False


class Reader(Protocol):
    def problem(self) -> str | None:
        """Why this profile cannot be read (:data:`SOURCE_PROBLEMS`), or ``None``."""

    def sessions(self) -> Iterable[Session]: ...

    def read(self, session_id: str) -> Sequence[Turn | Record] | None:
        """All the records in order, or ``None`` when the session is gone. Raises
        ``AdapterError``, whose message must hold no session text, for a wrong shape."""


# --- executors ----------------------------------------------------------------------------
@dataclass(frozen=True)
class ExecutorId:
    client: str
    profile: str
    model: str


class ExecutorError(Exception):
    """``kind``: ``absent``, ``auth``, ``quota`` (with ``reset_at`` when known), ``failed``."""

    KINDS = ("absent", "auth", "quota", "failed")

    def __init__(self, kind: str, reset_at: datetime | None = None):
        if kind not in self.KINDS:
            raise ValueError(f"unknown executor error: {kind!r}")
        super().__init__(kind)
        self.kind, self.reset_at = kind, reset_at


class Executor(Protocol):
    identity: ExecutorId

    def available(self) -> bool:
        """A local check that makes no model call."""

    def run(self, prompt: str, text: str, model: str) -> str: ...


# --- configuration ------------------------------------------------------------------------
@dataclass(frozen=True)
class Limits:
    """Both are required: there is no approved default. ``input_chars`` bounds the redacted
    text of one call, without the fixed prompt."""

    calls_per_day: int
    input_chars: int

    def __post_init__(self) -> None:
        for value in (self.calls_per_day, self.input_chars):
            if type(value) is not int or value < 1:
                raise ValueError("a limit must be a positive integer")


@dataclass(frozen=True)
class Source:
    """One client plus one profile. ``profile_id`` is opaque and stable: not a path, an
    account or a machine name."""

    client: str
    profile_id: str
    reader: Reader
    executor: Executor
    limits: Limits

    def __post_init__(self) -> None:
        if (not audience.CLIENT_RE.fullmatch(self.client)
                or not audience.PROFILE_RE.fullmatch(self.profile_id)):
            raise ValueError("a source needs a plain client name and profile id")

    @property
    def key(self) -> str:
        return f"{self.client}:{self.profile_id}"


@dataclass
class PassReport:
    outcomes: list[processor.MarkerOutcome] = field(default_factory=list)
    queued: int = 0
    lock_held: bool = False
    paused: str | None = None


class Busy(Exception):
    """A pass is running: try again when it ends."""


class _Stop(Exception):
    """The end of one marker in this pass. ``fate``: ``keep`` (no attempt counted), ``drop``,
    ``park`` (at once) or ``attempt`` (parked after three)."""

    def __init__(self, fate: str, action: str, detail: str = ""):
        super().__init__(action)
        self.fate, self.action, self.detail = fate, action, detail


class PortableCapture:
    """The engine. It keeps nothing in memory between passes."""

    def __init__(self, cfg: Config, *, sources: Sequence[Source], projects: Mapping[str, str],
                 api, protected: Collection[str] = (),
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.cfg, self.api, self.clock = cfg, api, clock
        self.protected = frozenset(protected)
        self.projects = dict(projects)
        self.sources = {source.key: source for source in sources}
        if len(self.sources) != len(sources):
            raise ValueError("two sources have the same client and profile id")
        self.root = cfg.loom_home / SOURCES_DIR
        self.executors_path = self.root / "executors.json"

    # --- passes ---------------------------------------------------------------------------
    def sweep(self) -> PassReport:
        """Queue the settled sessions that have something new. No model call, no request."""
        return self._pass(sweep=True)

    def process(self) -> PassReport:
        """Summarize and deliver what is in the queues."""
        return self._pass(process=True)

    def run_once(self) -> PassReport:
        return self._pass(sweep=True, process=True)

    def _pass(self, *, sweep: bool = False, process: bool = False) -> PassReport:
        report = PassReport()
        private_dir(self.root)
        with file_lock(self.root / "lock", wait=False) as held:
            if not held:
                report.lock_held = True
                return report
            passes = [_SourcePass(self, source, report) for source in self.sources.values()]
            # The person's "no" needs neither the scanner nor the client.
            passes = [p for p in passes if p.guarded(p.open)]
            report.paused = processor.scanner_pause_reason(self.cfg)
            if report.paused is not None:
                for p in passes:
                    p.record(p.source.key, processor.PAUSED_NO_SCANNER, report.paused)
                return report
            passes = [p for p in passes if p.guarded(p.look)]
            if sweep:
                for p in passes:
                    p.guarded(p.sweep)
            if process:
                for p in passes:
                    p.guarded(p.process)
        return report

    # --- the person's commands ------------------------------------------------------------
    def allow(self, key: str, project: str, *, since: datetime, account: str,
              executor: ExecutorId, include_waiting: bool = False) -> None:
        """Consent for one project of one source, with one account and one executor. Turns
        before ``since`` are never captured, except those that wait in the queue from an
        earlier consent when ``include_waiting``."""
        if since.tzinfo is None:
            raise ValueError("since needs a time zone")

        def change(previous: dict) -> dict:
            # Refusal ends the previous capture period, even for parked work or
            # when no sweep ran while disabled. Nothing waited under consent in that interval.
            resume_waiting = include_waiting and previous.get("state") != "disabled"
            return {"id": uuid.uuid4().hex, "state": "enabled", "since": _iso(since),
                    "account": account, "executor": asdict(executor),
                    "include_waiting": resume_waiting,
                    # Turns that an earlier answer left out stay out.
                    "floor": previous.get("floor") if resume_waiting else _iso(since)}

        self._store(key).edit_consent(project, change)

    def refuse(self, key: str, project: str) -> None:
        """An explicit no. Prepared text goes now, and the markers go in the next pass."""
        store = self._store(key)
        store.edit_consent(project, lambda _previous: {
            "id": uuid.uuid4().hex, "state": "disabled", "floor": _iso(self.clock())})
        store.discard_prepared_of(project)

    def pending_delivery(self, key: str, session_id: str) -> str | None:
        """Get the content hash requiring a receipt check, without the summary."""
        with self._exclusive():
            store = self._store(key)
            store.open()
            return (store.prepared(file_name(session_id)) or {}).get("receipt")

    def resolve_delivery(self, key: str, session_id: str, content_hash: str, *,
                         received: bool) -> bool:
        """Record a verified receipt or verified absence. No network or model call.

        A positive confirmation settles the original range. A negative one leaves
        the old checkpoint; the next pass selects turns under the current grant.
        Stale or repeated confirmations have no effect.
        """
        if not content_hash or type(received) is not bool:
            raise ValueError("the exact receipt and a boolean outcome are required")
        with self._exclusive():
            store = self._store(key)
            store.open()
            name = file_name(session_id)
            waiting = store.prepared(name)
            if not waiting or waiting.get("receipt") != content_hash:
                return False
            if store.project(name) != waiting["project"]:
                return False
            if received:
                store.settle(name, waiting["checkpoint"])
            else:
                store.discard_prepared(name)
            return True

    def resume(self, key: str) -> None:
        """End the quota or sign-in pause of the executor of this source."""
        with self._exclusive():
            pauses = self.executor_pauses()
            if pauses.pop(_executor_key(self.sources[key].executor), None) is not None:
                processor._atomic_write_json(self.executors_path, pauses)

    def recover(self, key: str, session_id: str) -> bool:
        """Queue a parked session again with no attempts. Its checkpoint does not change."""
        store = self._store(key)
        name = file_name(session_id)
        with self._exclusive():
            store.open()
            marker = read_object(store.path("failed", name), "failed")
            if marker is None:
                return False
            for left in ("attempts", "adapter_error", "pipeline_error"):
                marker.pop(left, None)
            processor._atomic_write_json(store.path("queue", name), marker)
            store.path("failed", name).unlink()
            return True

    # --- shared with a pass ---------------------------------------------------------------
    def executor_pauses(self) -> dict:
        return read_object(self.executors_path, "executors") or {}

    def source_config(self, source: Source) -> SourceConfig:
        return SourceConfig.of(self.cfg, self.root / f"{source.client}-{source.profile_id}",
                               source.executor.identity.model)

    def _store(self, key: str) -> SourceStore:
        return SourceStore(self.source_config(self.sources[key]))

    @contextmanager
    def _exclusive(self) -> Iterator[None]:
        """The pass lock for a command: :class:`Busy` instead of a wait for model calls."""
        private_dir(self.root)
        with file_lock(self.root / "lock", wait=False) as held:
            if not held:
                raise Busy("a capture pass is running")
            yield


class _SourcePass:
    """One source in one pass, under the lock."""

    def __init__(self, engine: PortableCapture, source: Source, report: PassReport):
        self.engine, self.source, self.report = engine, source, report
        self.cfg = engine.source_config(source)
        self.store = SourceStore(self.cfg)
        self.sessions: dict[str, Session] = {}
        self.repeated: set[str] = set()
        self.accounts: set[str] = set()
        self.executor_absent = False
        self.protected = set(engine.protected)
        self.opened = False

    def record(self, who: str, action: str, detail: str = "") -> None:
        if self.opened:
            processor._record(self.report, self.cfg, who, action, detail)
        else:       # the directory is not safe to write a log in
            self.report.outcomes.append(processor.MarkerOutcome(who, action, detail))

    def guarded(self, step: Callable[[], bool | None]) -> bool:
        """Run a step of this source. What fails in it stops this source only."""
        try:
            return step() is not False
        except StateUnreadable as exc:
            self.record(self.source.key, "error", str(exc))
        except Exception as exc:  # noqa: BLE001 — isolate the source, not the pass.
            self.record(self.source.key, "error", processor._pipeline_detail(exc))
        return False

    # --- before any session ---------------------------------------------------------------
    def open(self) -> None:
        self.store.open()
        self.opened = True
        refused = {project for project, consent in self.store.consents().items()
                   if consent.get("state") == "disabled"}
        for project in refused:
            self.store.discard_prepared_of(project)
        for path, marker in self.store.markers():
            if marker is not None and marker["project"] in refused:
                self.store.remove_marker(path.name)
                self.record(self._identity(marker["session"]), "dropped_not_enabled")

    def look(self) -> bool:
        """List the sessions and compare every consent with the source as it is now."""
        problem = self.source.reader.problem()
        if problem is not None:
            if problem not in SOURCE_PROBLEMS:
                raise ValueError("unknown source problem")
            if problem == "profile_changed":
                for project, consent in self.store.consents().items():
                    self.store.suspend(project, consent.get("id"), problem)
            self.record(self.source.key, *self._paused(problem))
            return False
        listed = list(self.source.reader.sessions())
        count = Counter(session.id for session in listed)
        self.sessions = {session.id: session for session in listed}
        self.repeated = {session_id for session_id, times in count.items() if times > 1}
        self.accounts = {session.account for session in listed}
        # All of them now, also those with nothing to do: a change that is undone before
        # the next session of a project would otherwise pass unseen.
        for project in self.store.consents():
            try:
                self._consent(project)
            except _Stop as stop:
                if stop.fate == "keep":
                    self.record(self.source.key, stop.action, stop.detail)
        return True

    # --- gates ----------------------------------------------------------------------------
    def _paused(self, reason: str) -> tuple[str, str]:
        return "paused_source", f"source={self.source.key} reason={reason}"

    def _consent(self, project: str, expected_id: str | None = None) -> dict:
        """The valid consent, read again each time: the person can answer during a pass."""
        consent = self.store.consents().get(project)
        if consent is None:
            raise _Stop("keep", *self._paused("no_consent"))
        if consent.get("state") == "disabled":
            raise _Stop("drop", "dropped_not_enabled")
        try:
            consented = ExecutorId(**consent["executor"])
            account, consent_id = consent["account"], consent["id"]
            consent = {**consent, "since": datetime.fromisoformat(consent["since"])}
        except (KeyError, TypeError, ValueError):
            raise StateUnreadable("consents file unreadable") from None
        if expected_id is not None and consent_id != expected_id:
            # Even a new yes may have a later cutoff. Reselect turns next pass.
            raise _Stop("keep", *self._paused("consent_changed"))
        reason = self.store.suspension(project, consent_id)
        if reason is None:
            if self.accounts - {account}:
                reason = "profile_changed"
            elif consented != self.source.executor.identity:
                reason = "executor_not_consented"
            if reason is not None:
                self.store.suspend(project, consent_id, reason)
        if reason is not None:
            raise _Stop("keep", *self._paused(reason))
        return consent

    def _project(self, session: Session) -> str:
        """The one registered project of a session that is not Loom's own."""
        home = os.path.realpath(self.cfg.loom_home)
        if session.summarizer or session.own_directory or any(
                os.path.commonpath([home, os.path.realpath(root)]) == home
                for root in session.roots):
            raise _Stop("keep", "withheld_own_session")
        if len(session.roots) != 1:
            raise _Stop("keep", "withheld_ambiguous_project", f"roots={len(session.roots)}")
        project = self.engine.projects.get(session.roots[0])
        if project is None:
            raise _Stop("keep", "withheld_not_registered")
        return project

    def _bound(self, *projects: str | None) -> str:
        """The one project that all of ``projects`` name, or the work waits as it is."""
        named = set(projects) - {None}
        if len(named) != 1:
            raise _Stop("keep", "withheld_project_changed")
        return named.pop()

    def _since(self, marker: dict, consent: dict) -> datetime:
        """Where capture starts for this marker, which can be older than the consent."""
        since = consent["since"]
        if marker["consent"] == consent["id"] or not consent.get("include_waiting"):
            return since
        starts = [marker["since"], consent.get("floor") or marker["since"]]
        return min(since, max(datetime.fromisoformat(start) for start in starts))

    # --- reading --------------------------------------------------------------------------
    def _identity(self, session_id: str) -> str:
        return f"{self.source.key}:{escape(session_id)}"

    def _finished(self, session_id: str) -> list[Turn] | None:
        """The turns before the first open one, checked; ``None`` when the input is gone."""
        try:
            if session_id in self.repeated:
                raise AdapterError("session id is not unique")
            records = self.source.reader.read(session_id)
            return None if records is None else _checked(records)
        except (AdapterError, UnicodeDecodeError, OSError, RecursionError) as exc:
            raise _Stop("attempt", "kept_adapter_error",
                        processor._adapter_detail(exc)) from None

    # --- sweep ----------------------------------------------------------------------------
    def sweep(self) -> None:
        for session in self.sessions.values():
            try:
                self._queue_if_new(session)
            except _Stop as stop:
                if stop.action in ("withheld_ambiguous_project", "withheld_project_changed"):
                    self.record(self._identity(session.id), stop.action, stop.detail)
            except StateUnreadable as exc:
                self.record(self._identity(session.id), "error", str(exc))
            except Exception as exc:  # noqa: BLE001 — isolate the session.
                self.record(self.source.key, "error", processor._pipeline_detail(exc))

    def _queue_if_new(self, session: Session) -> None:
        now = self.engine.clock()
        if now - session.idle_since < timedelta(seconds=self.cfg.sweep_settle_s):
            return
        project = self._project(session)
        consent = self._consent(project)
        name = file_name(session.id)
        if self.store.is_known(name):
            return
        if session.id in self.repeated:     # which of the two would be gated?
            self.record(self._identity(session.id), "error", "session id is not unique")
            return
        owner = self.store.project(name)
        self._bound(owner, project)
        try:
            turns = self._finished(session.id)
        except _Stop:
            pass                            # queued, so that its attempts are counted
        else:
            if turns is None:
                return
            done = self.store.checkpoint(name) or _checkpoint([])
            if _covers(done, turns) and not _capturable(turns[done.turns:], consent["since"]):
                return
        if owner is None:       # before the marker: no work is ever without its project
            self.store.bind(name, project)
        processor._atomic_write_json(self.store.path("queue", name), {
            "session": session.id, "project": project, "consent": consent["id"],
            "since": _iso(consent["since"]), "marked_at": _iso(now)})
        self.report.queued += 1

    # --- process --------------------------------------------------------------------------
    def process(self) -> None:
        for path, marker in self.store.markers():
            try:
                self._process_marker(path, marker)
            except Exception as exc:  # noqa: BLE001 — it stays in the queue, the rest go on.
                self.record(self.source.key, "error", processor._pipeline_detail(exc))

    def _process_marker(self, path: Path, marker: dict | None) -> None:
        if marker is None:
            processor._park_marker(self.cfg, path)
            self.record(self.source.key, "failed_parked", "marker unreadable")
            return
        who = self._identity(marker["session"])
        try:
            self._capture(path, marker, who)
        except _Stop as stop:
            self._end(path, marker, who, stop)
        except StateUnreadable as exc:
            self.record(who, "error", str(exc))
        except Exception as exc:  # noqa: BLE001 — bounded by the attempts of the marker.
            self._end(path, marker, who, _Stop("attempt", "kept_pipeline_error",
                                               processor._pipeline_detail(exc)))

    def _end(self, path: Path, marker: dict, who: str, stop: _Stop) -> None:
        if stop.fate == "attempt":
            kind = "adapter" if stop.action == "kept_adapter_error" else "pipeline"
            marker[f"{kind}_error"] = stop.detail
            processor._bound_attempts(self.cfg, self.report, marker, path, who,
                                      stop.action, stop.detail)
            return
        if stop.fate == "park":
            processor._write_marker(path, {**marker, "pipeline_error": stop.detail})
            processor._park_marker(self.cfg, path)
        elif stop.fate == "drop":
            self.store.forget_text(path.name)
            self.store.remove_marker(path.name)
        self.record(who, stop.action, stop.detail)

    def _capture(self, path: Path, marker: dict, who: str) -> None:
        name = path.name
        # Before the input: an absent consent keeps all.
        consent = self._consent(marker["project"])
        session = self.sessions.get(marker["session"])
        if session is None:
            raise _Stop("park", "failed_parked", "input_absent")
        prepared = self.store.prepared(name)
        project = self._bound(self.store.project(name), marker["project"], self._project(session),
                              prepared["project"] if prepared else None)
        since = self._since(marker, consent)
        turns = self._finished(session.id)
        if turns is None:
            raise _Stop("park", "failed_parked", "input_absent")
        done = self.store.checkpoint(name) or _checkpoint([])
        if not _covers(done, turns):
            raise _Stop("park", "failed_parked", "history_changed")

        # A delivery that an earlier pass prepared goes first and unchanged, also when the
        # session grew: the server may already have it, and knows it by its hash only.
        replayed = False
        if prepared is not None:
            target = prepared["checkpoint"]
            if target.turns <= done.turns:
                self.store.discard_prepared(name)
            elif not _covers(target, turns):
                raise _Stop("park", "failed_parked", "history_changed")
            elif "receipt" in prepared or prepared["first_at"] < since:
                # The original POST may have succeeded. Rebuilding the overlapping
                # suffix would change its hash and silently publish it twice.
                if _capturable(turns[done.turns:target.turns], since):
                    if "receipt" not in prepared:
                        self.store.hold_receipt(name, prepared)
                    raise _Stop("keep", "paused_delivery", "confirm_receipt")
                self.store.discard_prepared(name)
            else:
                self._deliver(name, who, project, prepared, consent["id"])
                done, replayed = target, True

        new = turns[done.turns:]
        captured = _capturable(new, since)
        text = render_for_summarizer(Delta(
            [Msg(t.role, t.text, t.id, t.at) for t in captured], 0, None, 0))
        if not text:
            if new:
                self.store.settle(name, _checkpoint(turns))
            self.store.remove_marker(name)
            if not replayed:
                early = not captured and any(not t.copied for t in new)
                self.record(who, "dropped_before_enable" if early else "dropped_empty_delta")
            return

        summary = self._summarize(path, marker, who, project, text, consent["id"])
        if summary is None:
            return
        self._consent(project, consent["id"])
        if summary.strip() == processor.NO_ENTRY:
            self.store.settle(name, _checkpoint(turns))
            self.store.remove_marker(name)
            self.record(who, "no_entry")
            return
        prepared = self._prepare(who, project, turns, captured, text, summary)
        # Stored or not sent: an entry that a retry cannot repeat could be posted twice.
        self.store.prepare(name, prepared)
        self._deliver(name, who, project, prepared, consent["id"])
        self.store.remove_marker(name)

    def _summarize(self, path: Path, marker: dict, who: str, project: str,
                   text: str, consent_id: str) -> str | None:
        """The summary; ``None`` when the redaction failed and already counted an attempt."""
        self._check_executor()
        self._audience(project)
        prompt = self.cfg.read_prompt()
        safe = processor._redact_for_summarizer(self.cfg, self.report, marker, path, who,
                                                text, None)
        if safe is None:
            return None
        limit = self.source.limits.input_chars
        if len(safe) > limit:
            raise _Stop("park", "failed_parked",
                        f"input_too_large chars={len(safe)} limit={limit}")
        self._consent(project, consent_id)
        self.store.count_call(self._today())
        try:
            summary = self.source.executor.run(prompt, safe,
                                               self.source.executor.identity.model)
        except ExecutorError as exc:
            self._pause_executor(exc)
            raise _Stop("attempt", "kept_summarizer_failed", exc.kind) from None
        except Exception as exc:  # noqa: BLE001 — the type only: its text can quote input.
            raise _Stop("attempt", "kept_summarizer_failed", type(exc).__name__) from None
        if not isinstance(summary, str) or not summary.strip() or not _is_utf8(summary):
            raise _Stop("attempt", "kept_summarizer_failed", "invalid summary")
        return summary

    def _prepare(self, who: str, project: str, turns: list[Turn], captured: list[Turn],
                 text: str, summary: str) -> dict:
        """The delivery, built as step 7 of the processor builds it (DESIGN.md §4.2)."""
        first = turns.index(captured[0])
        covered_from = f"{who}:turn:{escape(turns[first - 1].id)}" if first else f"{who}:start"
        covered_to = f"{who}:turn:{escape(captured[-1].id)}"
        version, model = self.cfg.prompt_version, self.cfg.model
        items = processor.split_items(summary.strip(), version)
        item_types = sorted({item.item_type for item in items})
        payload = {
            "project_remote": project,
            "session_id": who,
            "covered_from": covered_from,
            "covered_to": covered_to,
            "content_md": okf.wrap_entry(
                summary, canonical_remote=project, session_id=who, covered_from=covered_from,
                covered_to=covered_to, model=model, prompt_version=version,
                item_types=item_types),
            "content_hash": processor.compute_content_hash(covered_from, covered_to, version,
                                                           model, text),
            "model": model,
            "prompt_version": version,
            "item_types": item_types,
            "occurred_at": utc_timestamp(captured[-1].at.astimezone(timezone.utc)),
        }
        posted_items = processor.postable_items(items)
        if posted_items is not None:
            payload["items"] = posted_items
        return {"project": project, "payload": payload,
                "first_at": min(turn.at for turn in captured),
                "label_fallbacks": sum(not item.labelled for item in items),
                "checkpoint": _checkpoint(turns)}

    def _deliver(self, name: str, who: str, project: str, prepared: dict,
                 consent_id: str) -> None:
        """Scan and post. Returns when the delivery is settled, and stops the marker if not."""
        payload = prepared["payload"]
        try:
            findings = scan_engine.scan(payload["content_md"], self.cfg)
        except Exception as exc:  # noqa: BLE001 — fail-closed (I4).
            findings = [secret_scan.Finding(kind="scan_error", redacted=type(exc).__name__)]
        self._consent(project, consent_id)
        if findings:
            processor._quarantine(self.cfg, {"session_id": Path(name).stem}, project, payload,
                                  findings)
            action, detail = "quarantined", f"{len(findings)} finding(s)"
        else:
            action, detail = self._post(project, payload, consent_id), ""
        self.store.settle(name, prepared["checkpoint"])
        processor._log_label_fallbacks(self.cfg, who, prepared["label_fallbacks"])
        self.record(who, action, detail)

    def _audience(self, project: str) -> dict | None:
        """The entry's ``audience`` field, ``None`` for an open project. Stops the marker
        when this client and profile have no confirmation of the current readers."""
        if project not in self.protected:
            return None
        who = (self.source.client, self.source.profile_id)
        if who == (audience.CLAUDE_CLIENT, audience.CLAUDE_PROFILE):
            # Its confirmation is for the scheduled capture and grants nothing here.
            self._pause_audience(project, "reserved_identity")
        try:
            found = audience.fetch(self.engine.api, project, *who)
        except ServerUnreachable:
            raise _Stop("keep", "kept_network_error", "server unreachable") from None
        except audience.AudienceRefused as exc:
            self._refused(exc.status)
        except audience.AudienceUnreadable as exc:
            raise _Stop("keep", "error", str(exc)) from None
        if not found.protected:
            return None
        if not found.confirmed:
            self._pause_audience(project, audience.NOT_CONFIRMED)
        return audience.entry_field(*who, found.revision)

    def _pause_audience(self, project: str, reason: str) -> NoReturn:
        raise _Stop("keep", audience.PAUSED, audience.paused_detail(
            project, self.source.client, self.source.profile_id, reason))

    def _post(self, project: str, payload: dict, consent_id: str) -> str:
        confirmed = self._audience(project)
        # A local refusal during the lookup also wins when the project is now open.
        self._consent(project, consent_id)
        if confirmed is not None:
            payload = {**payload, "audience": confirmed}
        try:
            status = self.engine.api.post_entry(payload).status_code
        except ServerUnreachable:
            raise _Stop("keep", "kept_network_error", "server unreachable") from None
        if status in (201, 409):
            return "posted" if status == 201 else "duplicate"
        if status == audience.CONFIRMATION_REQUIRED:
            self.protected.add(project)     # the rest of this pass asks before the model
            self._pause_audience(project, audience.REFUSED)
        self._refused(status)

    def _refused(self, status: int) -> NoReturn:
        if status in (401, 403):
            raise _Stop("keep", "kept_auth_rejected", str(status))
        if status == 404:
            raise _Stop("keep", "kept_registry_error", "404 project_not_found")
        if status >= 500:
            raise _Stop("keep", "kept_network_error", str(status))
        raise _Stop("keep", "error", f"unexpected status {status}")

    # --- executor and cost ----------------------------------------------------------------
    def _today(self) -> str:
        return self.engine.clock().astimezone(timezone.utc).date().isoformat()

    def _check_executor(self) -> None:
        """Every reason to make no call, without making one."""
        pause = self.engine.executor_pauses().get(_executor_key(self.source.executor))
        if pause is not None:
            reset = pause.get("reset_at")
            if (pause.get("reason") != "quota" or reset is None
                    or self.engine.clock() < datetime.fromisoformat(reset)):
                self._stop_paused(pause.get("reason"), reset)
        _day, calls = self.store.calls(self._today())
        limit = self.source.limits.calls_per_day
        if calls >= limit:
            raise _Stop("keep", "paused_budget", f"calls={calls} limit={limit}")
        if self.executor_absent or not self.source.executor.available():
            self._stop_paused("absent", None)

    def _pause_executor(self, error: ExecutorError) -> None:
        """Quota and sign-in pause the executor for every source that uses it."""
        if error.kind == "failed":
            return
        reset = error.reset_at
        if reset is not None and (reset.tzinfo is None or reset <= self.engine.clock()):
            reset = None        # it says nothing about when quota is back
        if error.kind == "absent":
            self.executor_absent = True
        else:
            pauses = self.engine.executor_pauses()
            pauses[_executor_key(self.source.executor)] = {
                "reason": error.kind, "reset_at": _iso(reset) if reset else None}
            processor._atomic_write_json(self.engine.executors_path, pauses)
        self._stop_paused(error.kind, _iso(reset) if reset else None)

    def _stop_paused(self, reason: str | None, reset: str | None) -> None:
        source = f"source={self.source.key}"
        if reason != "quota":
            raise _Stop("keep", "paused_executor", f"{source} reason={reason}")
        known = utc_timestamp(datetime.fromisoformat(reset)) if reset else "unknown"
        raise _Stop("keep", "paused_quota", f"{source} reset={known}")


# --- turns --------------------------------------------------------------------------------
def _checked(records: Iterable[object]) -> list[Turn]:
    """The finished turns. The message of an error has a position and never a value."""
    turns: list[Turn] = []
    ids: set[str] = set()
    for position, record in enumerate(records, 1):
        if isinstance(record, Record):
            continue
        if not isinstance(record, Turn):
            raise AdapterError(f"record {position} is not a turn")
        if not record.completed:
            break
        if not isinstance(record.id, str) or not record.id or not _is_utf8(record.id):
            raise AdapterError(f"record {position} has no turn id")
        if record.id in ids:
            raise AdapterError(f"record {position} repeats a turn id")
        if not isinstance(record.at, datetime) or record.at.tzinfo is None:
            raise AdapterError(f"record {position} has no time with a zone")
        if record.role not in _ROLES:
            raise AdapterError(f"record {position} has an unknown role")
        if not isinstance(record.text, str) or not _is_utf8(record.text):
            raise AdapterError(f"record {position} has no valid text")
        ids.add(record.id)
        turns.append(record)
    return turns


def _capturable(turns: Iterable[Turn], since: datetime) -> list[Turn]:
    return [turn for turn in turns if not turn.copied and turn.at >= since]


def _checkpoint(turns: Sequence[Turn]) -> Checkpoint:
    canonical = json.dumps([[t.id, t.role, _iso(t.at), t.text, bool(t.copied)] for t in turns],
                           separators=(",", ":"))
    return Checkpoint(len(turns), turns[-1].id if turns else None,
                      hashlib.sha256(canonical.encode("ascii")).hexdigest())


def _covers(checkpoint: Checkpoint, turns: Sequence[Turn]) -> bool:
    """Whether the settled turns are still there, unchanged, at the start of ``turns``."""
    return (len(turns) >= checkpoint.turns
            and _checkpoint(turns[:checkpoint.turns]) == checkpoint)


def _executor_key(executor: Executor) -> str:
    return f"{escape(executor.identity.client)}:{escape(executor.identity.profile)}"


def _iso(at: datetime) -> str:
    return at.astimezone(timezone.utc).isoformat()


def _is_utf8(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True
