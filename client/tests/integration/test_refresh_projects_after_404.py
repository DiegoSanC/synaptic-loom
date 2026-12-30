"""A 404 from ``POST /api/entries`` makes the next pass refresh the project listing
(DESIGN.md §4.2, step 3 and the error matrix).

Asserted through ``processor.run_once`` and ``loom check``/``loom status`` with a mock
server. The cached listing is always well inside its TTL, so every second
``GET /api/projects`` seen here is caused by the 404 and not by its age.
"""
from __future__ import annotations

import json
import os
import sys

import pytest
from werkzeug.wrappers import Response

from loom import cli, processor

REMOTE = "github.com/org/b"
SESSION = "sess-404"


class Server:
    """``listed`` and ``listing_status`` drive the listing; ``statuses`` the entry POSTs
    (201 once they run out). ``on_post`` runs while a POST is being answered."""

    def __init__(self, env, *statuses: int):
        self.statuses = list(statuses)
        self.listed = [REMOTE]
        self.listing_status = 200
        self.calls: list[str] = []
        self.on_post = lambda: None
        env.httpserver.expect_request("/api/projects", method="GET").respond_with_handler(
            self._projects)
        env.httpserver.expect_request("/api/entries", method="POST").respond_with_handler(
            self._entries)

    def _projects(self, _request):
        self.calls.append("GET")
        if self.listing_status != 200:
            return _json({"error": "unavailable"}, self.listing_status)
        return _json({"projects": [{"id": i, "canonical_remote": remote, "name": remote}
                                   for i, remote in enumerate(self.listed, 1)]}, 200)

    def _entries(self, _request):
        self.calls.append("POST")
        self.on_post()
        status = self.statuses.pop(0) if self.statuses else 201
        return _json({"id": 1} if status == 201 else {"error": "refused"}, status)


def _json(body: dict, status: int) -> Response:
    return Response(json.dumps(body), status=status, content_type="application/json")


@pytest.fixture
def summarizer(env, tmp_path):
    """A ``claude`` stub that records one line per run in ``runs``."""
    runs = tmp_path / "runs"
    runs.touch()
    stub = env.home / "claude_counter.py"
    stub.write_text(
        f"#!{sys.executable}\nimport sys\nsys.stdin.read()\n"
        f"open({str(runs)!r}, 'a').write('run\\n')\n"
        "sys.stdout.write('## Context\\nA summary.\\n')\n", encoding="utf-8")
    stub.chmod(0o755)
    return stub


@pytest.fixture
def summarizer_runs(tmp_path, summarizer):
    return lambda: len((tmp_path / "runs").read_text().splitlines())


def _actions(report) -> list[str]:
    return [outcome.action for outcome in report.outcomes]


def _stored(env) -> list:
    return list((env.home / "undelivered").glob("*.json"))


def test_a_deleted_project_is_dropped_on_the_next_pass_without_another_post(
        env, summarizer, summarizer_runs):
    server = Server(env, 404)
    cfg = env.config(str(summarizer))
    marker = env.drop_marker(SESSION)

    assert _actions(processor.run_once(cfg)) == ["kept_registry_error"]
    kept = json.loads(marker.read_text())
    assert kept["registry_error"] == "project_not_found" and "attempts" not in kept
    assert len(_stored(env)) == 1
    assert not cfg.auth_rejected_path.exists()      # a 404 is not a refused credential

    server.listed = []
    assert _actions(processor.run_once(cfg)) == ["dropped_not_registered"]

    assert server.calls == ["GET", "POST", "GET"]
    assert summarizer_runs() == 1
    assert env.pointer() == {}
    assert not marker.exists() and _stored(env) == []


def test_a_project_still_listed_gets_the_stored_summary_and_the_ttl_applies_again(
        env, summarizer, summarizer_runs):
    server = Server(env, 404)
    cfg = env.config(str(summarizer))
    env.drop_marker(SESSION)

    processor.run_once(cfg)
    assert _actions(processor.run_once(cfg)) == ["posted"]
    assert server.calls == ["GET", "POST", "GET", "POST"]
    assert summarizer_runs() == 1

    processor.run_once(cfg)
    assert server.calls == ["GET", "POST", "GET", "POST"]


@pytest.mark.parametrize("listing_status", [401, 404, 503])
def test_nothing_is_posted_while_the_listing_cannot_be_refreshed(
        env, summarizer, summarizer_runs, listing_status):
    server = Server(env, 404)
    cfg = env.config(str(summarizer))
    marker = env.drop_marker(SESSION)
    processor.run_once(cfg)
    kept = marker.read_bytes()

    server.listing_status = listing_status
    for _ in range(2):          # a failed refresh does not settle for the cached listing
        assert _actions(processor.run_once(cfg)) == ["kept_server_unreachable"]
    assert server.calls == ["GET", "POST", "GET", "GET"]
    assert marker.read_bytes() == kept
    assert env.pointer() == {} and len(_stored(env)) == 1
    assert cfg.auth_rejected_path.exists() == (listing_status == 401)

    server.listing_status = 200
    assert _actions(processor.run_once(cfg)) == ["posted"]
    assert summarizer_runs() == 1


def test_a_marker_the_hook_renewed_during_the_post_is_checked_against_a_fresh_listing(
        env, summarizer, summarizer_runs):
    """The renewed marker carries no ``registry_error``; the refresh does not need it."""
    server = Server(env, 404)
    server.on_post = lambda: env.drop_marker(SESSION, marked_at="2026-07-25T00:00:00Z")
    cfg = env.config(str(summarizer))
    marker = env.drop_marker(SESSION)

    assert _actions(processor.run_once(cfg)) == ["kept_registry_error"]
    renewed = json.loads(marker.read_text())
    assert renewed["marked_at"] == "2026-07-25T00:00:00Z"
    assert "registry_error" not in renewed

    server.listed = []
    assert _actions(processor.run_once(cfg)) == ["dropped_not_registered"]
    assert server.calls == ["GET", "POST", "GET"]
    assert summarizer_runs() == 1 and env.pointer() == {}


@pytest.mark.parametrize("status", [401, 403, 422, 500])
def test_no_other_refusal_refreshes_the_listing(env, summarizer, status):
    server = Server(env, status)
    cfg = env.config(str(summarizer))
    env.drop_marker(SESSION)

    processor.run_once(cfg)
    assert _actions(processor.run_once(cfg)) == ["posted"]
    assert server.calls == ["GET", "POST", "POST"]


def test_the_offline_commands_still_answer_from_the_listing(
        env, summarizer, monkeypatch, capsys):
    server = Server(env, 404)
    cfg = env.config(str(summarizer))
    env.drop_marker(SESSION)
    processor.run_once(cfg)
    server.listing_status = 503
    monkeypatch.setenv("LOOM_HOME", str(env.home))
    monkeypatch.chdir(env.repo)

    assert cli.main(["check"]) == 0
    assert capsys.readouterr().out == "enabled\n"
    assert cli.main(["status"]) == 0
    assert "1 project(s), refreshed" in capsys.readouterr().out


def test_a_listing_that_cannot_be_rewritten_is_still_not_trusted_again(
        env, summarizer, monkeypatch):
    """The disk refuses the rewrite: same disposition, no attempt, and a fresh listing."""
    server = Server(env, 404)
    cfg = env.config(str(summarizer))
    marker = env.drop_marker(SESSION)
    real_replace = os.replace

    def refuse(src, dst, *args, **kwargs):
        if server.calls[-1:] == ["POST"] and str(dst) == str(cfg.cache_path):
            raise OSError(28, "No space left on device")
        return real_replace(src, dst, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", refuse)
        assert _actions(processor.run_once(cfg)) == ["kept_registry_error"]
    assert "attempts" not in json.loads(marker.read_text())

    server.listed = []
    assert _actions(processor.run_once(cfg)) == ["dropped_not_registered"]
    assert server.calls == ["GET", "POST", "GET"]
