"""``loom curate`` on a project with a protected audience.

Through ``curate.run_curate`` with a synthetic server and a ``claude`` stub that records
which of the two passes ran. No model and no network outside the loopback.
"""
from __future__ import annotations

import json
import sys

import pytest

from audience_server import REMOTE, AudienceServer, reply
from loom import curate
from loom.config import Config

DIGEST = "# Current state of decisions\n\n- **Keep the queue** — synthetic. (#1)\n"
CONFIRMED = {"client": "claude", "profile": "default", "revision": "rev-1"}


class CurateServer(AudienceServer):
    """The audience contract, and the logbook that a curation pass reads."""

    def __init__(self, httpserver, *, related=False, **kwargs):
        super().__init__(httpserver, **kwargs)
        self.related = related
        self.entries = [self.entry(1), self.entry(2)]
        self.links: list[dict] = []
        httpserver.expect_request("/api/projects/1/entries").respond_with_handler(
            self._list)
        httpserver.expect_request("/api/projects/1/items").respond_with_json({"items": []})
        httpserver.expect_request("/api/links", method="POST").respond_with_handler(
            self._link)

    @staticmethod
    def entry(entry_id, **extra):
        return {"id": entry_id, "session_id": f"s{entry_id}", "status": "current",
                "created_at": f"2026-12-0{entry_id}T09:00:00Z",
                "content_md": f"## Decisions\n- [decision] **Keep queue {entry_id}**\n",
                **extra}

    def _list(self, request):
        # With `related` off no entry has a candidate, so the verdict pass has no question.
        found = self.entries if self.related or "q" not in request.args else []
        return reply({"entries": found[::-1], "has_more": False})

    def _link(self, request):
        self.links.append(request.get_json())
        return reply({"id": len(self.links)}, 201)


class Model:
    """The ``claude`` stub: one line per run, ``verdict`` or ``digest``."""

    def __init__(self, home, log):
        self._log = log
        self.path = home / "claude_curate.py"
        self.path.write_text(
            f"#!{sys.executable}\nimport sys\nsys.stdin.read()\n"
            "kind = 'verdict' if 'curating a team' in sys.argv[-1] else 'digest'\n"
            f"open({str(log)!r}, 'a').write(kind + '\\n')\n"
            "sys.stdout.write('2: supersedes:1 -- newer\\n' if kind == 'verdict' "
            f"else {DIGEST!r})\n", encoding="utf-8")
        self.path.chmod(0o755)

    @property
    def runs(self):
        return self._log.read_text().split() if self._log.exists() else []


@pytest.fixture
def model(env, tmp_path):
    return Model(env.home, tmp_path / "runs")


@pytest.fixture
def cfg(env, model):
    env.config(str(model.path))
    path = env.home / "config.json"
    path.write_text(json.dumps({**json.loads(path.read_text("utf-8")),
                                "curation": {"digest_threshold": 1}}), encoding="utf-8")
    return Config.load(env.home)


def record(cfg):
    if not cfg.curation_state_path.exists():
        return {}
    return json.loads(cfg.curation_state_path.read_text("utf-8"))["projects"][REMOTE]


def counters(cfg):
    stored = record(cfg)
    return (stored.get("attempts", 0), stored.get("digest_attempts", 0),
            stored.get("digest_last_id", 0))


def paused(capsys, reason):
    """The pass said that it waits, why, and what the person does next."""
    err = capsys.readouterr().err
    return (f"paused_audience {REMOTE} client=claude profile=default reason={reason}" in err
            and "loom audience --confirm" in err)


def change_readers(server):
    return lambda: setattr(server, "revision", "rev-2")


# --- not confirmed ------------------------------------------------------------------------
def test_an_unconfirmed_audience_stops_before_the_verdict_model(env, cfg, model, capsys):
    server = CurateServer(env.httpserver, related=True)

    for _ in range(4):      # more passes than the attempts that park a project
        assert curate.run_curate(cfg, "b") == 1
        assert paused(capsys, "not_confirmed")

    assert model.runs == [] and server.links == [] and server.posts == []
    assert record(cfg).get("watermark_id", 0) == 0 and counters(cfg) == (0, 0, 0)
    assert server.confirmations == []
    assert server.asked[0] == {"remote": REMOTE, "client": "claude", "profile": "default"}

    server.confirm()
    assert curate.run_curate(cfg, "b") == 0
    assert model.runs == ["verdict", "digest"] and len(server.links) == 1


def test_an_unconfirmed_audience_stops_before_the_digest_model(env, cfg, model, capsys):
    """Nothing to compare, so the first model call of this pass would be the digest."""
    server = CurateServer(env.httpserver)

    for _ in range(4):
        assert curate.run_curate(cfg, "b") == 1
        assert paused(capsys, "not_confirmed")

    assert model.runs == [] and server.posts == []
    assert record(cfg)["watermark_id"] == 2 and counters(cfg) == (0, 0, 0)

    server.confirm()
    assert curate.run_curate(cfg, "b") == 0
    assert model.runs == ["digest"] and counters(cfg) == (0, 0, 2)


def test_a_confirmation_for_another_client_or_profile_does_not_count(env, cfg, model, capsys):
    server = CurateServer(env.httpserver)
    server.confirm("codex", "default")
    server.confirm("claude", "p1")
    assert curate.run_curate(cfg, "b") == 1
    assert paused(capsys, "not_confirmed") and model.runs == []


# --- confirmed ----------------------------------------------------------------------------
def test_a_confirmed_digest_carries_the_audience_and_the_same_hash(env, cfg, model):
    server = CurateServer(env.httpserver)
    server.confirm()
    assert curate.run_curate(cfg, "b") == 0
    [post] = server.posts
    assert post["audience"] == CONFIRMED
    assert counters(cfg) == (0, 0, 2) and "pending_digest" not in record(cfg)

    cfg.curation_state_path.unlink()
    server.protected = server.listed = False
    server.held.clear()
    assert curate.run_curate(cfg, "b") == 0
    # The same digest for an open project: the same hash, and no field.
    assert server.posts[1]["content_hash"] == post["content_hash"]
    assert set(post) - set(server.posts[1]) == {"audience"}


# --- the readers change during the pass -----------------------------------------------------
def test_readers_that_change_during_the_verdict_model_stop_the_digest(
        env, cfg, model, capsys):
    """The links need no audience, so they land. The digest model does not run."""
    server = CurateServer(env.httpserver, related=True)
    server.confirm()
    server.answers["get"] = [None, change_readers(server)]
    assert curate.run_curate(cfg, "b") == 1
    assert paused(capsys, "not_confirmed")
    assert model.runs == ["verdict"] and len(server.links) == 1 and server.posts == []
    assert record(cfg)["watermark_id"] == 2 and counters(cfg) == (0, 0, 0)


def test_readers_that_change_during_the_digest_model_keep_the_digest(
        env, cfg, model, capsys):
    server = CurateServer(env.httpserver)
    server.confirm()
    server.answers["get"] = [None, change_readers(server)]

    for _ in range(4):      # a retry neither confirms, nor counts, nor asks the model again
        assert curate.run_curate(cfg, "b") == 1
        assert paused(capsys, "not_confirmed")
    assert model.runs == ["digest"] and server.posts == [] and server.confirmations == []
    assert counters(cfg) == (0, 0, 0)
    assert "audience" not in record(cfg)["pending_digest"]["payload"]

    server.confirm()
    assert curate.run_curate(cfg, "b") == 0
    assert model.runs == ["digest"]
    [post] = server.posts
    assert post["audience"] == {**CONFIRMED, "revision": "rev-2"}
    assert "Keep the queue" in post["content_md"]
    assert counters(cfg) == (0, 0, 2) and "pending_digest" not in record(cfg)


def test_a_412_keeps_the_digest_and_counts_no_attempt(env, cfg, model, capsys):
    """The readers change between the check and the send: only the server can see it."""
    server = CurateServer(env.httpserver)
    server.confirm()
    server.answers["post"] = [change_readers(server)]
    assert curate.run_curate(cfg, "b") == 1
    assert paused(capsys, "refused_by_server")
    assert counters(cfg) == (0, 0, 0)

    assert curate.run_curate(cfg, "b") == 1
    assert paused(capsys, "not_confirmed") and len(server.posts) == 1

    server.confirm()
    assert curate.run_curate(cfg, "b") == 0
    assert model.runs == ["digest"] and len(server.held) == 1
    assert counters(cfg) == (0, 0, 2)


def test_a_412_on_a_project_that_was_not_listed_as_protected(env, cfg, model, capsys):
    """The kept digest is enough to ask, also while the listing does not say it."""
    server = CurateServer(env.httpserver, listed=False)
    assert curate.run_curate(cfg, "b") == 1
    assert paused(capsys, "refused_by_server")
    assert "audience" not in server.calls and counters(cfg) == (0, 0, 0)

    assert curate.run_curate(cfg, "b") == 1
    assert paused(capsys, "not_confirmed") and len(server.posts) == 1

    server.confirm()
    assert curate.run_curate(cfg, "b") == 0
    assert model.runs == ["digest"] and server.posts[-1]["audience"] == CONFIRMED


# --- the kept digest ------------------------------------------------------------------------
@pytest.fixture
def kept(env, cfg, model, capsys):
    """A server whose project has a digest that waits for ``rev-2``."""
    server = CurateServer(env.httpserver)
    server.confirm()
    server.answers["post"] = [change_readers(server)]
    assert curate.run_curate(cfg, "b") == 1
    capsys.readouterr()
    server.posts.clear()
    return server


def test_new_entries_do_not_replace_the_kept_digest(cfg, model, kept):
    """It is sent for the range that it covers, and the watermark goes only that far."""
    kept.entries.append(kept.entry(3))
    kept.confirm()
    assert curate.run_curate(cfg, "b") == 0
    assert model.runs == ["digest"]
    assert kept.posts[0]["covered_to"] == f"digest:{REMOTE}:2"
    assert counters(cfg) == (0, 0, 2) and record(cfg)["watermark_id"] == 3


def test_a_project_that_is_open_again_gets_the_kept_digest_without_an_audience(
        cfg, model, kept):
    kept.protected = kept.listed = False
    assert curate.run_curate(cfg, "b") == 0
    assert model.runs == ["digest"] and "audience" not in kept.posts[0]


def test_a_range_that_another_machine_digested_drops_the_kept_digest(cfg, model, kept):
    kept.entries.append(kept.entry(3, covered_to=f"digest:{REMOTE}:2",
                                   content_md=f"---\ntype: digest\n---\n{DIGEST}"))
    assert curate.run_curate(cfg, "b") == 0
    assert model.runs == ["digest"] and kept.posts == []
    assert counters(cfg) == (0, 0, 2) and "pending_digest" not in record(cfg)


def test_a_failed_send_counts_as_before_and_keeps_the_digest(cfg, model, kept):
    kept.confirm()
    kept.answers["post"] = [503]
    assert curate.run_curate(cfg, "b") == 1
    assert counters(cfg) == (1, 1, 0)
    assert curate.run_curate(cfg, "b") == 0
    assert model.runs == ["digest"] and counters(cfg) == (0, 0, 2)


def test_redigest_drops_the_kept_digest_and_writes_a_new_one(cfg, model, kept):
    kept.confirm()
    assert curate.run_curate(cfg, "b", redigest=True) == 0
    assert model.runs == ["digest", "digest"] and len(kept.posts) == 1


def test_the_kept_digest_is_scanned_again_before_the_send(cfg, kept, monkeypatch):
    kept.confirm()
    monkeypatch.setattr(curate.scan_engine, "scan", lambda text, cfg: ["finding"])
    assert curate.run_curate(cfg, "b") == 1
    assert kept.posts == [] and record(cfg)["last_error"] == "secret_in_digest"


@pytest.mark.parametrize("damage", [
    lambda pending: "text",
    lambda pending: {**pending, "high_water": "2"},
    lambda pending: {**pending, "high_water": 9},
    lambda pending: {**pending, "payload": []},
    lambda pending: {**pending, "payload": {**pending["payload"], "content_md": 1}},
    lambda pending: {**pending, "payload": {**pending["payload"], "extra": "x"}},
    lambda pending: {**pending, "payload": {**pending["payload"],
                                            "project_remote": "github.com/org/other"}},
])
def test_a_damaged_kept_digest_is_not_sent_and_not_rewritten(cfg, model, kept, damage):
    kept.confirm()
    state = json.loads(cfg.curation_state_path.read_text("utf-8"))
    state["projects"][REMOTE]["pending_digest"] = damage(
        state["projects"][REMOTE]["pending_digest"])
    before = json.dumps(state)
    cfg.curation_state_path.write_text(before, encoding="utf-8")
    assert curate.run_curate(cfg, "b") == 1
    assert kept.posts == [] and model.runs == ["digest"]
    assert cfg.curation_state_path.read_text("utf-8") == before


# --- the audience answer is not usable ------------------------------------------------------
@pytest.mark.parametrize("answer", [401, 404, 503, {"protected": "no"}, []])
@pytest.mark.parametrize("related, first", [(True, "verdict"), (False, "digest")])
def test_an_audience_that_cannot_be_read_stops_before_the_model(
        env, cfg, model, capsys, answer, related, first):
    server = CurateServer(env.httpserver, related=related)
    server.confirm()
    server.answers["get"] = [answer]
    assert curate.run_curate(cfg, "b") == 1
    assert "audience" in capsys.readouterr().err
    assert model.runs == [] and server.posts == [] and counters(cfg) == (0, 0, 0)
    assert curate.run_curate(cfg, "b") == 0
    assert model.runs[0] == first


def test_an_audience_that_cannot_be_read_before_the_send_keeps_the_digest(
        env, cfg, model):
    server = CurateServer(env.httpserver)
    server.confirm()
    server.answers["get"] = [None, 503]
    assert curate.run_curate(cfg, "b") == 1
    assert server.posts == [] and counters(cfg) == (0, 0, 0)
    assert curate.run_curate(cfg, "b") == 0
    assert model.runs == ["digest"] and len(server.posts) == 1


# --- projects that are not marked -----------------------------------------------------------
def test_an_open_project_makes_no_audience_request(env, cfg, model):
    server = CurateServer(env.httpserver, protected=False, related=True)
    assert curate.run_curate(cfg, "b") == 0
    assert server.calls == ["projects", "entry"]
    assert model.runs == ["verdict", "digest"]
    assert set(server.posts[0]) == {
        "project_remote", "session_id", "covered_from", "covered_to", "content_md",
        "content_hash", "model", "prompt_version"}
    assert set(record(cfg)) == {
        "watermark_id", "digest_last_id", "attempts", "last_error", "digest_attempts"}


def test_a_failed_send_on_an_open_project_keeps_no_digest(env, cfg, model):
    server = CurateServer(env.httpserver, protected=False)
    server.answers["post"] = [503]
    assert curate.run_curate(cfg, "b") == 1
    assert counters(cfg) == (1, 1, 0) and "pending_digest" not in record(cfg)
    assert curate.run_curate(cfg, "b") == 0
    assert model.runs == ["digest", "digest"]
