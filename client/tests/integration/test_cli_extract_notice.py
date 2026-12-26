"""D22 — a developer is told, where they already look, that the server keeps extracts.

The notice names the projects this machine captures whose listing says
``store_extracts: true``: `loom enable` and `loom register` say it when they enable one,
`loom status` and `loom doctor` (which `install.sh --update` runs, so an existing install
sees it on its first update) list them in a ``⚠`` row, never among the healthy ones: doctor
prints it last, so an update ends with it, and its exit status does not change. A project
switched off, or a server from before D22 (no key), produces no notice.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from werkzeug.wrappers import Response

from loom import cli, projects_local
from loom.config import Config

REMOTE = "github.com/org/b"
OTHER = "github.com/org/c"
NOTICE = "keeps the redacted conversation"
REPO_ROOT = Path(__file__).resolve().parents[3]


def _project(remote, pid=3, **flags):
    return {"id": pid, "canonical_remote": remote, "name": remote.rsplit("/", 1)[-1],
            "created_by": "dev2", "created_at": "2026-07-01T00:00:00Z", **flags}


def _json(body, status=200):
    return Response(json.dumps(body), status=status, content_type="application/json")


def _serve(env, monkeypatch, projects, *, capture_mode="opt_in"):
    env.config("claude", capture_mode=capture_mode)
    monkeypatch.setenv("LOOM_HOME", str(env.home))
    monkeypatch.chdir(env.repo)
    env.httpserver.expect_request("/api/projects", method="GET").respond_with_handler(
        lambda r: _json({"projects": projects}))
    env.httpserver.expect_request("/api/health", method="GET").respond_with_json(
        {"status": "ok", "version": "0.1.0"})


@pytest.mark.parametrize("flags, told", [({"store_extracts": True}, True),
                                         ({"store_extracts": False}, False),
                                         ({}, False)],
                         ids=["on", "off", "server-before-D22"])
def test_enable_says_so_when_the_project_keeps_extracts(env, monkeypatch, capsys, flags, told):
    _serve(env, monkeypatch, [_project(REMOTE, **flags)])

    assert cli.main(["enable"]) == 0

    assert (NOTICE in capsys.readouterr().out) is told


def test_register_of_a_new_project_says_so(env, monkeypatch, capsys):
    _serve(env, monkeypatch, [])
    env.httpserver.expect_request("/api/projects", method="POST").respond_with_json(
        {"id": 3, "canonical_remote": REMOTE, "name": "b", "store_extracts": True},
        status=201)

    assert cli.main(["register"]) == 0

    assert NOTICE in capsys.readouterr().out


def test_status_and_doctor_name_the_captured_projects_that_keep_extracts(
        env, monkeypatch, capsys):
    _serve(env, monkeypatch, [_project(REMOTE, store_extracts=True),
                              _project(OTHER, pid=4, store_extracts=True),
                              _project("github.com/org/d", pid=5, store_extracts=False)])
    cfg = Config.load()
    for remote in (REMOTE, "github.com/org/d"):          # org/c is not enabled here
        projects_local.set_state(cfg, remote, projects_local.ENABLED)
    assert cli.main(["enable"]) == 0                       # fills the registry cache
    capsys.readouterr()

    cli.main(["status"])
    status = capsys.readouterr().out
    cli.main(["doctor"])
    doctor = capsys.readouterr().out

    for out in (status, doctor):
        [line] = [ln for ln in out.splitlines() if NOTICE in ln]
        assert line.startswith("⚠ "), line
        assert REMOTE in line
        assert OTHER not in line and "org/d" not in line


def test_nothing_is_said_when_no_captured_project_keeps_extracts(env, monkeypatch, capsys):
    _serve(env, monkeypatch, [_project(REMOTE, store_extracts=False)])
    assert cli.main(["enable"]) == 0
    capsys.readouterr()

    cli.main(["status"])
    cli.main(["doctor"])

    assert NOTICE not in capsys.readouterr().out


def test_register_of_a_registered_project_says_so(env, monkeypatch, capsys):
    # Before `_serve`'s listing: the mock answers with the first handler that matches.
    env.httpserver.expect_request("/api/projects", method="GET",
                                  query_string={"remote": REMOTE}).respond_with_json(
        {"project": _project(REMOTE, store_extracts=True)})
    _serve(env, monkeypatch, [])

    assert cli.main(["register"]) == 0

    assert NOTICE in capsys.readouterr().out


@pytest.mark.parametrize("flag, told", [(True, True), (False, False)], ids=["on", "off"])
def test_register_that_loses_the_race_says_so_from_the_conflict(
        env, monkeypatch, capsys, flag, told):
    _serve(env, monkeypatch, [])
    env.httpserver.expect_request("/api/projects", method="POST").respond_with_json(
        {"error": "already_registered",
         "project": {"id": 3, "canonical_remote": REMOTE, "name": "b", "store_extracts": flag},
         "registered_by": "dev3", "registered_at": "2026-07-01T00:00:00Z"}, status=409)

    assert cli.main(["register"]) == 0

    assert (NOTICE in capsys.readouterr().out) is told


def test_in_legacy_mode_every_registered_project_that_keeps_extracts_is_named(
        env, monkeypatch, capsys):
    _serve(env, monkeypatch, [_project(REMOTE, store_extracts=True),
                              _project(OTHER, pid=4, store_extracts=False)],
           capture_mode=None)
    cli.main(["doctor"])        # refreshes nothing; status reads the cache below
    doctor = capsys.readouterr().out
    (env.home / "projects_cache.json").write_text(json.dumps({
        "fetched_at": "2999-01-01T00:00:00Z",
        "projects": [_project(REMOTE, store_extracts=True),
                     _project(OTHER, pid=4, store_extracts=False)]}), encoding="utf-8")
    cli.main(["status"])
    status = capsys.readouterr().out

    for out in (status, doctor):
        [line] = [ln for ln in out.splitlines() if NOTICE in ln]
        assert line.startswith("⚠ "), line
        assert REMOTE in line and OTHER not in line


# --------------------------------------------------------------------------- #
# An install that had a project enabled before D22                             #
# --------------------------------------------------------------------------- #
def _enabled_before_d22(env, monkeypatch, **flags):
    """The project was enabled while the server knew no extracts (nothing was said then);
    the server has been updated since and lists it with ``flags``."""
    env.set_local_state("enabled", REMOTE)
    _serve(env, monkeypatch, [_project(REMOTE, **flags)])


def _rows(out):
    return [ln for ln in out.splitlines() if ln[:2] in ("✓ ", "⚠ ", "✗ ")]


def test_doctor_ends_its_rows_with_the_warning_and_keeps_its_exit_status(
        env, monkeypatch, capsys):
    _enabled_before_d22(env, monkeypatch, store_extracts=True)
    rc = cli.main(["doctor"])
    out = capsys.readouterr().out

    row = _rows(out)[-1]
    assert row.startswith("⚠ session extracts: ") and NOTICE in row and REMOTE in row, out

    # The same install with the project switched off: no row, and the same verdict.
    env.httpserver.clear()
    _enabled_before_d22(env, monkeypatch, store_extracts=False)
    off_rc = cli.main(["doctor"])
    off = capsys.readouterr().out
    assert NOTICE not in off
    assert rc == off_rc
    assert _rows(out)[:-1] == _rows(off)
    assert out.splitlines()[-1] == off.splitlines()[-1]


def test_status_warns_before_the_routine_sections(env, monkeypatch, capsys):
    _enabled_before_d22(env, monkeypatch, store_extracts=True)
    (env.home / "projects_cache.json").write_text(json.dumps({
        "fetched_at": "2999-01-01T00:00:00Z",
        "projects": [_project(REMOTE, store_extracts=True)]}), encoding="utf-8")

    assert cli.main(["status"]) == 0

    lines = capsys.readouterr().out.splitlines()
    [at] = [i for i, ln in enumerate(lines) if NOTICE in ln]
    assert lines[at].startswith("⚠ session extracts: ") and REMOTE in lines[at]
    assert at < next(i for i, ln in enumerate(lines) if ln.startswith("Pending markers"))


def _update(env, tmp_path):
    """``install.sh --yes --update`` from a local checkout, over an install whose CLI is the
    real one. HOME and LOOM_HOME are temporary and the scheduler step is skipped, so
    nothing outside them is written."""
    git_env = {**os.environ, "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "t@x",
               "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "t@x"}
    origin, work, home = tmp_path / "origin", tmp_path / "work", tmp_path / "userhome"
    home.mkdir()
    for rel in ("client/install.sh", "client/hooks", "client/skills", "client/timer", "prompts"):
        src, dst = REPO_ROOT / rel, origin / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, dst) if src.is_dir() else shutil.copyfile(src, dst)
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "mini"]):
        subprocess.run(["git", *args], cwd=origin, check=True, env=git_env)
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True, env=git_env)

    loom = env.home / "venv" / "bin" / "loom"
    loom.parent.mkdir(parents=True)
    loom.write_text(f"#!/bin/sh\nPYTHONPATH='{REPO_ROOT / 'client'}' "
                    f"exec '{sys.executable}' -m loom.cli \"$@\"\n", encoding="utf-8")
    loom.chmod(0o755)
    return subprocess.run(
        ["bash", str(work / "client" / "install.sh"), "--yes", "--update"],
        env={**git_env, "HOME": str(home), "LOOM_HOME": str(env.home),
             "LOOM_SKIP_VENV": "1", "LOOM_SKIP_GITLEAKS": "1", "LOOM_SKIP_TRIGGER": "1"},
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", timeout=180)


def test_update_ends_with_the_warning_on_an_install_that_captured_before_d22(
        env, monkeypatch, tmp_path):
    _enabled_before_d22(env, monkeypatch, store_extracts=True)

    proc = _update(env, tmp_path)

    # stdout and stderr together, as a terminal shows them: after the notice there is only
    # doctor's blank line and its one-line verdict.
    lines = proc.stdout.splitlines()
    assert any("Running the doctor" in ln for ln in lines), proc.stdout
    [at] = [i for i, ln in enumerate(lines) if NOTICE in ln]
    assert lines[at].startswith("⚠ session extracts: ") and REMOTE in lines[at]
    assert len(lines) - at == 3 and lines[at + 1] == "", proc.stdout


@pytest.mark.parametrize("flags", [{"store_extracts": False}, {}],
                         ids=["off", "server-before-D22"])
def test_update_says_nothing_when_no_extract_is_kept(env, monkeypatch, tmp_path, flags):
    _enabled_before_d22(env, monkeypatch, **flags)

    proc = _update(env, tmp_path)

    assert "Running the doctor" in proc.stdout and "token valid" in proc.stdout, proc.stdout
    assert NOTICE not in proc.stdout


# --------------------------------------------------------------------------- #
# Doctor when the server's listing cannot be read                              #
# --------------------------------------------------------------------------- #
def _unreachable(env):
    config = json.loads((env.home / "config.json").read_text(encoding="utf-8"))
    config["server_url"] = "http://127.0.0.1:9"          # the discard port: refused
    (env.home / "config.json").write_text(json.dumps(config), encoding="utf-8")


def _cache(env, *projects):
    (env.home / "projects_cache.json").write_text(json.dumps({
        "fetched_at": "2026-07-01T00:00:00Z", "projects": list(projects)}), encoding="utf-8")


@pytest.mark.parametrize("broken", ["unreachable", "token-rejected", "listing-fails"])
def test_doctor_warns_from_the_cached_listing_when_the_server_gives_none(
        env, monkeypatch, capsys, broken):
    _enabled_before_d22(env, monkeypatch, store_extracts=True)
    _cache(env, _project(REMOTE, store_extracts=True), _project(OTHER, 4, store_extracts=True))
    if broken == "unreachable":
        _unreachable(env)
    else:
        env.httpserver.clear()
        env.httpserver.expect_request("/api/health").respond_with_json(
            {"status": "ok", "version": "0.1.0"})
        env.httpserver.expect_request("/api/projects").respond_with_json(
            {"error": "x"}, status=401 if broken == "token-rejected" else 500)

    cli.main(["doctor"])

    out = capsys.readouterr().out
    row = _rows(out)[-1]
    assert row.startswith("⚠ session extracts") and NOTICE in row and REMOTE in row, out
    assert "cached listing" in row, "the row must say it is not the server's own answer"
    assert OTHER not in row, "org/c is not enabled here"


@pytest.mark.parametrize("cached", [None, [_project(REMOTE, store_extracts=False)]],
                         ids=["no-cache", "off-in-the-cache"])
def test_doctor_says_nothing_offline_when_the_cache_names_no_project(
        env, monkeypatch, capsys, cached):
    _enabled_before_d22(env, monkeypatch, store_extracts=True)
    if cached is not None:
        _cache(env, *cached)
    _unreachable(env)

    cli.main(["doctor"])

    assert NOTICE not in capsys.readouterr().out


def test_doctor_believes_the_server_and_not_the_cache_when_it_answers(
        env, monkeypatch, capsys):
    _enabled_before_d22(env, monkeypatch, store_extracts=False)
    _cache(env, _project(REMOTE, store_extracts=True))

    cli.main(["doctor"])

    assert NOTICE not in capsys.readouterr().out


@pytest.mark.parametrize("content", [
    b"\xff\xfe not UTF-8",
    b'{"fetched_at": "2026-07-01T00:00:00Z", "projects": [',
    b'{"fetched_at": 20260701, "projects": []}',
    b'{"fetched_at": "2026-07-01T00:00:00Z", "projects": {"3": "b"}}',
    b'{"fetched_at": "2026-07-01T00:00:00Z", "projects": '
    b'[null, {"canonical_remote": ["b"], "store_extracts": true}]}',
], ids=["not-utf-8", "cut-short", "date-is-a-number", "projects-is-an-object", "odd-projects"])
def test_an_unreadable_cache_never_stops_doctor(env, monkeypatch, capsys, content):
    """Every other row is what the operator came for when the server is down."""
    _enabled_before_d22(env, monkeypatch, store_extracts=True)
    (env.home / "projects_cache.json").write_bytes(content)
    _unreachable(env)

    rc = cli.main(["doctor"])

    out = capsys.readouterr().out
    assert rc == 1 and "check(s) failed." in out, out
    assert "✗ server /api/health unreachable" in out
    assert NOTICE not in out


@pytest.mark.parametrize("now_on", [False, True], ids=["switched-off", "switched-on"])
def test_doctor_offline_repeats_the_last_answer_the_server_gave_it(
        env, monkeypatch, capsys, now_on):
    """The cached listing is older than the change. Doctor saw the change on its last run, so
    its next run, with the server down, must not say the opposite."""
    _enabled_before_d22(env, monkeypatch, store_extracts=now_on)
    _cache(env, _project(REMOTE, store_extracts=not now_on))
    cli.main(["doctor"])
    assert (NOTICE in capsys.readouterr().out) is now_on

    _unreachable(env)
    cli.main(["doctor"])

    assert (NOTICE in capsys.readouterr().out) is now_on


def test_a_cache_that_cannot_be_written_never_stops_doctor(env, monkeypatch, capsys):
    _enabled_before_d22(env, monkeypatch, store_extracts=True)
    (env.home / "projects_cache.json").mkdir()

    cli.main(["doctor"])

    out = capsys.readouterr().out
    assert NOTICE in _rows(out)[-1] and "cached listing" not in out, out
