"""The portable engine and a project with a protected audience.

Synthetic readers, executors and server, as in ``test_portable``. The server rules are
written by hand from the contract in docs/qualification/audience.md.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from loom.api_client import ServerUnreachable
from loom.portable import PortableCapture
from test_portable import OTHER, OTHER_ROOT, PROJECT, ROOT, Server, World, outcomes, turns


class ProtectedServer(Server):
    def __init__(self):
        super().__init__()
        self.protected = {PROJECT}
        self.revision = "rev-1"
        self.confirmed: set[tuple[str, str, str, str]] = set()
        self.asked: list[tuple[str, str, str]] = []
        self.audience_answers: list = []
        self.before_post = None

    def confirm(self, client="codex", profile="p1", project=PROJECT):
        self.confirmed.add((project, client, profile, self.revision))

    def audience(self, remote, client, profile):
        self.asked.append((remote, client, profile))
        step = self.audience_answers.pop(0) if self.audience_answers else None
        if callable(step):
            step()
        elif isinstance(step, Exception):
            raise step
        elif isinstance(step, int):
            return SimpleNamespace(status_code=step, json=dict)
        elif step is not None:
            return SimpleNamespace(status_code=200, json=lambda: step)
        body = {"protected": False}
        if remote in self.protected:
            body = {"protected": True, "readers": ["Ana <ana@example.test>"],
                    "revision": self.revision,
                    "confirmed": (remote, client, profile, self.revision) in self.confirmed}
        return SimpleNamespace(status_code=200, json=lambda: body)

    def post_entry(self, payload):
        if self.before_post is not None:
            self.before_post, change = None, self.before_post
            change()
        remote = payload["project_remote"]
        if remote in self.protected and self.answer is None:
            given = payload.get("audience") or {}
            if (remote, given.get("client"), given.get("profile"),
                    given.get("revision")) not in self.confirmed or (
                    given["revision"] != self.revision):
                self.posts.append(json.loads(json.dumps(payload)))
                return SimpleNamespace(status_code=412)
        return super().post_entry(payload)


class ProtectedWorld(World):
    listed = frozenset({PROJECT})

    def __init__(self, home):
        super().__init__(home)
        self.server = ProtectedServer()

    @property
    def engine(self):
        return PortableCapture(self.cfg, sources=self.sources,
                               projects={ROOT: PROJECT, OTHER_ROOT: OTHER},
                               api=self.server, protected=self.listed,
                               clock=lambda: self.now)


@pytest.fixture
def world(tmp_path):
    return ProtectedWorld(tmp_path / "loom")


def paused(reason, client="codex", profile="p1"):
    return ("paused_audience",
            f"example.test/org/a client={client} profile={profile} reason={reason}")


def test_an_unconfirmed_audience_stops_before_the_model(world):
    codex = world.add()
    codex.reader.put(turns(1, 2))
    for _ in range(4):
        assert world.run() == [paused("not_confirmed")]
    [marker] = world.files(codex, "queue")
    assert "attempts" not in json.loads(marker.read_text("utf-8"))
    assert codex.executor.inputs == [] and world.server.posts == []
    assert world.files(codex, "checkpoints") == []
    assert not (world.dir(codex) / "calls.json").exists()

    world.server.confirm()
    assert world.run() == [("posted", "")]
    assert world.server.posts[0]["audience"] == {
        "client": "codex", "profile": "p1", "revision": "rev-1"}


def test_each_client_and_profile_needs_its_own_confirmation(world):
    first, second = world.add("codex", "p1"), world.add("codex", "p2")
    other = world.add("antigravity", "p1")
    for source in (first, second, other):
        source.reader.put(turns(1, 2))
    world.server.confirm("codex", "p2")
    world.server.confirm("claude", "default")

    assert world.run() == [paused("not_confirmed"), ("posted", ""),
                           paused("not_confirmed", "antigravity")]
    assert first.executor.inputs == other.executor.inputs == []
    assert [p["audience"]["profile"] for p in world.server.posts] == ["p2"]


def test_a_queued_delivery_waits_for_the_new_revision_and_is_never_summarized_again(world):
    codex = world.add()
    codex.reader.put(turns(1, 2))
    world.server.confirm()
    world.server.answer = 503
    assert world.run() == [("kept_network_error", "503")]
    [prepared] = world.files(codex, "undelivered")
    before = prepared.read_bytes()
    assert b"rev-1" not in before       # a revision is never stored with a delivery

    world.server.answer, world.server.revision = None, "rev-2"
    assert world.run() == [paused("not_confirmed")]
    assert prepared.read_bytes() == before and world.files(codex, "checkpoints") == []

    world.server.confirm()
    assert world.run() == [("posted", "")]
    assert len(codex.executor.inputs) == 1
    assert [p["audience"]["revision"] for p in world.server.posts] == ["rev-1", "rev-2"]
    assert world.server.posts[0]["content_hash"] == world.server.posts[1]["content_hash"]


def test_a_412_keeps_the_delivery_the_checkpoint_and_the_marker(world):
    codex = world.add()
    codex.reader.put(turns(1, 2))
    world.server.confirm()
    world.server.before_post = lambda: setattr(world.server, "revision", "rev-2")
    assert world.run() == [paused("refused_by_server")]
    assert len(world.files(codex, "queue")) == len(world.files(codex, "undelivered")) == 1
    assert world.files(codex, "checkpoints") == [] and world.server.stored == {}

    world.server.confirm()
    assert world.run() == [("posted", "")]
    assert len(codex.executor.inputs) == 1


def test_a_project_not_known_as_protected_costs_one_refused_send(world):
    world.listed = frozenset()
    codex = world.add()
    codex.reader.put(turns(1, 2), id="s1")
    codex.reader.put(turns(1, 2), id="s2")
    assert sorted(world.run()) == [paused("not_confirmed"), paused("refused_by_server")]
    assert len(codex.executor.inputs) == 1 and len(world.files(codex, "queue")) == 2
    assert world.server.stored == {}


def test_a_refusal_of_the_person_during_the_audience_request_stops_the_send(world):
    codex = world.add()
    codex.reader.put(turns(1, 2))
    world.server.confirm()
    world.server.audience_answers = [
        None, lambda: world.engine.refuse(codex.key, PROJECT)]
    assert world.run() == [("dropped_not_enabled", "")]
    assert world.server.posts == []


@pytest.mark.parametrize("answer, expected", [
    (401, ("kept_auth_rejected", "401")),
    (404, ("kept_registry_error", "404 project_not_found")),
    (500, ("kept_network_error", "500")),
    (418, ("error", "unexpected status 418")),
    (ServerUnreachable("down"), ("kept_network_error", "server unreachable")),
    ({"protected": True, "confirmed": True}, ("error", "audience answer unreadable")),
])
def test_an_audience_that_cannot_be_read_stops_before_the_model(world, answer, expected):
    codex = world.add()
    codex.reader.put(turns(1, 2))
    world.server.confirm()
    world.server.audience_answers = [answer]
    assert world.run() == [expected]
    assert codex.executor.inputs == [] and world.server.posts == []
    assert world.run() == [("posted", "")]


def test_an_open_project_makes_no_audience_request(world):
    codex = world.add()
    world.allow(codex, OTHER)
    codex.reader.put(turns(1, 2), roots=(OTHER_ROOT,))
    assert world.run() == [("posted", "")]
    assert world.server.asked == [] and "audience" not in world.server.posts[0]


def test_the_identity_of_the_scheduled_capture_is_not_lent_to_a_portable_source(world):
    """A person who confirmed the scheduled Claude capture confirmed only that."""
    claude = world.add("claude", "default")
    claude.reader.put(turns(1, 2))
    world.server.confirm("claude", "default")
    assert world.run() == [paused("reserved_identity", "claude", "default")]
    assert claude.executor.inputs == [] and world.server.asked == []


def test_a_sweep_makes_no_request_and_process_alone_is_gated(world):
    codex = world.add()
    codex.reader.put(turns(1, 2))
    world.engine.sweep()
    assert world.server.asked == []
    assert outcomes(world.engine.process()) == [paused("not_confirmed")]


def test_a_refusal_during_retry_still_wins_when_the_server_reports_an_open_project(world):
    source = world.add()
    source.reader.put(turns(1, 2))
    world.server.confirm()
    world.server.answer = 503
    assert world.run() == [("kept_network_error", "503")]
    assert len(world.files(source, "undelivered")) == 1
    sent = len(world.server.posts)

    world.server.answer = None
    world.server.protected.clear()
    world.server.audience_answers = [lambda: world.engine.refuse(source.key, PROJECT)]
    assert world.run() == [("dropped_not_enabled", "")]
    assert len(world.server.posts) == sent
    assert not world.server.stored
    assert len(source.executor.inputs) == 1
