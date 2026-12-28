"""SIMULATION, tests only: which sessions a future capture adapter may take.

Loom captures Claude Code sessions only (DESIGN.md §4), and nothing here changes that. No
product code imports this file, and it reads and writes no file. ``Session`` is invented: it
is NOT the format of Codex, of Antigravity or of any other client, and says nothing about one.

``SCENARIOS`` holds the expected answers, written by hand. ``Eligibility`` is one small model
that meets them. ``BROKEN`` holds models with one rule removed: each must fail the scenario
that exists for that rule, or the scenarios prove nothing. To test a real adapter one day, give
``failures`` a factory of an object with the same ``offer``.

The rules are a proposal for that adapter, not a decision of DESIGN.md.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

import pytest

from loom import sweep
from loom.config import Config

A, B = "example.test/org/a", "example.test/org/b"


@dataclass(frozen=True)
class Session:
    client: str
    id: str
    roots: tuple[str, ...]                      # the project of each root it worked in
    turns: tuple[tuple[int, str], ...] | None   # (time, text); None: the input is not there


class Eligibility:
    """``consent`` maps (client, project) to the time of the person's yes."""

    def __init__(self, consent: dict[tuple[str, str], int]):
        self.consent = consent
        self.seen: dict[object, tuple] = {}

    def key(self, s: Session):
        return s.client, s.id

    def since(self, s: Session, project: str) -> int | None:
        return self.consent.get((s.client, project))

    def project(self, s: Session) -> str | None:
        return s.roots[0] if len(set(s.roots)) == 1 else None

    def unread(self, s: Session, seen: tuple) -> tuple | None:
        return s.turns[len(seen):] if s.turns[:len(seen)] == seen else None

    def after(self, turns: tuple, since: int) -> tuple:
        return tuple(t for t in turns if t[0] >= since)

    def offer(self, s: Session) -> tuple[str, tuple[str, ...]]:
        """The answer, and the text of the turns that may be captured. Only ``eligible``
        gives text, and only it and ``nothing_new`` move the pointer."""
        if s.turns is None:
            return "no_input", ()
        project = self.project(s)
        if project is None:
            return "ambiguous_root", ()
        since = self.since(s, project)
        if since is None:
            return "no_consent", ()
        new = self.unread(s, self.seen.get(self.key(s), ()))
        if new is None:
            return "history_changed", ()
        self.seen[self.key(s)] = s.turns
        texts = tuple(text for _, text in self.after(new, since))
        return ("eligible", texts) if texts else ("nothing_new", ())


def session(client="codex", id="s1", roots=(A,), turns=((10, "one"),)) -> Session:
    return Session(client, id, roots, turns)


ONE, TWO = (10, "one"), (20, "two")
CODEX_A = {("codex", A): 0}
# name: (consent, [(session offered, expected answer), ...] in order)
SCENARIOS = {
    "no consent at all": ({}, [
        (session(client="claude"), ("no_consent", ())),
        (session(client="codex"), ("no_consent", ())),
        (session(client="antigravity"), ("no_consent", ()))]),
    "consent for one client is not consent for another": ({("claude", A): 0}, [
        (session(client="codex"), ("no_consent", ())),
        (session(client="antigravity"), ("no_consent", ())),
        (session(client="claude"), ("eligible", ("one",)))]),
    "consent for one project is not consent for another": (CODEX_A, [
        (session(roots=(B,)), ("no_consent", ()))]),
    "turns before the consent stay out": ({("codex", A): 15}, [
        (session(turns=(ONE,)), ("nothing_new", ())),
        (session(turns=(ONE, TWO)), ("eligible", ("two",)))]),
    "the same id in two clients is two sessions": ({("codex", A): 0, ("antigravity", A): 0}, [
        (session(client="codex", turns=(ONE,)), ("eligible", ("one",))),
        (session(client="antigravity", turns=(ONE,)), ("eligible", ("one",))),
        (session(client="codex", turns=(ONE,)), ("nothing_new", ()))]),
    "a replay gives nothing": (CODEX_A, [
        (session(), ("eligible", ("one",))),
        (session(), ("nothing_new", ()))]),
    "a resume gives only the new turns": (CODEX_A, [
        (session(turns=(ONE,)), ("eligible", ("one",))),
        (session(turns=(ONE, TWO)), ("eligible", ("two",)))]),
    "a rewritten or shortened history is withheld": (CODEX_A, [
        (session(turns=(ONE, TWO)), ("eligible", ("one", "two"))),
        (session(turns=((10, "other"), TWO, (30, "three"))), ("history_changed", ())),
        (session(turns=(ONE,)), ("history_changed", ())),
        (session(turns=(ONE, TWO, (30, "three"))), ("eligible", ("three",)))]),
    "absent input is not an empty session": (CODEX_A, [
        (session(turns=None), ("no_input", ())),
        (session(turns=()), ("nothing_new", ())),
        (session(turns=(ONE,)), ("eligible", ("one",))),
        (session(turns=None), ("no_input", ())),
        (session(turns=(ONE, TWO)), ("eligible", ("two",)))]),
    "two projects or none are ambiguous": ({("codex", A): 0, ("codex", B): 0}, [
        (session(roots=(A, B)), ("ambiguous_root", ())),
        (session(roots=()), ("ambiguous_root", ())),
        (session(roots=(A, A)), ("eligible", ("one",)))]),
}


def failures(factory) -> list[str]:
    """The scenarios that ``factory(consent)`` does not meet."""
    failed = []
    for name, (consent, steps) in SCENARIOS.items():
        model = factory(dict(consent))
        if any(model.offer(offered) != expected for offered, expected in steps):
            failed.append(name)
    return failed


def test_the_model_meets_every_scenario():
    assert failures(Eligibility) == []


class SharedConsent(Eligibility):
    def since(self, s, project):
        return min((t for (_, p), t in self.consent.items() if p == project), default=None)


class ConsentForEveryProject(Eligibility):
    def since(self, s, project):
        return min((t for (c, _), t in self.consent.items() if c == s.client), default=None)


class IdWithoutClient(Eligibility):
    def key(self, s):
        return s.id


class FirstRoot(Eligibility):
    def project(self, s):
        return s.roots[0] if s.roots else None


class ReadsAllAgain(Eligibility):
    def unread(self, s, seen):
        return s.turns


class CountsTurnsOnly(Eligibility):
    def unread(self, s, seen):
        return s.turns[len(seen):]


class TakesOldTurns(Eligibility):
    def after(self, turns, since):
        return turns


class AbsentIsEmpty(Eligibility):
    def offer(self, s):
        return super().offer(Session(s.client, s.id, s.roots, s.turns or ()))


BROKEN = {
    SharedConsent: "consent for one client is not consent for another",
    ConsentForEveryProject: "consent for one project is not consent for another",
    IdWithoutClient: "the same id in two clients is two sessions",
    FirstRoot: "two projects or none are ambiguous",
    ReadsAllAgain: "a replay gives nothing",
    CountsTurnsOnly: "a rewritten or shortened history is withheld",
    TakesOldTurns: "turns before the consent stay out",
    AbsentIsEmpty: "absent input is not an empty session",
}


@pytest.mark.parametrize("broken", BROKEN, ids=lambda c: c.__name__)
def test_a_model_without_one_rule_fails_its_scenario(broken):
    assert BROKEN[broken] in failures(broken)


def test_todays_queue_cannot_hold_the_same_id_twice(tmp_path):
    """Why the id alone is not a key. The real sweep names a marker after the session id, so
    of two files with one id it queues one. That is right for one client, not for several."""
    root = tmp_path / "transcripts"
    cfg = Config(loom_home=tmp_path / "loom", server_url="http://127.0.0.1:9", token="t",
                 sweep_transcripts_root=root, sweep_settle_s=0)
    cfg.ensure_dirs()
    for source in ("one", "two"):
        path = root / source / "same-id.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"type": "user", "uuid": source, "cwd": str(tmp_path),
                                    "message": {"role": "user", "content": source}}) + "\n",
                        encoding="utf-8")

    report = sweep.run_sweep(cfg, {})

    assert (report.scanned, report.enqueued) == (2, 1)
    assert [p.name for p in cfg.queue_dir.iterdir()] == ["same-id.json"]
