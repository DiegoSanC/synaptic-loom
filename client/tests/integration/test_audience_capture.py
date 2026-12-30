"""Scheduled Claude capture of a project with a protected audience.

Through ``processor.run_once`` with a synthetic server and a ``claude`` stub that counts its
runs. No model and no network outside the loopback.
"""
from __future__ import annotations

import json
import sys

import pytest

from audience_server import REMOTE, AudienceServer
from loom import processor

SUMMARY = "## Context\nA synthetic session.\n## Decisions\n- Keep the queue.\n"


class Summarizer:
    def __init__(self, env, runs):
        self._runs = runs
        path = env.home / "claude_counter.py"
        path.write_text(
            f"#!{sys.executable}\nimport sys\nsys.stdin.read()\n"
            f"open({str(runs)!r}, 'a').write('run\\n')\n"
            f"sys.stdout.write({SUMMARY!r})\n", encoding="utf-8")
        path.chmod(0o755)
        self.bin = str(path)

    @property
    def runs(self):
        return len(self._runs.read_text().splitlines()) if self._runs.exists() else 0


@pytest.fixture
def summarizer(env, tmp_path):
    return Summarizer(env, tmp_path / "runs")


def outcomes(report):
    return [(o.action, o.detail) for o in report.outcomes]


def waiting(env):
    path = env.home / "audience_paused.json"
    return json.loads(path.read_text("utf-8")) if path.exists() else None


UNCONFIRMED = ("paused_audience",
               "github.com/org/b client=claude profile=default reason=not_confirmed")
REFUSED = ("paused_audience",
           "github.com/org/b client=claude profile=default reason=refused_by_server")


def test_an_unconfirmed_audience_stops_before_the_model_and_keeps_the_marker(env, summarizer):
    server = AudienceServer(env.httpserver)
    cfg = env.config(summarizer.bin)
    marker = env.drop_marker("s1")
    before = marker.read_bytes()

    for _ in range(4):      # more passes than the attempts that park a marker
        assert outcomes(processor.run_once(cfg)) == [UNCONFIRMED]

    assert summarizer.runs == 0 and server.posts == [] and server.confirmations == []
    assert marker.read_bytes() == before
    assert env.pointer() == {}
    assert server.asked[0] == {"remote": REMOTE, "client": "claude", "profile": "default"}


def test_a_confirmed_audience_is_sent_with_the_entry_and_is_not_part_of_the_hash(
        env, summarizer):
    server = AudienceServer(env.httpserver)
    server.confirm()
    cfg = env.config(summarizer.bin)
    marker = env.drop_marker("s1")

    assert outcomes(processor.run_once(cfg)) == [("posted", "")]
    [post] = server.posts
    assert post["audience"] == {"client": "claude", "profile": "default", "revision": "rev-1"}
    assert not marker.exists() and env.pointer()["last_uuid"] == post["covered_to"]

    # The same delta for an open project has the same hash.
    (env.home / "state.json").unlink()
    server.protected = False
    server.held.clear()
    env.drop_marker("s1")
    assert outcomes(processor.run_once(cfg)) == [("posted", "")]
    assert "audience" not in server.posts[1]
    assert server.posts[1]["content_hash"] == post["content_hash"]


def test_a_confirmation_for_another_client_or_profile_does_not_count(env, summarizer):
    server = AudienceServer(env.httpserver)
    server.confirm("codex", "default")
    server.confirm("claude", "p1")
    cfg = env.config(summarizer.bin)
    env.drop_marker("s1")
    assert outcomes(processor.run_once(cfg)) == [UNCONFIRMED]
    assert summarizer.runs == 0 and server.posts == []


def test_readers_that_change_during_the_summary_stop_the_delivery(env, summarizer):
    """The second check, before the send, sees the new revision. The summary is kept."""
    server = AudienceServer(env.httpserver)
    server.confirm()
    server.answers["get"] = [None, lambda: setattr(server, "revision", "rev-2")]
    cfg = env.config(summarizer.bin)
    marker = env.drop_marker("s1")

    assert outcomes(processor.run_once(cfg)) == [UNCONFIRMED]
    assert summarizer.runs == 1 and server.posts == []
    assert marker.exists() and env.pointer() == {}
    # A retry does not confirm by itself.
    assert outcomes(processor.run_once(cfg)) == [UNCONFIRMED]
    assert server.confirmations == [] and server.posts == []

    server.confirm()
    assert outcomes(processor.run_once(cfg)) == [("posted", "")]
    assert summarizer.runs == 1
    assert server.posts[0]["audience"]["revision"] == "rev-2"


def test_a_412_keeps_the_marker_the_pointer_and_the_summary(env, summarizer):
    """The readers change between the check and the send: only the server can see it."""
    server = AudienceServer(env.httpserver)
    server.confirm()
    server.answers["post"] = [lambda: setattr(server, "revision", "rev-2")]
    cfg = env.config(summarizer.bin)
    marker = env.drop_marker("s1")
    before = marker.read_bytes()

    assert outcomes(processor.run_once(cfg)) == [REFUSED]
    assert marker.read_bytes() == before and env.pointer() == {}
    assert len(list((env.home / "undelivered").glob("*.json"))) == 1
    assert outcomes(processor.run_once(cfg)) == [UNCONFIRMED]

    server.confirm()
    assert outcomes(processor.run_once(cfg)) == [("posted", "")]
    assert summarizer.runs == 1 and len(server.held) == 1


def test_a_cached_listing_from_before_the_protection_costs_one_refused_send(env, summarizer):
    """The cache says nothing about protection, so the server's 412 is the first sign. The
    next marker of the same pass and the next pass ask before the model."""
    server = AudienceServer(env.httpserver, listed=False)
    cfg = env.config(summarizer.bin)
    first = env.drop_marker("s1", marked_at="2026-07-24T00:00:00Z")
    second = env.drop_marker("s2", marked_at="2026-07-24T00:00:01Z")

    assert outcomes(processor.run_once(cfg)) == [REFUSED, UNCONFIRMED]
    assert summarizer.runs == 1 and "audience" not in server.posts[0]
    assert first.exists() and second.exists() and env.pointer() == {}

    server.listed = True
    assert outcomes(processor.run_once(cfg)) == [UNCONFIRMED, UNCONFIRMED]
    assert server.calls.count("projects") == 2      # the 412 expired the cached listing
    assert summarizer.runs == 1 and len(server.posts) == 1


@pytest.mark.parametrize("answer, expected", [
    (401, ("kept_auth_rejected", "401")),
    (403, ("kept_auth_rejected", "403")),
    (404, ("kept_registry_error", "404 project_not_found")),
    (503, ("kept_network_error", "503")),
    (418, ("error", "unexpected status 418")),
    ({"protected": "no"}, ("error", "audience answer unreadable")),
    ({"protected": True, "readers": [], "revision": "", "confirmed": True},
     ("error", "audience answer unreadable")),
    ({"protected": True, "readers": [], "revision": "rev-1", "confirmed": "yes"},
     ("error", "audience answer unreadable")),
    ({"protected": True, "revision": "rev-1", "confirmed": True},
     ("error", "audience answer unreadable")),
    ([], ("error", "audience answer unreadable")),
])
def test_an_audience_that_cannot_be_read_stops_before_the_model(
        env, summarizer, answer, expected):
    server = AudienceServer(env.httpserver)
    server.confirm()
    server.answers["get"] = [answer]
    cfg = env.config(summarizer.bin)
    marker = env.drop_marker("s1")

    assert outcomes(processor.run_once(cfg)) == [expected]
    assert summarizer.runs == 0 and server.posts == []
    assert "attempts" not in json.loads(marker.read_text("utf-8")) and env.pointer() == {}
    assert outcomes(processor.run_once(cfg)) == [("posted", "")]


def test_an_open_project_makes_no_audience_request(env, summarizer):
    server = AudienceServer(env.httpserver, protected=False)
    env.drop_marker("s1")
    assert outcomes(processor.run_once(env.config(summarizer.bin))) == [("posted", "")]
    assert server.calls == ["projects", "entry"]
    assert set(server.posts[0]) == {
        "project_remote", "session_id", "covered_from", "covered_to", "content_md",
        "content_hash", "model", "prompt_version", "item_types", "occurred_at"}
    assert waiting(env) is None


def test_the_pause_is_recorded_until_a_pass_finds_none(env, summarizer):
    server = AudienceServer(env.httpserver)
    cfg = env.config(summarizer.bin)
    env.drop_marker("s1")
    env.drop_marker("s2")
    report = processor.run_once(cfg)
    assert report.errors == 2
    first = waiting(env)
    assert first["projects"][REMOTE]["sessions"] == 2

    processor.run_once(cfg)
    assert waiting(env)["projects"][REMOTE]["since"] == first["projects"][REMOTE]["since"]

    server.confirm()
    processor.run_once(cfg)
    assert waiting(env) is None
