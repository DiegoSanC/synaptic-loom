"""A failed POST does not cost a second summarizer call (DESIGN.md §4.2, step 9).

Asserted through ``processor.run_once`` with a mock server and a ``claude`` stub that
counts its runs: a summary whose POST failed is stored under ``undelivered/`` and the next
pass over the same delta posts it with no model call. When it no longer matches the delta,
or its marker is gone, it is deleted and never posted.

The stub answers with a DIFFERENT summary on every run (``run 1``, ``run 2``, …), so what
the server receives says which run produced it.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
from pathlib import Path

import pytest
from werkzeug.wrappers import Response

from loom import cli, processor


class Summarizer:
    """The ``claude`` stub: one line in ``runs`` per call, then a numbered summary."""

    def __init__(self, env, runs: Path):
        self._runs = runs
        path = env.home / "claude_counter.py"
        path.write_text(
            f"#!{sys.executable}\nimport pathlib, sys\nsys.stdin.read()\n"
            f"runs = pathlib.Path({str(runs)!r})\n"
            "with runs.open('a') as fh:\n    fh.write('run\\n')\n"
            "n = len(runs.read_text().splitlines())\n"
            "sys.stdout.write(f'## Context\\nSummary of run {n}.\\n"
            "## Decisions\\n- Keep ñandú.\\n')\n",
            encoding="utf-8",
        )
        path.chmod(0o755)
        self.bin = str(path)

    @property
    def runs(self) -> int:
        return len(self._runs.read_text().splitlines()) if self._runs.exists() else 0


class Server:
    """``POST /api/entries``: the scripted statuses first, then 201, or 409 for a
    ``content_hash`` it holds. ``held`` is what it stored."""

    def __init__(self, env, *statuses: int):
        self._script = list(statuses)
        self.held: dict[str, dict] = {}
        env.register_projects()
        env.httpserver.expect_request("/api/entries", method="POST").respond_with_handler(
            self._answer)

    def _answer(self, request):
        body = request.get_json()
        if self._script:
            status = self._script.pop(0)
        elif body["content_hash"] in self.held:
            status = 409
        else:
            status = 201
            self.held[body["content_hash"]] = body
        return Response(json.dumps({"id": len(self.held)}), status=status,
                        content_type="application/json")


@pytest.fixture
def summarizer(env, tmp_path) -> Summarizer:
    return Summarizer(env, tmp_path / "summarizer_runs")


def _actions(report):
    return [o.action for o in report.outcomes]


def _stored(env) -> list[Path]:
    """Every file under ``undelivered/``, whatever its name."""
    return sorted(p for p in (env.home / "undelivered").glob("**/*") if p.is_file())


def _log_actions(cfg, session_id: str) -> list[str]:
    lines = [line.split("\t") for line in cfg.log_file.read_text("utf-8").splitlines()]
    return [fields[2] for fields in lines if fields[1] == session_id]


def test_a_summary_refused_twice_is_delivered_with_one_summarizer_run(env, summarizer):
    server = Server(env, 503, 503)
    cfg = env.config(summarizer.bin)
    marker = env.drop_marker("sess-503")

    first, second = processor.run_once(cfg), processor.run_once(cfg)
    assert _actions(first) == _actions(second) == ["kept_network_error"]
    assert "attempts" not in json.loads(marker.read_text())
    assert env.pointer() == {}
    third = processor.run_once(cfg)

    print(cfg.log_file.read_text("utf-8"))
    assert summarizer.runs == 1
    assert _actions(third) == ["posted"]
    [entry] = server.held.values()
    assert entry["content_md"].endswith(
        "---\n## Context\nSummary of run 1.\n## Decisions\n- Keep ñandú.\n")
    assert not marker.exists()
    assert env.pointer()["last_uuid"] == entry["covered_to"]


@pytest.mark.parametrize("status, action", [
    (401, "kept_auth_rejected"), (403, "kept_auth_rejected"),
    (404, "kept_registry_error"), (422, "error"), (500, "kept_network_error"),
])
def test_every_refusal_keeps_its_disposition_and_the_summary(env, summarizer, status, action):
    server = Server(env, status)
    cfg = env.config(summarizer.bin)
    marker = env.drop_marker("sess-refused")

    assert _actions(processor.run_once(cfg)) == [action]
    assert "attempts" not in json.loads(marker.read_text())
    assert _actions(processor.run_once(cfg)) == ["posted"]

    assert summarizer.runs == 1
    assert len(server.held) == 1


def test_an_unreachable_server_then_a_duplicate_costs_one_run(env, summarizer):
    """The registry cache is fresh, the server is down; then it answers 409."""
    Server(env, 503, 409)
    processor.run_once(env.config(summarizer.bin))          # fills the cache
    dead = env.config(summarizer.bin, server_url="http://127.0.0.1:1")
    env.drop_marker("sess-down")

    assert _actions(processor.run_once(dead)) == ["kept_network_error"]
    assert len(_stored(env)) == 1
    live = env.config(summarizer.bin)
    assert _actions(processor.run_once(live)) == ["kept_network_error"]
    assert _actions(processor.run_once(live)) == ["duplicate"]

    assert summarizer.runs == 1
    assert _stored(env) == []


def test_a_stored_summary_is_private_and_goes_once_delivered(env, summarizer):
    Server(env, 503)
    cfg = env.config(summarizer.bin)
    env.drop_marker("sess-private")

    processor.run_once(cfg)
    [path] = _stored(env)
    [refused] = env.posted_entries()
    assert path.name == f"{refused['content_hash']}.json"
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    processor.run_once(cfg)

    assert _stored(env) == []


def test_a_replay_uploads_what_the_first_attempt_uploaded(env, summarizer):
    Server(env, 503)
    cfg = env.config(summarizer.bin)
    cfg.cache_path.write_text(json.dumps({
        "fetched_at": processor._now_iso(),
        "projects": [{"id": 1, "canonical_remote": "github.com/org/b",
                      "store_extracts": True}]}), encoding="utf-8")
    env.drop_marker("sess-same")

    processor.run_once(cfg)
    processor.run_once(cfg)

    def undated(body):      # the frontmatter's timestamp is the time of the attempt
        lines = body["content_md"].splitlines(keepends=True)
        kept = [line for line in lines if not line.startswith("timestamp: ")]
        assert len(kept) == len(lines) - 1
        return {**body, "content_md": "".join(kept)}

    first, second = env.posted_entries()
    assert first["extract"]
    assert undated(first) == undated(second)


def _grow(env) -> None:
    with env.transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "user", "uuid": "grown-u",
                             "message": {"role": "user", "content": "one more"}}) + "\n")


def test_a_session_that_grew_is_summarized_again(env, summarizer):
    server = Server(env, 503)
    cfg = env.config(summarizer.bin)
    env.drop_marker("sess-grew")
    processor.run_once(cfg)
    [stale] = _stored(env)

    _grow(env)
    assert _actions(processor.run_once(cfg)) == ["posted"]

    assert summarizer.runs == 2
    [entry] = server.held.values()
    assert entry["covered_to"] == "grown-u"
    assert "Summary of run 2." in entry["content_md"]
    assert not stale.exists() and _stored(env) == []


@pytest.mark.parametrize("change", [{"model": "opus"}, {"prompt_version": "v2"}])
def test_another_model_or_prompt_version_never_posts_the_stored_summary(
        env, summarizer, change):
    server = Server(env, 503, 503)
    cfg = env.config(summarizer.bin)
    env.drop_marker("sess-model")
    processor.run_once(cfg)
    [stale] = _stored(env)

    data = env.config_json()
    data["summarizer"].update(change)
    (env.home / "config.json").write_text(json.dumps(data), encoding="utf-8")
    cfg = processor.Config.load(env.home)
    processor.run_once(cfg)
    assert not stale.exists() and len(_stored(env)) == 1    # replaced, not piled up
    processor.run_once(cfg)

    assert summarizer.runs == 2
    [entry] = server.held.values()
    assert "Summary of run 2." in entry["content_md"]


@pytest.mark.parametrize("verdict", ["finding", "crash"])
def test_a_stored_summary_the_scan_now_rejects_is_quarantined(
        env, summarizer, monkeypatch, verdict):
    server = Server(env, 503)
    cfg = env.config(summarizer.bin)
    marker = env.drop_marker("sess-rescan")
    processor.run_once(cfg)
    assert len(_stored(env)) == 1
    real_scan = processor.secret_scan.scan

    def stricter(text):
        if "Summary of run 1." not in text:         # the extract still scans clean
            return real_scan(text)
        if verdict == "crash":
            raise RuntimeError("scanner exploded")
        return [processor.secret_scan.Finding(kind="new_rule", redacted="…")]

    monkeypatch.setattr(processor.secret_scan, "scan", stricter)
    assert _actions(processor.run_once(cfg)) == ["quarantined"]

    assert server.held == {} and len(env.posted_entries()) == 1
    assert len(list((env.home / "quarantine").glob("*.json"))) == 1
    assert summarizer.runs == 1
    assert _stored(env) == [] and not marker.exists()


def test_a_pass_killed_before_the_post_is_answered_replays_its_summary(env, summarizer):
    """SIGKILL lands after the store and before any answer: the pass writes nothing more."""
    server = Server(env)
    env.httpserver.clear_all_handlers()
    env.register_projects()
    child: list[subprocess.Popen] = []

    def kill_then_serve(request):
        if child[0].poll() is None:
            os.kill(child[0].pid, signal.SIGKILL)
            child[0].wait()
            return Response(status=503)
        return server._answer(request)

    env.httpserver.expect_request("/api/entries").respond_with_handler(kill_then_serve)
    cfg = env.config(summarizer.bin)
    marker = env.drop_marker("sess-killed")

    child.append(subprocess.Popen([sys.executable, "-m", "loom.processor", "--quiet"],
                                  env={**os.environ, "LOOM_HOME": str(env.home)}))
    assert child[0].wait(timeout=60) == -signal.SIGKILL
    assert marker.exists() and env.pointer() == {} and server.held == {}
    assert len(_stored(env)) == 1

    assert _actions(processor.run_once(cfg)) == ["posted"]
    assert summarizer.runs == 1
    assert len(server.held) == 1
    assert _stored(env) == []


def test_a_damaged_stored_file_is_summarized_again(env, summarizer):
    server = Server(env, 503)
    cfg = env.config(summarizer.bin)
    env.drop_marker("sess-damaged")
    processor.run_once(cfg)
    [path] = _stored(env)
    path.write_text(path.read_text("utf-8")[:40], encoding="utf-8")

    assert _actions(processor.run_once(cfg)) == ["posted"]

    assert summarizer.runs == 2
    assert len(server.held) == 1
    assert _stored(env) == []


def test_a_summary_that_cannot_be_stored_is_posted_anyway(env, summarizer):
    server = Server(env)
    cfg = env.config(summarizer.bin)
    (env.home / "undelivered").write_text("not a directory", encoding="utf-8")
    env.drop_marker("sess-nodisk")

    assert _actions(processor.run_once(cfg)) == ["posted"]

    assert len(server.held) == 1
    assert _log_actions(cfg, "sess-nodisk") == ["summary_not_stored", "posted"]


@pytest.mark.parametrize("how", ["parked", "deleted", "dropped", "killed-mid-write"])
def test_no_stored_file_outlives_its_marker(env, summarizer, how):
    Server(env, 503)
    cfg = env.config(summarizer.bin)
    marker = env.drop_marker("sess-gone")
    processor.run_once(cfg)
    [path] = _stored(env)

    if how == "parked":
        (env.home / "failed" / marker.name).write_bytes(marker.read_bytes())
        marker.unlink()
    elif how == "deleted":
        marker.unlink()
    elif how == "dropped":
        env.transcript.unlink()
    else:
        path.rename(path.with_name(".loom-abc.tmp"))
        marker.unlink()
    processor.run_once(cfg)

    assert _stored(env) == []
    assert summarizer.runs == 1


def _without_ages(status: str) -> str:
    """``loom status`` with its two relative times, the age of a marker and that of the
    registry cache, blanked: they change with the clock and nothing else."""
    return re.sub(r"(\(age |refreshed )\d+[dhms](?: \d+[dhms])*", r"\1<age>", status)


def test_status_and_doctor_count_the_session_once_and_report_no_error_for_the_store(
        env, summarizer, monkeypatch, capsys):
    Server(env, 503)
    cfg = env.config(summarizer.bin)
    env.drop_marker("sess-status")
    processor.run_once(cfg)
    [path] = _stored(env)
    monkeypatch.setenv("LOOM_HOME", str(env.home))

    def both() -> tuple[str, list[str]]:
        cli.main(["status"])
        # The stub answers `--version` with a new number every time: leave that part out.
        status = _without_ages(capsys.readouterr().out.split("Claude Code version:")[0])
        cli.main(["doctor"])
        return status, [line for line in capsys.readouterr().out.splitlines()
                        if line.lstrip().startswith(("✗", "⚠")) and "Summary of" not in line]

    status, doctor = both()
    assert "(age <age>)" in status and "1 project(s), refreshed <age> ago" in status
    assert "Pending markers (queue/): 1" in status
    assert "Parked (failed/): 0" in status and "Quarantine (quarantine/): 0" in status
    path.unlink()
    path.parent.rmdir()
    assert both() == (status, doctor)       # the store changes neither report


def test_a_delivered_summary_goes_even_if_the_hook_re_marked_the_session(env, summarizer):
    """The marker written during the POST stays queued for its own pass; the summary that
    was just delivered does not wait for it."""
    server = Server(env, 503)
    cfg = env.config(summarizer.bin)
    marker = env.drop_marker("sess-remark")
    processor.run_once(cfg)
    env.httpserver.clear_all_handlers()

    def re_mark(request):
        env.drop_marker("sess-remark", marked_at="2026-07-25T00:00:00Z")
        return server._answer(request)

    env.httpserver.expect_request("/api/entries").respond_with_handler(re_mark)
    assert _actions(processor.run_once(cfg)) == ["posted"]

    assert marker.exists()
    assert _stored(env) == []


def test_each_session_gets_its_own_stored_summary(env, summarizer, tmp_path):
    server = Server(env, 503, 503)
    cfg = env.config(summarizer.bin)
    other = tmp_path / "other.jsonl"
    other.write_text(json.dumps({"type": "user", "uuid": "other-u", "message": {
        "role": "user", "content": "another session"}}) + "\n", encoding="utf-8")
    env.drop_marker("sess-a", marked_at="2026-07-24T00:00:00Z")
    env.drop_marker("sess-b", marked_at="2026-07-24T00:00:01Z", transcript=other)

    processor.run_once(cfg)
    assert len(_stored(env)) == 2
    assert _actions(processor.run_once(cfg)) == ["posted", "posted"]

    assert summarizer.runs == 2
    summaries = {e["session_id"]: e["content_md"] for e in server.held.values()}
    assert "Summary of run 1." in summaries["sess-a"]
    assert "Summary of run 2." in summaries["sess-b"]


# --- A project switched off on this machine (D9) keeps no stored summary ------------------
def _expire_registry_cache(env) -> None:
    path = env.home / "projects_cache.json"
    cache = json.loads(path.read_text("utf-8"))
    path.write_text(json.dumps({**cache, "fetched_at": "2026-07-01T00:00:00Z"}), "utf-8")


def _break(env, how: str) -> None:
    """Put the machine in the state ``how`` names; all but ``online`` keep a pass from
    ever reaching the local gate of step 3b."""
    data = env.config_json()
    if how == "paused":
        data["scanner"] = {"engine": "regex"}           # an engine capture refuses (D16)
    elif how == "server-down":
        data["server_url"] = "http://127.0.0.1:1"
        _expire_registry_cache(env)
    elif how == "401":
        _expire_registry_cache(env)
        env.httpserver.clear_all_handlers()
        env.httpserver.expect_request("/api/projects").respond_with_json(
            {"error": "unauthorized", "detail": "Device token revoked"}, status=401)
    (env.home / "config.json").write_text(json.dumps(data), encoding="utf-8")


SWITCHED_OFF = [("server-down", "kept_server_unreachable", True),
                ("401", "kept_server_unreachable", True),
                ("paused", "paused_no_scanner", True),
                ("online", "dropped_not_enabled", False)]


@pytest.mark.parametrize("how, action, marker_kept", SWITCHED_OFF)
def test_disable_deletes_the_stored_summary_and_leaves_the_marker_to_the_pass(
        env, summarizer, monkeypatch, how, action, marker_kept):
    Server(env, 503)
    env.set_local_state("enabled")
    cfg = env.config(summarizer.bin, capture_mode="opt_in")
    marker = env.drop_marker("sess-off")
    processor.run_once(cfg)
    assert len(_stored(env)) == 1
    before = marker.read_bytes()
    _break(env, how)
    monkeypatch.setenv("LOOM_HOME", str(env.home))
    monkeypatch.chdir(env.repo)
    requests = len(env.httpserver.log)

    assert cli.main(["disable"]) == 0
    assert _stored(env) == []
    assert len(env.httpserver.log) == requests          # decided here, no server call
    assert marker.read_bytes() == before

    assert _actions(processor.run_once(processor.Config.load(env.home))) == [action]
    assert marker.exists() is marker_kept
    assert not marker_kept or marker.read_bytes() == before
    assert _stored(env) == []
    assert summarizer.runs == 1 and len(env.posted_entries()) == 1


@pytest.mark.parametrize("decision", ["disabled", "undecided"])
@pytest.mark.parametrize("how, action, marker_kept", SWITCHED_OFF)
def test_a_pass_deletes_the_stored_summary_of_a_project_not_enabled_here(
        env, summarizer, how, action, marker_kept, decision):
    """The decision did not go through ``loom disable`` (a file edited by hand), or a pass
    stored the summary after it."""
    Server(env, 503)
    env.set_local_state("enabled")
    cfg = env.config(summarizer.bin, capture_mode="opt_in")
    marker = env.drop_marker("sess-off")
    processor.run_once(cfg)
    assert len(_stored(env)) == 1
    _break(env, how)
    if decision == "disabled":
        env.set_local_state("disabled")
    else:
        (env.home / "projects_local.json").unlink()

    assert _actions(processor.run_once(processor.Config.load(env.home))) == [action]

    assert _stored(env) == []
    assert marker.exists() is marker_kept
    assert summarizer.runs == 1 and len(env.posted_entries()) == 1


def test_a_project_disabled_while_its_summary_is_posted_keeps_none_after_the_pass(
        env, summarizer):
    Server(env)
    env.httpserver.clear_all_handlers()
    env.register_projects()

    def disable_then_refuse(_request):
        env.set_local_state("disabled")
        return Response(status=503)

    env.httpserver.expect_request("/api/entries").respond_with_handler(disable_then_refuse)
    env.set_local_state("enabled")
    marker = env.drop_marker("sess-midpass")

    report = processor.run_once(env.config(summarizer.bin, capture_mode="opt_in"))

    assert _actions(report) == ["kept_network_error"]
    assert marker.exists()
    assert _stored(env) == []


@pytest.mark.parametrize("how, action", [
    ("server-down", "kept_server_unreachable"), ("401", "kept_server_unreachable"),
    ("paused", "paused_no_scanner")])
def test_disabling_one_project_keeps_the_stored_summary_of_an_enabled_one(
        env, summarizer, monkeypatch, tmp_path, how, action):
    Server(env, 503)
    env.set_local_state("enabled")
    env.config(summarizer.bin, capture_mode="opt_in")
    env.drop_marker("sess-on")
    processor.run_once(processor.Config.load(env.home))
    [kept] = _stored(env)
    before = kept.read_bytes()
    other = tmp_path / "other-repo"
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    subprocess.run(["git", "-C", str(other), "remote", "add", "origin",
                    "git@github.com:org/other.git"], check=True)
    _break(env, how)
    monkeypatch.setenv("LOOM_HOME", str(env.home))
    monkeypatch.chdir(other)

    assert cli.main(["disable"]) == 0
    assert _actions(processor.run_once(processor.Config.load(env.home))) == [action]

    assert [p.read_bytes() for p in _stored(env)] == [before]


NOT_PRUNED = [pytest.param(0o000, id="not-listed"), pytest.param(0o400, id="not-read"),
              pytest.param(0o500, id="not-deleted")]


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores the permission bits")
@pytest.mark.parametrize("mode", NOT_PRUNED)
@pytest.mark.parametrize("how", ["disable", "pass"])
def test_a_stored_summary_that_cannot_be_deleted_is_logged(
        env, summarizer, monkeypatch, capsys, how, mode):
    Server(env, 503)
    env.set_local_state("enabled")
    cfg = env.config(summarizer.bin, capture_mode="opt_in")
    env.drop_marker("sess-stuck")
    processor.run_once(cfg)
    [path] = _stored(env)
    cfg.log_file.unlink()
    monkeypatch.setenv("LOOM_HOME", str(env.home))
    monkeypatch.chdir(env.repo)

    path.parent.chmod(mode)
    try:
        if how == "disable":
            assert cli.main(["disable"]) == 0
            assert capsys.readouterr() == (
                "Capture disabled on this machine for github.com/org/b.\n", "")
        else:
            env.set_local_state("disabled")
            assert _actions(processor.run_once(cfg)) == ["dropped_not_enabled"]
        lines = [line.split("\t")[1:] for line in cfg.log_file.read_text("utf-8").splitlines()]
    finally:
        path.parent.chmod(0o700)

    assert _stored(env) == [path]
    assert ["undelivered", "undelivered_not_pruned", "PermissionError"] in lines


def test_an_entry_that_cannot_be_examined_does_not_hide_the_stored_summary(
        env, summarizer, monkeypatch):
    """A link that points to itself: asking whether it is a file fails."""
    Server(env, 503)
    env.set_local_state("enabled")
    cfg = env.config(summarizer.bin, capture_mode="opt_in")
    env.drop_marker("sess-beside-a-loop")
    processor.run_once(cfg)
    [path] = _stored(env)
    loop = path.with_name("loop.json")
    loop.symlink_to(loop.name)
    cfg.log_file.unlink()
    monkeypatch.setenv("LOOM_HOME", str(env.home))
    monkeypatch.chdir(env.repo)

    assert cli.main(["disable"]) == 0

    assert [p.name for p in path.parent.iterdir()] == ["loop.json"]
    lines = [line.split("\t")[1:] for line in cfg.log_file.read_text("utf-8").splitlines()]
    assert lines == [["undelivered", "undelivered_not_pruned", "OSError"]]


def test_a_cleanup_with_nothing_stored_logs_nothing(env, summarizer, monkeypatch):
    """Most machines never store a summary: the directory is not there."""
    cfg = env.config(summarizer.bin, capture_mode="opt_in")
    env.set_local_state("enabled")
    monkeypatch.setenv("LOOM_HOME", str(env.home))
    monkeypatch.chdir(env.repo)

    assert cli.main(["disable"]) == 0
    processor.run_once(cfg)

    assert not (env.home / "undelivered").exists()
    assert not cfg.log_file.exists() or "undelivered" not in cfg.log_file.read_text("utf-8")
