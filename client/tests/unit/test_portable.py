"""The offline capture engine (changes/2026-12-29-portable-client.md, E1 to E12).

Readers, executors and the delivery endpoint are synthetic: nothing here is the format, the
command line or the behaviour of a real client. The scanner, the redaction, the prompt parse
and every file are real. Expected values are written by hand.
"""
from __future__ import annotations

import hashlib
import json
import os
import signal
import stat
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from loom import portable
from loom.api_client import ServerUnreachable
from loom.config import Config
from loom.portable import (
    ExecutorError, ExecutorId, Limits, PortableCapture, Record, Session, Source, Turn)
from loom.transcript_adapter import AdapterError

PROJECT, OTHER = "example.test/org/a", "example.test/org/b"
ROOT, OTHER_ROOT = "/work/a", "/work/b"
NINE = datetime(2026, 12, 29, 9, 0, tzinfo=timezone.utc)
SUMMARY = ("## Context\nA synthetic session.\n## Decisions\n"
           "- [decision] **Use the queue** — it survives a crash. Evidence: \"queue\".\n")


def turn(n: int, text: str | None = None, **changes) -> Turn:
    fields = {"id": f"t{n}", "role": "user" if n % 2 else "assistant",
              "text": text or f"turn {n}", "at": NINE + timedelta(minutes=n)}
    return Turn(**{**fields, **changes})


def turns(first: int, last: int) -> list[Turn]:
    return [turn(n) for n in range(first, last + 1)]


class Reader:
    def __init__(self):
        self.listed: list[Session] = []
        self.records: dict[str, object] = {}
        self.reason: str | None = None

    def put(self, records, id="s1", **changes):
        fields = {"id": id, "roots": (ROOT,), "account": "acct", "idle_since": NINE}
        self.listed = [s for s in self.listed if s.id != id]
        self.listed.append(Session(**{**fields, **changes}))
        self.records[id] = records

    def problem(self):
        return self.reason

    def sessions(self):
        return list(self.listed)

    def read(self, session_id):
        records = self.records[session_id]
        if isinstance(records, Exception):
            raise records
        return records


class Executor:
    def __init__(self, client, profile="p1", model="m1"):
        self.identity = ExecutorId(client, profile, model)
        self.inputs: list[str] = []
        self.reply: object = SUMMARY
        self.present = True

    def available(self):
        return self.present

    def run(self, prompt, text, model):
        assert (prompt, model) == ("PROMPT", self.identity.model)
        self.inputs.append(text)
        reply = self.reply(text) if callable(self.reply) else self.reply
        if isinstance(reply, BaseException):
            raise reply
        return reply


class Server:
    """Stores by ``content_hash``, as the API does: 201 once, then 409."""

    def __init__(self):
        self.posts: list[dict] = []
        self.stored: dict[str, dict] = {}
        self.answer: object = None

    def post_entry(self, payload):
        self.posts.append(json.loads(json.dumps(payload)))
        if isinstance(self.answer, int):
            return SimpleNamespace(status_code=self.answer)
        if isinstance(self.answer, Exception):
            raise self.answer
        new = payload["content_hash"] not in self.stored
        self.stored.setdefault(payload["content_hash"], payload)
        if isinstance(self.answer, BaseException):
            raise self.answer           # the server has it, the client never hears
        return SimpleNamespace(status_code=201 if new else 409)


class Died(BaseException):
    """The pass stops here, whatever it was doing."""


class World:
    def __init__(self, home):
        self.home = home
        home.mkdir()
        (home / "prompt.md").write_text("PROMPT", encoding="utf-8")
        self.cfg = Config(loom_home=home, server_url="http://127.0.0.1:9", token="t",
                          prompt_version="v4", prompt_path=home / "prompt.md")
        self.server = Server()
        self.now = NINE + timedelta(hours=5)
        self.sources: list[Source] = []

    def add(self, client="codex", profile="p1", *, calls=50, chars=10_000, executor=None,
            consent=True):
        source = Source(client, profile, Reader(), executor or Executor(client, profile),
                        Limits(calls_per_day=calls, input_chars=chars))
        self.sources.append(source)
        if consent:
            self.allow(source)
        return source

    @property
    def engine(self) -> PortableCapture:
        """A new engine each time: nothing may live only in memory between passes."""
        return PortableCapture(self.cfg, sources=self.sources,
                               projects={ROOT: PROJECT, OTHER_ROOT: OTHER},
                               api=self.server, clock=lambda: self.now)

    def allow(self, source, project=PROJECT, **changes):
        fields = {"since": NINE, "account": "acct", "executor": source.executor.identity}
        self.engine.allow(source.key, project, **{**fields, **changes})

    def run(self):
        return outcomes(self.engine.run_once())

    def dir(self, source):
        return self.home / "sources" / f"{source.client}-{source.profile_id}"

    def files(self, source, kind):
        return sorted((self.dir(source) / kind).glob("*.json"))


def outcomes(report) -> list[tuple[str, str]]:
    return [(o.action, o.detail) for o in report.outcomes]


@pytest.fixture
def world(tmp_path):
    return World(tmp_path / "loom")


# --- finding and reading -----------------------------------------------------------------
def test_e1_a_dead_session_is_queued_once_after_thirty_minutes(world):
    codex = world.add()
    codex.reader.put(turns(1, 2), idle_since=world.now - timedelta(minutes=29))
    assert world.engine.sweep().queued == 0

    world.now += timedelta(minutes=1)
    assert world.engine.sweep().queued == 1
    assert world.engine.sweep().queued == 0
    assert len(world.files(codex, "queue")) == 1
    assert codex.executor.inputs == [] and world.server.posts == []

    assert outcomes(world.engine.process()) == [("posted", "")]
    assert world.files(codex, "queue") == []
    assert world.run() == [] and len(codex.executor.inputs) == 1


def test_the_posted_entry_is_namespaced_and_hashed_by_the_documented_formula(world):
    codex = world.add()
    codex.reader.put(turns(1, 2))
    world.run()

    [post] = world.server.posts
    text = "[user]: turn 1\n[assistant]: turn 2"
    inner = hashlib.sha256(text.encode()).hexdigest()
    material = f"codex:p1:s1:start|codex:p1:s1:turn:t2|v4|m1|{inner}"
    assert codex.executor.inputs == [text]
    assert post["session_id"] == "codex:p1:s1"
    assert post["covered_from"] == "codex:p1:s1:start"
    assert post["covered_to"] == "codex:p1:s1:turn:t2"
    assert post["content_hash"] == hashlib.sha256(material.encode()).hexdigest()
    assert (post["project_remote"], post["model"], post["prompt_version"]) == (
        PROJECT, "m1", "v4")
    assert post["item_types"] == ["decision"]
    assert [i["item_type"] for i in post["items"]] == ["decision"]
    assert post["occurred_at"] == "2026-12-29T09:02:00Z"
    assert post["content_md"].endswith(SUMMARY)
    assert "extract" not in post


@pytest.mark.parametrize("session, turn_id, expected", [
    ("a:b", "start", ("codex:p1:a%3Ab", "codex:p1:a%3Ab:turn:start")),
    ("../../x", "ñ/1", ("codex:p1:..%2F..%2Fx", "codex:p1:..%2F..%2Fx:turn:%C3%B1%2F1")),
    ("s%3A", ":turn:", ("codex:p1:s%253A", "codex:p1:s%253A:turn:%3Aturn%3A")),
])
def test_identity_parts_are_escaped_and_never_become_paths(world, session, turn_id, expected):
    codex = world.add()
    codex.reader.put([turn(1, id=turn_id)], id=session)
    world.run()
    [post] = world.server.posts
    assert (post["session_id"], post["covered_to"]) == expected
    assert {p.name for p in world.home.parent.iterdir()} == {"loom"}
    assert {p.name for p in world.home.iterdir()} == {"prompt.md", "sources"}


def test_ids_that_differ_only_in_case_or_are_very_long_stay_separate(world):
    codex = world.add()
    for name in ("s", "S", "x" * 5000):
        codex.reader.put(turns(1, 1), id=name)
    assert world.engine.sweep().queued == 3
    assert world.run() == [("posted", "")] * 3


def test_e2_an_open_turn_is_held_and_then_read_once(world):
    codex = world.add()
    half = Turn(id="", role="assistant", text="half wri", at=None, completed=False)
    codex.reader.put([turn(1), half, turn(3)])
    assert world.run() == [("posted", "")]
    assert codex.executor.inputs == ["[user]: turn 1"]
    assert world.run() == []

    codex.reader.put(turns(1, 3))
    assert world.run() == [("posted", "")]
    assert codex.executor.inputs[1] == "[assistant]: turn 2\n[user]: turn 3"
    assert world.server.posts[1]["covered_from"] == "codex:p1:s1:turn:t1"
    assert world.run() == []


def test_a_session_with_only_an_open_turn_is_not_queued(world):
    codex = world.add()
    codex.reader.put([turn(1, completed=False)])
    assert world.run() == [] and world.files(codex, "queue") == []


def test_one_hundred_turns_then_one_hundred_and_fifty_sends_only_the_fifty(world):
    codex = world.add()
    codex.reader.put(turns(1, 100))
    world.run()
    codex.reader.put(turns(1, 150))
    assert world.run() == [("posted", "")]
    assert codex.executor.inputs[1].splitlines()[0] == "[user]: turn 101"
    assert len(codex.executor.inputs[1].splitlines()) == 50
    assert [(p["covered_from"], p["covered_to"]) for p in world.server.posts] == [
        ("codex:p1:s1:start", "codex:p1:s1:turn:t100"),
        ("codex:p1:s1:turn:t100", "codex:p1:s1:turn:t150")]


def test_e4_a_compaction_record_is_not_a_turn(world):
    codex = world.add()
    codex.reader.put(turns(1, 2))
    world.run()
    codex.reader.put([turn(1), Record("compaction"), turn(2), Record("compaction")])
    assert world.run() == []
    codex.reader.put([turn(1), turn(2), Record("compaction"), turn(3)])
    assert world.run() == [("posted", "")]
    assert codex.executor.inputs[1] == "[user]: turn 3"


@pytest.mark.parametrize("changed", [
    [turn(1, "edited"), turn(2), turn(3)],
    [turn(1, id="other"), turn(2), turn(3)],
    [turn(1, role="assistant"), turn(2), turn(3)],
    [turn(1, at=NINE), turn(2), turn(3)],
    [turn(1, copied=True), turn(2), turn(3)],
    [turn(2), turn(1), turn(3)],
    [turn(1)],
    [],
], ids=["text", "id", "role", "time", "copied", "order", "shorter", "empty"])
def test_e5_a_changed_prefix_sends_nothing_and_keeps_the_checkpoint(world, changed):
    codex = world.add()
    codex.reader.put(turns(1, 2))
    world.run()
    [checkpoint] = world.files(codex, "checkpoints")
    before = checkpoint.read_bytes()

    codex.reader.put(changed)
    assert world.run() == [("failed_parked", "history_changed")]
    assert checkpoint.read_bytes() == before
    assert len(world.files(codex, "failed")) == 1 and world.files(codex, "queue") == []
    assert len(world.server.posts) == len(codex.executor.inputs) == 1
    assert world.run() == []                       # held until the person recovers it

    assert world.engine.recover(codex.key, "s1")
    assert world.run() == [("failed_parked", "history_changed")]    # never reset by itself
    codex.reader.put(turns(1, 3))
    assert world.engine.recover(codex.key, "s1")
    assert world.run() == [("posted", "")]
    assert world.files(codex, "failed") == []


def test_the_same_instant_in_another_zone_is_not_a_change(world):
    codex = world.add()
    codex.reader.put(turns(1, 1))
    world.run()
    madrid = timezone(timedelta(hours=1))
    codex.reader.put([turn(1, at=turn(1).at.astimezone(madrid)), turn(2)])
    assert world.run() == [("posted", "")]


def test_e6_copied_turns_are_left_out(world):
    codex = world.add()
    codex.reader.put([turn(1, copied=True), turn(2, copied=True)], id="only-copies")
    codex.reader.put([turn(1, copied=True), turn(2), turn(3, copied=True)], id="fork")
    assert world.run() == [("posted", "")]
    assert codex.executor.inputs == ["[assistant]: turn 2"]
    assert world.server.posts[0]["covered_from"] == "codex:p1:fork:turn:t1"


@pytest.mark.parametrize("bad", [
    turn(2, id=""), turn(2, id=None), turn(2, at="09:02"),
    turn(2, at=datetime(2026, 12, 29, 9, 2)), turn(2, role="system"),
    Turn("t2", "assistant", None, NINE), turn(2, "\ud800"), turn(1), {"id": "t2"},
    AdapterError("line 2 has no id"),
], ids=["no id", "null id", "text time", "naive time", "role", "no text", "surrogate",
        "duplicate id", "dict", "reader"])
def test_a_wrong_shape_is_kept_and_parked_after_three_attempts(world, bad):
    codex = world.add()
    codex.reader.put(bad if isinstance(bad, Exception) else [turn(1), bad])
    assert [world.run()[0][0] for _ in range(3)] == [
        "kept_adapter_error", "kept_adapter_error", "failed_parked"]
    assert world.run() == []
    assert codex.executor.inputs == [] and world.server.posts == []


def test_a_session_id_listed_twice_is_reported_and_not_queued(world):
    codex = world.add()
    codex.reader.put(turns(1, 1))
    codex.reader.listed *= 2
    assert world.run() == [("error", "session id is not unique")]
    assert world.server.posts == []


@pytest.mark.parametrize("listed", [True, False])
def test_a_queued_session_that_is_gone_is_parked_unless_the_consent_is_gone_too(world, listed):
    codex = world.add()
    codex.reader.put(turns(1, 1))
    world.engine.sweep()
    codex.reader.records["s1"] = None
    if not listed:
        codex.reader.listed.clear()
    consents = world.dir(codex) / "consents.json"
    kept = consents.read_bytes()
    consents.unlink()
    assert world.run() == [("paused_source", "source=codex:p1 reason=no_consent")]
    consents.write_bytes(kept)
    assert outcomes(world.engine.process()) == [("failed_parked", "input_absent")]


def test_e10_looms_own_sessions_are_never_queued(world):
    codex = world.add()
    codex.reader.put(turns(1, 1), id="summarizer", summarizer=True)
    codex.reader.put(turns(1, 1), id="own", own_directory=True)
    codex.reader.put(turns(1, 1), id="below", roots=(str(world.home / "x"),))
    engine = world.engine
    engine.projects[str(world.home / "x")] = PROJECT
    assert engine.run_once().outcomes == [] and world.files(codex, "queue") == []


@pytest.mark.parametrize("roots, expected", [
    ((), [("withheld_ambiguous_project", "roots=0")]),
    ((ROOT, OTHER_ROOT), [("withheld_ambiguous_project", "roots=2")]),
    ((ROOT, ROOT), [("withheld_ambiguous_project", "roots=2")]),
    (("/work/unregistered",), []),
])
def test_a_session_without_exactly_one_registered_root_is_withheld(world, roots, expected):
    codex = world.add()
    codex.reader.put(turns(1, 1), roots=roots)
    assert world.run() == expected
    assert world.files(codex, "queue") == [] and world.server.posts == []


# --- crash recovery ----------------------------------------------------------------------
def test_e3_a_pass_that_dies_after_the_201_replays_the_same_entry(world):
    codex = world.add()
    codex.reader.put(turns(1, 2))
    world.server.answer = Died()
    with pytest.raises(Died):
        world.engine.run_once()
    world.server.answer = None

    assert world.run() == [("duplicate", "")]
    first, second = world.server.posts
    assert first == second and first["covered_from"].endswith(":start")
    assert len(codex.executor.inputs) == 1 and len(world.server.stored) == 1
    assert world.files(codex, "undelivered") == [] and world.run() == []


def test_a_killed_process_leaves_a_state_the_next_pass_recovers(world, tmp_path):
    """The same as E3 with a real SIGKILL: no ``finally`` runs, the lock dies with it."""
    codex = world.add()
    codex.reader.put(turns(1, 2))
    received = tmp_path / "received.json"

    class KilledAfterDelivery:
        def post_entry(self, payload):
            received.write_text(json.dumps(payload), encoding="utf-8")
            os.kill(os.getpid(), signal.SIGKILL)

    child = os.fork()
    if child == 0:
        world.server = KilledAfterDelivery()
        world.engine.run_once()
        os._exit(1)
    assert os.WTERMSIG(os.waitpid(child, 0)[1]) == signal.SIGKILL

    payload = json.loads(received.read_text(encoding="utf-8"))
    world.server.stored[payload["content_hash"]] = payload
    assert world.run() == [("duplicate", "")]
    assert world.server.posts == [payload]
    assert codex.executor.inputs == []         # the only call was in the killed process


def test_a_session_that_grew_after_the_crash_replays_first_and_never_overlaps(world):
    codex = world.add()
    codex.reader.put(turns(1, 100))
    world.server.answer = Died()
    with pytest.raises(Died):
        world.engine.run_once()
    world.server.answer = None
    codex.reader.put(turns(1, 150))

    assert world.run() == [("duplicate", ""), ("posted", "")]
    assert [p["covered_to"] for p in world.server.stored.values()] == [
        "codex:p1:s1:turn:t100", "codex:p1:s1:turn:t150"]
    assert len(codex.executor.inputs) == 2
    assert codex.executor.inputs[1].splitlines()[0] == "[user]: turn 101"


def test_a_crash_between_the_checkpoint_and_the_cleanup_posts_nothing(world):
    codex = world.add()
    codex.reader.put(turns(1, 2))
    world.server.answer = Died()
    with pytest.raises(Died):
        world.engine.run_once()
    world.server.answer = None
    left = {p: p.read_bytes() for kind in ("queue", "undelivered")
            for p in world.files(codex, kind)}
    assert len(left) == 2
    world.run()
    for path, data in left.items():
        path.write_bytes(data)

    posts = len(world.server.posts)
    assert world.run() == [("dropped_empty_delta", "")]
    assert len(world.server.posts) == posts and len(codex.executor.inputs) == 1
    assert world.files(codex, "queue") == world.files(codex, "undelivered") == []


def test_history_that_changes_after_the_crash_sends_nothing(world):
    codex = world.add()
    codex.reader.put(turns(1, 2))
    world.server.answer = ServerUnreachable("down")
    assert world.run() == [("kept_network_error", "server unreachable")]
    world.server.answer = None
    codex.reader.put([turn(1), turn(2, "edited")])
    assert world.run() == [("failed_parked", "history_changed")]
    assert len(world.server.posts) == 1


@pytest.mark.parametrize("answer, expected", [
    (ServerUnreachable("down"), ("kept_network_error", "server unreachable")),
    (503, ("kept_network_error", "503")),
    (401, ("kept_auth_rejected", "401")),
    (404, ("kept_registry_error", "404 project_not_found")),
    (422, ("error", "unexpected status 422")),
])
def test_a_refused_delivery_is_retried_without_a_model_call_or_an_attempt(
        world, answer, expected):
    codex = world.add(calls=1)
    codex.reader.put(turns(1, 1))
    world.server.answer = answer
    assert [world.run() for _ in range(4)] == [[expected]] * 4
    world.server.answer = None
    assert world.run() == [("posted", "")]
    assert len(codex.executor.inputs) == 1 and world.run() == []


@pytest.mark.parametrize("kind", ["checkpoints", "undelivered"])
def test_damaged_state_stops_the_session_and_is_never_reset(world, kind):
    codex = world.add()
    codex.reader.put(turns(1, 1))
    world.run()
    codex.reader.put(turns(1, 2))
    world.server.answer = 503
    world.run()
    world.server.answer = None
    [damaged] = world.files(codex, kind)
    damaged.write_text("{", encoding="utf-8")
    sent = len(world.server.posts)
    for _ in range(4):
        assert ("error", f"{kind} file unreadable") in world.run()
    assert damaged.read_text(encoding="utf-8") == "{"
    assert len(world.server.posts) == sent and len(world.files(codex, "queue")) == 1


# --- the summary -------------------------------------------------------------------------
def test_no_entry_settles_without_a_post(world):
    codex = world.add()
    codex.executor.reply = " NO_ENTRY\n"
    codex.reader.put(turns(1, 1))
    assert world.run() == [("no_entry", "")]
    assert world.run() == [] and world.server.posts == []


@pytest.mark.parametrize("reply", ["", "  \n", None, b"## Context", "\ud800"])
def test_a_reply_that_is_not_a_summary_is_a_failed_attempt(world, reply):
    codex = world.add()
    codex.executor.reply = reply
    codex.reader.put(turns(1, 1))
    assert world.run() == [("kept_summarizer_failed", "invalid summary, attempts=1")]
    assert world.server.posts == []


SECRET = "AKIA" + "QWERTYUIOPASDFGH"


def test_a_secret_is_redacted_before_the_executor_reads_it(world):
    codex = world.add()
    codex.reader.put([turn(1, f"the key is {SECRET} ok")])
    assert world.run() == [("posted", "")]
    assert SECRET not in codex.executor.inputs[0] and "[REDACTED:" in codex.executor.inputs[0]
    assert not any(SECRET.encode() in p.read_bytes()
                   for p in world.home.rglob("*") if p.is_file())


def test_a_secret_in_the_summary_goes_to_the_sources_own_quarantine(world):
    codex = world.add()
    codex.executor.reply = SUMMARY + f"- [fact] **Key** — {SECRET}\n"
    codex.reader.put(turns(1, 1), id="../s1")
    [(action, _)] = world.run()
    assert action == "quarantined" and world.server.posts == []
    assert len(world.files(codex, "quarantine")) == 1
    assert world.files(codex, "undelivered") == [] and world.run() == []


def test_without_a_scanner_nothing_is_touched(world):
    codex = world.add()
    codex.reader.put(turns(1, 1))
    world.engine.sweep()
    [marker] = world.files(codex, "queue")
    before = marker.read_bytes()
    world.cfg.scanner_engine = "regex"
    report = world.engine.run_once()
    assert report.paused and {o.action for o in report.outcomes} == {"paused_no_scanner"}
    assert marker.read_bytes() == before and codex.executor.inputs == []


# --- consent -----------------------------------------------------------------------------
def test_e7_equal_ids_in_two_clients_and_two_profiles_stay_separate(world):
    sources = [world.add("codex", "p1"), world.add("codex", "p2"),
               world.add("antigravity", "p1")]
    for source in sources:
        source.reader.put(turns(1, 1))
    assert world.engine.sweep().queued == 3
    assert world.run() == [("posted", "")] * 3
    assert {p["session_id"] for p in world.server.posts} == {
        "codex:p1:s1", "codex:p2:s1", "antigravity:p1:s1"}
    assert len(world.server.stored) == 3


@pytest.mark.parametrize("mode", ["opt_in", "all_registered"])
def test_e8_consent_covers_one_profile_one_project_and_starts_at_its_time(world, mode):
    world.cfg.capture_mode = mode
    (world.home / "projects_local.json").write_text(json.dumps(
        {PROJECT: {"state": "enabled", "since": "2020-01-01T00:00:00Z"}}), encoding="utf-8")
    yes, no = world.add("codex", "p1", consent=False), world.add("codex", "p2", consent=False)
    world.allow(yes, since=NINE + timedelta(minutes=60))
    # A late turn with an early time is still from before the consent.
    records = [turn(59), turn(60), turn(61), turn(62, at=NINE)]
    yes.reader.put(records)
    yes.reader.put(records, id="other-project", roots=(OTHER_ROOT,))
    yes.reader.put(turns(1, 59), id="old")
    no.reader.put(records)

    assert world.run() == [("posted", "")]
    assert yes.executor.inputs == ["[assistant]: turn 60\n[user]: turn 61"]
    assert world.server.posts[0]["covered_from"] == "codex:p1:s1:turn:t59"
    assert no.executor.inputs == [] and world.files(no, "queue") == []


@pytest.mark.parametrize("change", ["account", "executor", "profile"])
def test_e9_a_changed_account_or_executor_pauses_until_a_new_consent(world, change):
    codex = world.add()
    codex.reader.put(turns(1, 1))
    world.server.answer = 503
    world.run()                     # a prepared delivery: the replay is gated as well
    world.server.answer = None
    reason = "executor_not_consented" if change == "executor" else "profile_changed"
    paused = ("paused_source", f"source=codex:p1 reason={reason}")

    if change == "account":
        codex.reader.put(turns(1, 1), account="someone-else")
    elif change == "executor":
        codex.executor.identity = ExecutorId("codex", "p1", "m2")
    else:
        codex.reader.reason = "profile_changed"
    assert set(world.run()) == {paused}

    codex.reader.put(turns(1, 1))   # back to what it was: still not a consent
    codex.executor.identity = ExecutorId("codex", "p1", "m1")
    codex.reader.reason = None
    assert set(world.run()) == {paused}
    assert len(world.server.posts) == 1 and len(codex.executor.inputs) == 1

    world.allow(codex)
    assert world.run() == [("posted", "")]
    assert len(codex.executor.inputs) == 1


def test_a_changed_account_pauses_every_project_of_the_source_only(world):
    codex, agy = world.add("codex"), world.add("antigravity")
    world.allow(codex, OTHER)
    codex.reader.put(turns(1, 1), id="b", roots=(OTHER_ROOT,))
    world.engine.sweep()
    codex.reader.put(turns(1, 1), id="a", account="new")
    agy.reader.put(turns(1, 1))
    assert world.run().count(("posted", "")) == 1
    assert codex.executor.inputs == [] and len(agy.executor.inputs) == 1
    codex.reader.put(turns(1, 1), id="a")
    assert ("posted", "") not in world.run()


@pytest.mark.parametrize("reason", ["unsupported_version", "root_missing"])
def test_an_unusable_source_keeps_its_markers_and_resumes_by_itself(world, reason):
    codex = world.add()
    codex.reader.put(turns(1, 1))
    world.engine.sweep()
    codex.reader.reason, codex.reader.listed = reason, []
    assert world.run() == [("paused_source", f"source=codex:p1 reason={reason}")]
    codex.reader.reason = None
    codex.reader.put(turns(1, 1))
    assert world.run() == [("posted", "")]


@pytest.mark.parametrize("include, captured", [
    (True, ["[user]: turn 1\n[assistant]: turn 90"]), (False, ["[assistant]: turn 90"])])
def test_e12_a_lost_consent_keeps_every_marker_and_the_next_one_decides(
        world, include, captured):
    codex = world.add()
    codex.reader.put([turn(1), turn(90)])
    world.engine.sweep()
    [marker] = world.files(codex, "queue")
    before = marker.read_bytes()
    (world.dir(codex) / "consents.json").unlink()

    for _ in range(4):
        assert world.run() == [("paused_source", "source=codex:p1 reason=no_consent")]
    assert marker.read_bytes() == before
    assert codex.executor.inputs == [] and world.server.posts == []

    world.allow(codex, since=NINE + timedelta(minutes=60), include_waiting=include)
    assert world.run() == [("posted", "")]
    assert codex.executor.inputs == captured


def test_a_prepared_summary_of_discarded_turns_is_not_sent(world):
    codex = world.add()
    codex.reader.put(turns(1, 2))
    world.server.answer = 503
    world.run()
    world.server.answer = None
    world.allow(codex, since=NINE + timedelta(minutes=60))
    assert world.run() == [("dropped_before_enable", "")]
    assert len(world.server.posts) == 1 and world.files(codex, "undelivered") == []


def test_an_explicit_no_drops_the_waiting_work_even_without_a_scanner(world):
    codex = world.add()
    codex.reader.put(turns(1, 2))
    world.server.answer = 503
    world.run()
    world.server.answer = None
    world.engine.refuse(codex.key, PROJECT)
    assert world.files(codex, "undelivered") == []
    world.cfg.scanner_engine = "regex"
    assert ("dropped_not_enabled", "") in world.run()
    assert world.files(codex, "queue") == []
    world.cfg.scanner_engine = "gitleaks"
    assert world.run() == [] and len(world.server.posts) == 1


def test_a_no_followed_by_a_yes_does_not_bring_the_waiting_turns_back(world):
    codex = world.add()
    codex.reader.put(turns(1, 2))
    world.engine.sweep()
    world.engine.refuse(codex.key, PROJECT)
    world.allow(codex, since=world.now, include_waiting=True)
    assert world.run() == [("dropped_before_enable", "")]
    assert codex.executor.inputs == []


def test_a_no_during_the_model_call_stops_the_delivery(world):
    codex = world.add()
    codex.reader.put(turns(1, 1))

    def refuse_meanwhile(_text):
        world.engine.refuse(codex.key, PROJECT)
        return SUMMARY

    codex.executor.reply = refuse_meanwhile
    assert world.run() == [("dropped_not_enabled", "")]
    assert world.server.posts == []
    assert world.files(codex, "queue") == world.files(codex, "undelivered") == []


# --- executors and cost ------------------------------------------------------------------
def test_e11_quota_stops_one_executor_until_its_reset(world):
    codex, agy = world.add("codex"), world.add("antigravity")
    reset = world.now + timedelta(hours=1)
    codex.executor.reply = ExecutorError("quota", reset_at=reset)
    for name in ("s1", "s2"):
        codex.reader.put(turns(1, 1), id=name)
        agy.reader.put(turns(1, 1), id=name)
    paused = ("paused_quota", "source=codex:p1 reset=2026-12-29T15:00:00Z")
    assert world.run() == [paused, paused, ("posted", ""), ("posted", "")]
    assert len(codex.executor.inputs) == 1          # the second marker makes no call

    codex.executor.reply = SUMMARY
    world.now = reset - timedelta(seconds=1)
    for _ in range(4):
        assert world.run() == [paused, paused]
    assert all("attempts" not in json.loads(p.read_text()) for p in world.files(codex, "queue"))
    world.now = reset
    assert world.run() == [("posted", "")] * 2


@pytest.mark.parametrize("reset", [None, NINE, datetime(2027, 1, 1)],
                         ids=["unknown", "past", "naive"])
def test_quota_without_a_usable_reset_waits_for_the_person(world, reset):
    codex = world.add()
    codex.executor.reply = ExecutorError("quota", reset_at=reset)
    codex.reader.put(turns(1, 1))
    paused = [("paused_quota", "source=codex:p1 reset=unknown")]
    assert world.run() == paused
    codex.executor.reply = SUMMARY
    world.now += timedelta(days=30)
    assert world.run() == paused and len(codex.executor.inputs) == 1
    world.engine.resume(codex.key)
    assert world.run() == [("posted", "")]


def test_quota_also_stops_another_source_that_uses_the_same_executor(world):
    shared = Executor("codex", "p9")
    codex, agy = world.add("codex", executor=shared), world.add("antigravity", executor=shared)
    shared.reply = ExecutorError("quota")
    for source in (codex, agy):
        source.reader.put(turns(1, 1))
    assert [action for action, _ in world.run()] == ["paused_quota"] * 2
    assert len(shared.inputs) == 1


def test_a_prepared_delivery_needs_no_quota(world):
    codex = world.add()
    codex.reader.put(turns(1, 1))
    world.server.answer = 503
    world.run()
    codex.executor.reply = ExecutorError("quota")
    codex.reader.put(turns(1, 1), id="s2")
    world.run()
    world.server.answer = None
    assert sorted(world.run()) == [
        ("paused_quota", "source=codex:p1 reset=unknown"), ("posted", "")]


def test_a_signed_out_executor_waits_for_resume(world):
    codex = world.add()
    codex.executor.reply = ExecutorError("auth")
    codex.reader.put(turns(1, 1))
    paused = [("paused_executor", "source=codex:p1 reason=auth")]
    assert [world.run() for _ in range(4)] == [paused] * 4
    assert len(codex.executor.inputs) == 1
    codex.executor.reply = SUMMARY
    world.engine.resume(codex.key)
    assert world.run() == [("posted", "")]


def test_an_absent_executor_costs_no_call_and_never_falls_back(world):
    codex, agy = world.add("codex", calls=1), world.add("antigravity")
    codex.executor.present = False
    codex.reader.put(turns(1, 1))
    paused = [("paused_executor", "source=codex:p1 reason=absent")]
    assert [world.run() for _ in range(4)] == [paused] * 4
    assert codex.executor.inputs == agy.executor.inputs == []
    codex.executor.present = True
    assert world.run() == [("posted", "")]


@pytest.mark.parametrize("error", [ExecutorError("failed"), RuntimeError("quoted text")])
def test_an_unknown_failure_has_three_attempts_and_logs_no_text(world, error):
    codex = world.add()
    codex.executor.reply = error
    codex.reader.put(turns(1, 1))
    name = type(error).__name__ if isinstance(error, RuntimeError) else "failed"
    assert [world.run() for _ in range(4)] == [
        [("kept_summarizer_failed", f"{name}, attempts=1")],
        [("kept_summarizer_failed", f"{name}, attempts=2")],
        [("failed_parked", f"{name}, attempts=3")], []]
    assert len(codex.executor.inputs) == 3
    log = (world.dir(codex) / "log" / "processor.log").read_text(encoding="utf-8")
    assert "failed_parked" in log and "quoted text" not in log and "turn 1" not in log


def test_the_daily_limit_counts_calls_before_they_start_and_resets_at_utc_midnight(world):
    codex = world.add(calls=2)
    codex.executor.reply = Died()
    for name in ("s1", "s2", "s3"):
        codex.reader.put(turns(1, 1), id=name)
    with pytest.raises(Died):
        world.engine.run_once()             # the dead call was already counted
    codex.executor.reply = SUMMARY
    budget = ("paused_budget", "calls=2 limit=2")
    assert world.run() == [("posted", ""), budget, budget]
    world.now -= timedelta(days=1)          # a clock that goes back gives no calls back
    assert world.run() == [budget, budget]
    world.now = datetime(2026, 12, 29, 23, 59, 59, tzinfo=timezone.utc)
    assert world.run() == [budget, budget]
    world.now += timedelta(seconds=1)
    assert world.run() == [("posted", ""), ("posted", "")]


def test_input_over_the_limit_is_parked_without_a_call(world):
    codex = world.add(chars=99)
    codex.reader.put([turn(1, "x" * 92)])           # "[user]: " is 8 characters
    assert world.run() == [("failed_parked", "input_too_large chars=100 limit=99")]
    assert world.run() == [] and codex.executor.inputs == []

    world.sources.clear()
    raised = world.add(chars=100, consent=False)
    raised.reader.put([turn(1, "x" * 92)])
    assert world.engine.recover(raised.key, "s1")
    assert world.run() == [("posted", "")]


@pytest.mark.parametrize("value", [0, -1, True, 1.5, None, "10"])
def test_limits_are_explicit_positive_integers(value):
    with pytest.raises(ValueError):
        Limits(calls_per_day=value, input_chars=10)
    with pytest.raises(ValueError):
        Limits(calls_per_day=10, input_chars=value)


# --- files and isolation -----------------------------------------------------------------
@pytest.mark.parametrize("client, profile", [
    ("../x", "p"), ("codex", "../p"), ("codex", "a-b"), ("codex", "P1"), ("", "p"),
    ("codex", ""), ("co:dex", "p"), ("codex", "p\n")])
def test_a_source_name_that_is_not_a_plain_token_is_refused(client, profile):
    with pytest.raises(ValueError):
        Source(client, profile, Reader(), Executor("codex"), Limits(1, 1))


def test_two_sources_with_one_key_are_refused(world):
    world.add()
    with pytest.raises(ValueError):
        world.add(consent=False)
        world.engine


def test_a_source_directory_that_is_a_link_is_refused_and_the_other_source_continues(
        world, tmp_path):
    codex, agy = world.add("codex", consent=False), world.add("antigravity")
    target = tmp_path / "elsewhere"
    target.mkdir()
    world.dir(codex).symlink_to(target)
    for source in (codex, agy):
        source.reader.put(turns(1, 1))
    assert world.run() == [("error", "pipeline failure: UnsafePath"), ("posted", "")]
    assert list(target.iterdir()) == []


def test_every_file_is_private(world):
    codex = world.add()
    codex.reader.put(turns(1, 1))
    world.server.answer = 503
    world.run()
    for path in (world.home / "sources").rglob("*"):
        if path.is_dir():
            assert stat.S_IMODE(path.stat().st_mode) == 0o700, path
        elif path.name != "processor.log":
            assert stat.S_IMODE(path.stat().st_mode) == 0o600, path


def test_a_second_pass_does_nothing_while_one_runs(world):
    codex = world.add()
    codex.reader.put(turns(1, 1))
    seen = []

    def second_pass(_text):
        seen.append(world.engine.run_once())
        with pytest.raises(portable.Busy):
            world.engine.resume(codex.key)
        return SUMMARY

    codex.executor.reply = second_pass
    assert world.run() == [("posted", "")]
    assert seen[0].lock_held and seen[0].outcomes == []


def test_one_broken_reader_does_not_stop_the_other_source(world):
    codex, agy = world.add("codex"), world.add("antigravity")
    codex.reader.sessions = lambda: 1 / 0
    agy.reader.put(turns(1, 1))
    assert world.run() == [("error", "pipeline failure: ZeroDivisionError"), ("posted", "")]


# --- archival errors: a directory that refuses writes ------------------------------------
@pytest.fixture
def refuse_writes(world):
    """``refuse_writes(source, kind)`` makes one directory read-only until the next pass."""
    changed = []

    def close(source, kind):
        path = world.dir(source) / kind
        path.chmod(0o500)
        changed.append(path)

    yield close
    for path in changed:
        path.chmod(0o700)


def test_a_checkpoint_that_cannot_be_written_after_the_201_makes_no_second_entry(
        world, refuse_writes):
    codex = world.add()
    codex.reader.put(turns(1, 2))
    accept = world.server.post_entry

    def deliver_then_fail(payload):
        refuse_writes(codex, "checkpoints")
        return accept(payload)

    world.server.post_entry = deliver_then_fail
    detail = "pipeline failure: PermissionError errno=13, attempts="
    assert [world.run() for _ in range(3)] == [
        [("kept_pipeline_error", detail + "1")], [("kept_pipeline_error", detail + "2")],
        [("failed_parked", detail + "3")]]
    del world.server.post_entry
    codex.reader.put(turns(1, 3))
    assert world.run() == []
    assert world.engine.recover(codex.key, "s1")
    assert world.run() == [("duplicate", ""), ("posted", "")]
    assert len(world.server.stored) == 2 and len(codex.executor.inputs) == 2


@pytest.mark.parametrize("kind, reply", [
    ("undelivered", SUMMARY), ("quarantine", SUMMARY + "- [fact] **Key** — " + SECRET)])
def test_a_summary_that_cannot_be_archived_is_not_sent(world, refuse_writes, kind, reply):
    codex = world.add()
    codex.reader.put(turns(1, 1))

    def summarize(_text):
        refuse_writes(codex, kind)
        return reply

    codex.executor.reply = summarize
    assert world.run() == [
        ("kept_pipeline_error", "pipeline failure: PermissionError errno=13, attempts=1")]
    assert world.server.posts == [] and world.files(codex, "checkpoints") == []
    assert len(world.files(codex, "queue")) == 1


def test_a_marker_that_cannot_be_parked_does_not_stop_the_others(world, refuse_writes):
    codex = world.add(chars=100)
    codex.reader.put([turn(1, "x" * 200)], id="long")
    world.engine.sweep()
    world.now += timedelta(minutes=1)               # "long" is first in the queue
    codex.reader.put(turns(1, 1), id="short")
    read = codex.reader.read

    def read_then_fail(session_id):
        refuse_writes(codex, "failed")
        return read(session_id)

    codex.reader.read = read_then_fail
    assert sorted(world.run()) == [
        ("error", "pipeline failure: PermissionError errno=13"), ("posted", "")]
    codex.reader.read = read
    assert world.run() == [("failed_parked", "input_too_large chars=208 limit=100")]


def test_a_damaged_marker_is_parked_and_the_others_continue(world):
    codex = world.add()
    codex.reader.put(turns(1, 1))
    world.engine.sweep()
    (world.dir(codex) / "queue" / "bad.json").write_bytes(b"\xff{")
    assert sorted(world.run()) == [("failed_parked", "marker unreadable"), ("posted", "")]


def test_a_new_consent_with_an_earlier_time_also_covers_the_waiting_session(world):
    codex = world.add(consent=False)
    world.allow(codex, since=NINE + timedelta(minutes=2))
    codex.reader.put(turns(1, 2))
    world.engine.sweep()
    world.allow(codex, since=NINE, include_waiting=True)
    assert world.run() == [("posted", "")]
    assert codex.executor.inputs == ["[user]: turn 1\n[assistant]: turn 2"]


def test_a_recovery_that_was_interrupted_ends_with_no_parked_copy(world):
    codex = world.add()
    codex.reader.put(turns(1, 1))
    world.engine.sweep()
    [marker] = world.files(codex, "queue")
    (world.dir(codex) / "failed" / marker.name).write_bytes(marker.read_bytes())
    assert world.run() == [("posted", "")]
    assert world.files(codex, "failed") == []


# --- a session belongs to the project it was first queued for ----------------------------
MOVED = ("withheld_project_changed", "")


@pytest.fixture
def both(world):
    """One source with consent for both projects: the consent is never the reason to stop."""
    codex = world.add()
    world.allow(codex, OTHER)
    return codex


def session_files(world, source) -> dict:
    return {path: path.read_bytes() for path in world.dir(source).rglob("*.json")}


def assert_withheld(world, source, passes=4):
    """No call, no post, no attempt, and every file as it was, for more than three passes."""
    before = session_files(world, source), len(source.executor.inputs), len(world.server.posts)
    for _ in range(passes):
        assert world.run() == [MOVED]
    assert (session_files(world, source), len(source.executor.inputs),
            len(world.server.posts)) == before


def test_pending_work_does_not_follow_the_session_to_another_project(world, both):
    both.reader.put(turns(1, 2))
    world.engine.sweep()
    both.reader.put(turns(1, 3), roots=(OTHER_ROOT,))
    assert outcomes(world.engine.process()) == [MOVED]
    assert_withheld(world, both)

    both.reader.put(turns(1, 3))
    assert world.run() == [("posted", "")]
    assert [p["project_remote"] for p in world.server.posts] == [PROJECT]


@pytest.mark.parametrize("answer, settled", [(503, "posted"), (Died(), "duplicate")])
def test_a_prepared_delivery_waits_for_its_own_project(world, both, answer, settled):
    both.reader.put(turns(1, 2))
    world.server.answer = answer
    try:
        world.engine.run_once()
    except Died:
        pass
    world.server.answer = None
    both.reader.put(turns(1, 3), roots=(OTHER_ROOT,))
    assert_withheld(world, both)

    both.reader.put(turns(1, 3))
    assert world.run() == [(settled, ""), ("posted", "")]
    assert world.server.posts[0] == world.server.posts[1]
    assert {p["project_remote"] for p in world.server.posts} == {PROJECT}
    assert len(both.executor.inputs) == 2


@pytest.mark.parametrize("queued_before_the_move", [True, False])
def test_settled_work_continues_only_in_its_own_project(world, both, queued_before_the_move):
    both.reader.put(turns(1, 2))
    world.run()
    if queued_before_the_move:
        both.reader.put(turns(1, 3))
        assert world.engine.sweep().queued == 1
    both.reader.put(turns(1, 4), roots=(OTHER_ROOT,))
    assert_withheld(world, both)

    both.reader.put(turns(1, 4))
    assert world.run() == [("posted", "")]
    assert [(p["project_remote"], p["covered_from"]) for p in world.server.posts] == [
        (PROJECT, "codex:p1:s1:start"), (PROJECT, "codex:p1:s1:turn:t2")]


@pytest.mark.parametrize("reply", ["NO_ENTRY", SUMMARY + "- [fact] **Key** — " + SECRET])
def test_work_settled_without_a_post_is_bound_as_well(world, both, reply):
    both.executor.reply = reply
    both.reader.put(turns(1, 2))
    world.run()
    both.reader.put(turns(1, 3), roots=(OTHER_ROOT,))
    assert_withheld(world, both)


def test_a_root_that_is_registered_as_another_project_is_a_mismatch(world, both):
    both.reader.put(turns(1, 2))
    world.engine.sweep()
    engine = world.engine
    engine.projects = {ROOT: OTHER}
    assert outcomes(engine.run_once()) == [MOVED]
    assert both.executor.inputs == [] and len(world.files(both, "queue")) == 1


def test_a_parked_session_that_is_recovered_stays_in_its_project(world, both):
    both.executor.reply = ExecutorError("failed")
    both.reader.put(turns(1, 2))
    for _ in range(3):
        world.run()
    both.executor.reply = SUMMARY
    both.reader.put(turns(1, 2), roots=(OTHER_ROOT,))
    assert world.run() == []                    # parked: held, and not queued for the other
    assert world.engine.recover(both.key, "s1")
    assert_withheld(world, both)
    both.reader.put(turns(1, 2))
    assert world.run() == [("posted", "")]


def test_a_refused_project_does_not_release_its_session_to_another(world, both):
    both.reader.put(turns(1, 2))
    world.engine.sweep()
    world.engine.refuse(both.key, PROJECT)
    assert world.run() == [("dropped_not_enabled", "")]
    both.reader.put(turns(1, 2), roots=(OTHER_ROOT,))
    assert_withheld(world, both)


def test_a_new_consent_of_the_other_project_does_not_take_the_waiting_turns(world, both):
    both.reader.put(turns(1, 2))
    world.engine.sweep()
    both.reader.put(turns(1, 2), roots=(OTHER_ROOT,))
    world.allow(both, OTHER, include_waiting=True)
    assert_withheld(world, both)


def test_a_withheld_session_does_not_stop_a_session_of_the_other_project(world, both):
    both.reader.put(turns(1, 2))
    world.engine.sweep()
    both.reader.put(turns(1, 2), roots=(OTHER_ROOT,))
    both.reader.put(turns(1, 2), id="s2", roots=(OTHER_ROOT,))
    assert sorted(world.run()) == [("posted", ""), MOVED]
    assert [(p["session_id"], p["project_remote"]) for p in world.server.posts] == [
        ("codex:p1:s2", OTHER)]


@pytest.mark.parametrize("damage", [lambda p: p.unlink(), lambda p: p.write_text("{}")],
                         ids=["lost", "damaged"])
@pytest.mark.parametrize("queued", [True, False])
def test_work_whose_project_record_is_lost_is_not_bound_again(world, both, damage, queued):
    both.reader.put(turns(1, 1))
    world.run()
    both.reader.put(turns(1, 2))
    if queued:
        world.engine.sweep()
    [record] = world.files(both, "projects")
    damage(record)
    before = session_files(world, both)
    both.reader.put(turns(1, 2), roots=(OTHER_ROOT,))
    for _ in range(4):
        assert world.run() == [("error", "projects file unreadable")]
    assert session_files(world, both) == before
    assert len(world.server.posts) == len(both.executor.inputs) == 1


def test_a_first_marker_without_its_project_record_is_not_sent(world, both):
    both.reader.put(turns(1, 1))
    world.engine.sweep()
    [record] = world.files(both, "projects")
    record.unlink()
    assert world.run() == [("error", "projects file unreadable")]
    assert both.executor.inputs == [] and len(world.files(both, "queue")) == 1


@pytest.mark.parametrize("kind", ["queue", "undelivered"])
def test_work_that_names_another_project_than_the_record_of_its_session_waits(
        world, both, kind):
    both.reader.put(turns(1, 1))
    world.server.answer = 503
    world.run()
    world.server.answer = None
    [path] = world.files(both, kind)
    path.write_text(json.dumps({**json.loads(path.read_text()), "project": OTHER}))
    assert_withheld(world, both)


@pytest.mark.parametrize("parked", [False, True])
def test_include_waiting_never_includes_turns_during_refusal(world, parked):
    source = world.add()
    source.reader.put([turn(1)])
    world.engine.sweep()
    if parked:
        source.executor.reply = ExecutorError("failed")
        for _ in range(3):
            world.run()
        assert world.files(source, "failed")
        source.executor.inputs.clear()
        source.executor.reply = SUMMARY

    world.now = NINE + timedelta(minutes=10)
    world.engine.refuse(source.key, PROJECT)
    world.now = NINE + timedelta(hours=4)
    if parked:
        world.run()
    source.reader.put([turn(1), turn(30), turn(90)])
    world.allow(source, since=NINE + timedelta(hours=1), include_waiting=True)
    if parked:
        assert world.engine.recover(source.key, "s1")
    assert world.run() == [("posted", "")]
    assert source.executor.inputs == ["[assistant]: turn 90"]


@pytest.mark.parametrize("refuse_first", [False, True])
def test_new_consent_during_summarization_invalidates_the_old_result(world, refuse_first):
    source = world.add()
    source.reader.put(turns(1, 2))

    def change_permission(_text):
        if refuse_first:
            world.engine.refuse(source.key, PROJECT)
        world.allow(source, since=world.now)
        return SUMMARY

    source.executor.reply = change_permission
    world.run()
    assert len(source.executor.inputs) == 1
    assert world.server.posts == []
    assert not world.files(source, "undelivered")
    source.executor.reply = SUMMARY
    source.reader.put([turn(1), turn(2), turn(301)])
    world.now += timedelta(hours=2)
    assert world.run() == [("posted", "")]
    assert source.executor.inputs[-1] == "[user]: turn 301"
    assert len(world.server.posts) == 1


@pytest.mark.parametrize("parked", [False, True])
def test_discard_survives_loss(world, parked):
    source = world.add()
    source.reader.put([turn(1), turn(90)])
    world.engine.sweep()
    if parked:
        source.executor.reply = ExecutorError("failed")
        for _ in range(3):
            world.run()
        assert world.files(source, "failed")
        source.executor.inputs.clear()
        source.executor.reply = SUMMARY
    world.allow(source, since=NINE + timedelta(minutes=60), include_waiting=False)
    (world.dir(source) / "consents.json").unlink()
    if parked:
        assert world.engine.recover(source.key, "s1")
    world.run()
    assert source.executor.inputs == []
    assert not world.server.posts
    world.allow(source, since=NINE + timedelta(minutes=80), include_waiting=True)
    assert world.run() == [("posted", "")]
    assert source.executor.inputs == ["[assistant]: turn 90"]


def test_restoring_an_old_consent_cannot_undo_refusal(world):
    source = world.add()
    source.reader.put(turns(1, 2))
    home = world.dir(source)
    previous = (home / "consents.json").read_bytes()
    world.engine.refuse(source.key, PROJECT)
    (home / "consents.json").write_bytes(previous)
    world.run()
    assert not source.executor.inputs and not world.server.posts


@pytest.mark.parametrize("received", [True, False])
def test_uncertain_overlap(world, received):
    source = world.add()
    source.reader.put(turns(1, 4))
    if received:
        world.server.answer = Died()
        with pytest.raises(Died):
            world.run()
    else:
        world.server.answer = ServerUnreachable("offline")
        world.run()
    world.server.answer = None
    original = world.server.posts[0]["content_hash"]
    world.allow(source, since=NINE + timedelta(minutes=3))
    source.reader.put(turns(1, 6))

    for _ in range(2):
        assert world.run() == [("paused_delivery", "confirm_receipt")]
        assert len(world.server.posts) == len(source.executor.inputs) == 1
        assert not world.files(source, "undelivered")
        [pending] = world.files(source, "receipts")
        assert "Use the queue" not in pending.read_text()
        assert set(json.loads(pending.read_text())) == {"receipt", "project", "checkpoint"}
    assert world.engine.pending_delivery(source.key, "s1") == original
    assert not world.engine.resolve_delivery(source.key, "s1", "other", received=received)
    assert world.engine.pending_delivery(source.key, "s1") == original
    assert world.engine.resolve_delivery(source.key, "s1", original, received=received)
    assert world.engine.pending_delivery(source.key, "s1") is None
    assert not world.engine.resolve_delivery(source.key, "s1", original, received=received)

    assert world.run() == [("posted", "")]
    expected = "[user]: turn 5\n[assistant]: turn 6"
    if not received:
        expected = "[user]: turn 3\n[assistant]: turn 4\n" + expected
    assert source.executor.inputs[-1] == expected
    assert len(world.server.stored) == (2 if received else 1)
    assert world.run() == []


@pytest.mark.parametrize("held", [False, True])
@pytest.mark.parametrize("sweep", [False, True])
def test_refusal_erases_text_but_not_uncertain_receipt(world, held, sweep):
    source = world.add()
    source.reader.put(turns(1, 4))
    world.server.answer = Died()
    with pytest.raises(Died):
        world.run()
    world.server.answer = None
    original = world.server.posts[0]["content_hash"]
    if held:
        world.allow(source, since=NINE + timedelta(minutes=3))
        assert world.run() == [("paused_delivery", "confirm_receipt")]
    world.engine.refuse(source.key, PROJECT)
    if sweep:
        world.run()
    assert not world.files(source, "undelivered")
    assert world.engine.pending_delivery(source.key, "s1") == original
    world.allow(source, since=NINE + timedelta(minutes=3))
    source.reader.put(turns(1, 6))
    assert world.run() == [("paused_delivery", "confirm_receipt")]
    assert len(source.executor.inputs) == len(world.server.posts) == 1
    assert world.engine.resolve_delivery(source.key, "s1", original, received=True)
    assert world.run() == [("posted", "")]
    assert source.executor.inputs[-1] == "[user]: turn 5\n[assistant]: turn 6"


def test_whole_range_excluded_after_hold_allows_future_turns(world):
    source = world.add()
    source.reader.put(turns(1, 4))
    world.server.answer = Died()
    with pytest.raises(Died):
        world.run()
    world.server.answer = None
    world.allow(source, since=NINE + timedelta(minutes=3))
    assert world.run() == [("paused_delivery", "confirm_receipt")]
    world.allow(source, since=NINE + timedelta(minutes=60))
    source.reader.put(turns(1, 4) + [turn(90)])
    assert world.run() == [("posted", "")]
    assert source.executor.inputs[-1] == "[assistant]: turn 90"
    assert world.engine.pending_delivery(source.key, "s1") is None


@pytest.mark.parametrize("clients", [
    ("claude",), ("codex",), ("antigravity",),
    ("claude", "codex"), ("claude", "antigravity"), ("codex", "antigravity"),
    ("claude", "codex", "antigravity"),
])
def test_simulated_sources_resume_independently_with_matching_ids(world, clients):
    """The offline engine alone. No native adapter or existing profile is used."""
    sources = [world.add(name) for name in clients]
    for size in (100, 150):
        for source in sources:
            source.reader.put(turns(1, size))
        assert world.run() == [("posted", "")] * len(sources)
        assert world.run() == []

    assert len(world.server.stored) == len(world.server.posts) == 2 * len(sources)
    for source in sources:
        first, delta = source.executor.inputs
        assert len(first.splitlines()) == 100
        assert len(delta.splitlines()) == 50
        assert delta.startswith("[user]: turn 101\n")
        assert delta.endswith("[assistant]: turn 150")
        session = f"{source.client}:p1:s1"
        assert [(p["covered_from"], p["covered_to"]) for p in world.server.posts
                if p["session_id"] == session] == [
            (session + ":start", session + ":turn:t100"),
            (session + ":turn:t100", session + ":turn:t150")]
