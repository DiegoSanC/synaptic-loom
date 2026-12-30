"""The offline confirmation exercise (docs/qualification/summary-options.md).

    PYTHONPATH="$PWD/client:$PWD" python -m pytest tools/qualification/test_confirmation.py

These tests are outside ``testpaths``: the regression suite does not collect them. Every summary
is synthetic. The permission, the scan and the answer are injected: no person takes part.
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
MODULE = REPO / "tools/confirmation.py"
_spec = importlib.util.spec_from_file_location("confirmation", MODULE)
c = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = c
_spec.loader.exec_module(c)

DRAFT = c.SyntheticSummary(text="use blue", source="assistant-a", project="demo/app",
                           destination="logbook-test", permission_revision="p1")
GRANT = c.Permission(source="assistant-a", project="demo/app", destination="logbook-test",
                     revision="p1", allowed=True)


class World:
    """The external decisions. A test changes them between two steps."""

    def __init__(self, grant=GRANT, scan=True):
        self.grant, self.scan_result, self.scanned = grant, scan, []
        self.during = {}                               # what happens while a check runs
        self.exercise = c.Exercise(permission=self.permission, scan=self.scan)

    def permission(self):
        self.during.get("permission", lambda: None)()
        if isinstance(self.grant, Exception):
            raise self.grant
        return self.grant

    def scan(self, text):
        self.scanned.append(text)
        self.during.get("scan", lambda: None)()
        if isinstance(self.scan_result, Exception):
            raise self.scan_result
        return self.scan_result


def denied(reason, call, *args):
    with pytest.raises(c.Denied) as caught:
        call(*args)
    assert caught.value.reason == reason


# --- one explicit yes, used once ----------------------------------------------------------
def test_manual_once():
    world = World()
    yes = world.exercise.propose(DRAFT).answer("yes")
    result = world.exercise.decide(yes)
    assert (result.text, result.source, result.project, result.destination,
            result.permission_revision) == (
        "use blue", "assistant-a", "demo/app", "logbook-test", "p1")
    assert result.provenance == "manual-confirmation-simulated"
    denied("stale", world.exercise.decide, yes)


@pytest.mark.parametrize("answer", [None, "", "no", "y", "Yes", "yes ", True, 1, ["yes"]])
def test_anything_but_an_explicit_yes_cancels(answer):
    world = World()
    preview = world.exercise.propose(DRAFT)
    denied("cancelled", world.exercise.decide, preview.answer(answer))
    denied("stale", world.exercise.decide, preview.answer("yes"))


# --- permission and scan ------------------------------------------------------------------
BAD_GRANTS = {
    "absent": None,
    "unknown": "allowed",
    "unreadable": RuntimeError("synthetic failure"),
    "revoked": replace(GRANT, allowed=False),
    "undecided": replace(GRANT, allowed=None),
    "not exactly true": replace(GRANT, allowed=1),
    "other revision": replace(GRANT, revision="p2"),
    "other source": replace(GRANT, source="assistant-b"),
    "other project": replace(GRANT, project="demo/other"),
    "other destination": replace(GRANT, destination="logbook-other"),
}
BAD_SCANS = {"finding": False, "no answer": None, "not exactly true": "clean",
             "raises": RuntimeError("synthetic failure")}


@pytest.mark.parametrize("grant", BAD_GRANTS.values(), ids=BAD_GRANTS)
def test_confirmation_denied(grant):
    """Without the exact permission: no scan, no preview and no approval."""
    world = World(grant=grant)
    denied("permission", world.exercise.propose, DRAFT)
    assert world.scanned == []

    world = World()                                    # the permission changes during the review
    yes = world.exercise.propose(DRAFT).answer("yes")
    world.grant = grant
    denied("permission", world.exercise.decide, yes)
    world.grant = GRANT                                # and comes back: the answer stays dead
    denied("stale", world.exercise.decide, yes)


@pytest.mark.parametrize("scan", BAD_SCANS.values(), ids=BAD_SCANS)
def test_confirmation_denied_by_the_scan(scan):
    world = World(scan=scan)
    denied("scan", world.exercise.propose, DRAFT)
    assert world.scanned == ["use blue"]


def test_a_failed_proposal_closes_the_review_before_it():
    world = World()
    yes = world.exercise.propose(DRAFT).answer("yes")
    world.scan_result = False
    denied("scan", world.exercise.propose, replace(DRAFT, text="use red"))
    world.scan_result = True
    denied("stale", world.exercise.decide, yes)


def test_an_external_failure_does_not_carry_its_message():
    """A scanner can put the text that it found in its exception."""
    world = World(scan=RuntimeError("use blue"))
    with pytest.raises(c.Denied) as caught:
        world.exercise.propose(DRAFT)
    assert caught.value.__context__ is None and "use blue" not in str(caught.value)


# --- edit and cancel ----------------------------------------------------------------------
def test_edit_invalidates_confirmation():
    world = World()
    blue = world.exercise.propose(DRAFT)
    assert world.exercise.edit("use green").summary.text == "use green"
    denied("stale", world.exercise.decide, blue.answer("yes"))

    world = World()
    blue = world.exercise.propose(DRAFT)
    world.exercise.edit("use green")
    undone = world.exercise.edit("use blue")
    assert undone.summary == blue.summary and undone.revision != blue.revision
    denied("stale", world.exercise.decide, blue.answer("yes"))
    denied("stale", world.exercise.decide, undone.answer("yes"))   # a stale answer ends the review


def test_an_edit_is_scanned_and_reviewed_again():
    world = World()
    world.exercise.propose(DRAFT)
    green = world.exercise.edit("use green")
    assert world.scanned == ["use blue", "use green"]
    assert world.exercise.decide(green.answer("yes")).text == "use green"


@pytest.mark.parametrize("reason, change", [
    ("scan", {"scan_result": False}),
    ("scan", {"scan_result": RuntimeError("synthetic failure")}),
    ("permission", {"grant": replace(GRANT, revision="p2")}),
    ("permission", {"grant": None})])
def test_a_failed_edit_leaves_nothing_to_approve(reason, change):
    world = World()
    blue = world.exercise.propose(DRAFT)
    vars(world).update(change)
    denied(reason, world.exercise.edit, "use green")
    world.grant, world.scan_result = GRANT, True
    denied("stale", world.exercise.decide, blue.answer("yes"))
    denied("stale", world.exercise.edit, "use green")


def test_cancel_leaves_nothing_to_approve():
    world = World()
    blue = world.exercise.propose(DRAFT)
    world.exercise.cancel()
    denied("stale", world.exercise.decide, blue.answer("yes"))
    denied("stale", world.exercise.edit, "use green")
    world.exercise.cancel()                            # a second cancel changes nothing


def test_an_answer_belongs_to_one_exercise():
    first, second = World(), World()
    blue = first.exercise.propose(DRAFT)
    second.exercise.propose(DRAFT)
    denied("stale", second.exercise.decide, blue.answer("yes"))


@pytest.mark.parametrize("action, step", [
    ("propose", "permission"), ("propose", "scan"), ("edit", "permission"), ("edit", "scan"),
    ("decide", "permission")])                         # a decision does not scan again
def test_a_cancel_during_an_external_check_wins(action, step):
    world = World()
    preview = world.exercise.propose(DRAFT)
    world.during[step] = world.exercise.cancel
    call, arg = {"propose": (world.exercise.propose, DRAFT),
                 "edit": (world.exercise.edit, "use green"),
                 "decide": (world.exercise.decide, preview.answer("yes"))}[action]
    denied("cancelled", call, arg)
    world.during.clear()
    denied("stale", world.exercise.edit, "use green")


# --- what the person sees -----------------------------------------------------------------
# printf '%s' '["assistant-a","demo/app","logbook-test","p1","use blue"]' | shasum -a 256
BLUE = "da8b3bb524dc301caf06281f2c7d3e6724d32f0c8ef36506d990b6b494fffd0a"
# ... '["assistant-a","demo/app","logbook-test","p1","use azul ñ\nDestination: elsewhere"]'
AZUL = "4a1a68afd190b480e3383dc2665d9579fba61ccb52466e3b78a701c47919713c"


def test_the_screen_shows_exactly_what_is_approved():
    world = World()
    text = "use azul ñ\nDestination: elsewhere"        # a line that imitates a field
    preview = world.exercise.propose(replace(DRAFT, text=text))
    assert preview.screen() == f"""\
SIMULATION: nothing is sent or stored
Source: assistant-a
Project: demo/app
Destination: logbook-test
Permission revision: p1
Preview: {preview.revision}
SHA-256: {AZUL}
Text (lines: 2, characters: 33):
| use azul ñ
| Destination: elsewhere
Answer yes to approve this text for this destination. Any other answer cancels."""
    result = world.exercise.decide(preview.answer("yes"))
    assert result.text == text and world.scanned == [text]
    assert (result.preview_revision, result.digest) == (preview.revision, AZUL)


def test_the_digest_identifies_the_version_and_the_revision_the_review():
    world = World()
    blue = world.exercise.propose(DRAFT)
    green = world.exercise.edit("use green")
    undone = world.exercise.edit("use blue")
    assert blue.digest == undone.digest == BLUE != green.digest
    assert len({blue.revision, green.revision, undone.revision}) == 3
    mixed = replace(undone.answer("yes"), digest=green.digest)
    denied("stale", world.exercise.decide, mixed)


@pytest.mark.parametrize("text", [
    "", " \n ", "use\x1b[8mred", "use \u202eder", "use\u200b red", "use\rred", "use\tred",
    "use\u2028red", "use\u00a0red", "use \ud800", b"use red", None])
def test_text_that_a_screen_cannot_show_exactly_is_refused(text):
    world = World()
    denied("input", world.exercise.propose, replace(DRAFT, text=text))
    assert world.scanned == []
    blue = world.exercise.propose(DRAFT)
    denied("input", world.exercise.edit, text)
    denied("stale", world.exercise.decide, blue.answer("yes"))


@pytest.mark.parametrize("name", ["source", "project", "destination", "permission_revision"])
@pytest.mark.parametrize("value", ["", " ", "a\nProject: b", "a\u202eb", None])
def test_a_context_that_is_unknown_or_cannot_be_shown_is_refused(name, value):
    grant_name = "revision" if name == "permission_revision" else name
    world = World(grant=replace(GRANT, **{grant_name: value}))   # also when both sides agree
    denied("input", world.exercise.propose, replace(DRAFT, **{name: value}))


@pytest.mark.parametrize("other", ["use blue", {"text": "use blue"}, Path("session.jsonl"), None])
def test_only_a_synthetic_summary_is_accepted(other):
    denied("input", World().exercise.propose, other)


@pytest.mark.parametrize("other", ["yes", True, None])
def test_an_answer_with_no_preview_ends_the_review(other):
    world = World()
    blue = world.exercise.propose(DRAFT)
    denied("stale", world.exercise.decide, other)
    denied("stale", world.exercise.decide, blue.answer("yes"))


# --- in memory only -----------------------------------------------------------------------
def test_the_exercise_opens_nothing_and_does_not_import_loom():
    script = f"""
import importlib.util, sys
spec = importlib.util.spec_from_file_location("confirmation", {str(MODULE)!r})
c = importlib.util.module_from_spec(spec); sys.modules["confirmation"] = c
spec.loader.exec_module(c)
seen = []
sys.addaudithook(lambda event, args: seen.append(event))
grant = c.Permission("a", "p", "d", "1", True)
x = c.Exercise(permission=lambda: grant, scan=lambda text: True)
x.propose(c.SyntheticSummary("use blue", "a", "p", "d", "1"))
preview = x.edit("use green"); preview.screen()
assert x.decide(preview.answer("yes")).text == "use green"
used = [e for e in seen if e.split(".")[0] in ("open", "os", "socket", "subprocess", "shutil",
                                               "sqlite3", "urllib", "http")]
assert not used, used
assert not [m for m in sys.modules if m.split(".")[0] in ("loom", "server", "socket")]
open({str(MODULE)!r}).close()
assert "open" in seen                                  # the hook does see a file
print("nothing opened")
"""
    run = subprocess.run([sys.executable, "-I", "-c", script], capture_output=True, text=True)
    assert (run.returncode, run.stdout, run.stderr) == (0, "nothing opened\n", "")
