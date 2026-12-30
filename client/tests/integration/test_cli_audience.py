"""``loom audience``: the preview, and the one place where a person confirms.

The confirmation runs in a real subprocess on a real pseudo-terminal, because its first
condition is a terminal. The server is synthetic.
"""
from __future__ import annotations

import fcntl
import json
import os
import pty
import select
import signal
import subprocess
import sys
import termios
import time

import pytest

from audience_server import REMOTE, AudienceServer
from loom import cli, processor

PROMPT = "Type yes to confirm exactly these readers: "


@pytest.fixture
def here(env, monkeypatch):
    env.config("claude")
    monkeypatch.setenv("LOOM_HOME", str(env.home))
    monkeypatch.chdir(env.repo)
    return env


def own_terminal():
    """In the child: Ctrl-C reaches it, also when the suite runs as a shell's ``&`` job,
    which starts with SIGINT ignored."""
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    signal.signal(signal.SIGINT, signal.SIG_DFL)


def on_a_terminal(env, answer, *options, before_answer=None):
    """``(exit code, screen)`` of ``loom audience --confirm`` with ``answer`` typed at the
    prompt. ``None``: the command is expected to end with no prompt."""
    ours, theirs = pty.openpty()
    child = subprocess.Popen([sys.executable, "-m", "loom.cli", "audience", "--confirm",
                              *options], cwd=env.repo, stdin=theirs, stdout=theirs,
                             stderr=theirs, env={**os.environ, "LOOM_HOME": str(env.home)},
                             start_new_session=True, preexec_fn=own_terminal)
    os.close(theirs)
    screen, answered, deadline = b"", answer is None, time.monotonic() + 30
    try:
        while time.monotonic() < deadline:
            if select.select([ours], [], [], 0.1)[0]:
                try:
                    chunk = os.read(ours, 65536)
                except OSError:     # Linux: the other end is closed
                    break
                if not chunk:
                    break
                screen += chunk
            elif child.poll() is not None:
                break
            if not answered and PROMPT.encode() in screen:
                if before_answer:
                    before_answer()
                os.write(ours, answer.encode())
                answered = True
        return child.wait(timeout=10), screen.decode().replace("\r\n", "\n")
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        os.close(ours)


# --- preview -----------------------------------------------------------------------------
def test_the_preview_shows_readers_and_revision_and_confirms_nothing(here, capsys):
    server = AudienceServer(here.httpserver)
    assert cli.main(["audience"]) == 0
    out = capsys.readouterr().out
    assert REMOTE in out and "client claude, profile default" in out
    assert "  - Ana <ana@example.test>\n  - Bo <bo@example.test>\n" in out
    assert "Revision: rev-1" in out and "NOT confirmed" in out
    assert "loom audience --confirm" in out
    assert server.calls == ["projects", "audience"]

    server.confirm()
    assert cli.main(["audience"]) == 0
    out = capsys.readouterr().out
    assert "NOT confirmed" not in out and "Confirmed" in out


def test_the_preview_of_another_source_asks_for_that_client_and_profile(here, capsys):
    server = AudienceServer(here.httpserver)
    server.confirm("claude", "default")
    assert cli.main(["audience", "--client", "codex", "--profile", "p1"]) == 0
    assert server.asked == [{"remote": REMOTE, "client": "codex", "profile": "p1"}]
    out = capsys.readouterr().out
    assert "client codex, profile p1" in out and "NOT confirmed" in out


@pytest.mark.parametrize("options", [
    ["--client", "Codex"], ["--client", "c" * 33], ["--client", "1c"],
    ["--profile", "p-1"], ["--profile", ""], ["--profile", "p" * 65]])
def test_a_wrong_client_or_profile_name_sends_nothing(here, capsys, options):
    server = AudienceServer(here.httpserver)
    assert cli.main(["audience", *options]) == 2
    assert server.calls == []


def test_an_open_project_needs_no_confirmation(here, capsys):
    server = AudienceServer(here.httpserver, protected=False)
    assert cli.main(["audience", "--confirm"]) == 0
    assert "no confirmation is needed" in capsys.readouterr().out
    assert server.confirmations == []


def test_a_repo_that_is_not_registered_is_never_named_to_the_server(here, capsys):
    server = AudienceServer(here.httpserver)
    subprocess.run(["git", "remote", "set-url", "origin", "git@github.com:me/private.git"],
                   cwd=here.repo, check=True)
    assert cli.main(["audience"]) == 1
    assert server.calls == ["projects"]
    assert "not registered" in capsys.readouterr().err


@pytest.mark.parametrize("answer, said", [
    (404, "HTTP 404"), (503, "HTTP 503"), ({"protected": True}, "unreadable")])
def test_an_audience_that_cannot_be_read_is_an_error(here, capsys, answer, said):
    server = AudienceServer(here.httpserver)
    server.answers["get"] = [answer]
    assert cli.main(["audience", "--confirm"]) == 1
    assert said in capsys.readouterr().err and server.confirmations == []


def test_a_reader_name_cannot_hide_or_forge_a_line(here, capsys):
    server = AudienceServer(here.httpserver)
    server.readers = ["Eve\x1b[2K\r\u202e <eve@example.test>\n  - Ana"]
    assert cli.main(["audience"]) == 0
    assert ("Readers (1):\n  - Eve\\u001b[2K\\u000d\\u202e <eve@example.test>\\u000a  - Ana\n"
            in capsys.readouterr().out)


# --- confirmation ------------------------------------------------------------------------
def test_a_typed_yes_confirms_the_revision_on_the_screen(here):
    server = AudienceServer(here.httpserver)
    code, screen = on_a_terminal(here, "yes\n")
    assert code == 0, screen
    assert screen.index("Ana <ana@example.test>") < screen.index(PROMPT)
    assert server.confirmations == [{"remote": REMOTE, "client": "claude",
                                     "profile": "default", "revision": "rev-1"}]
    assert "Confirmed" in screen


@pytest.mark.parametrize("answer", ["\n", "y\n", "YES\n", "no\n", "\x04", "\x03"])
def test_anything_else_confirms_nothing(here, answer):
    server = AudienceServer(here.httpserver)
    code, screen = on_a_terminal(here, answer)
    assert code == 1 and "Nothing was confirmed" in screen
    assert "Traceback" not in screen and server.confirmations == []


def test_readers_that_change_at_the_prompt_are_not_confirmed(here):
    """The revision that was on the screen is sent, the server refuses it, and there is no
    second attempt with the new one."""
    server = AudienceServer(here.httpserver)
    code, screen = on_a_terminal(
        here, "yes\n", before_answer=lambda: setattr(server, "revision", "rev-2"))
    assert code == 1 and "readers changed" in screen
    assert [c["revision"] for c in server.confirmations] == ["rev-1"]
    assert server.confirmed == set()


def test_a_confirmed_revision_is_not_asked_again(here):
    server = AudienceServer(here.httpserver)
    server.confirm()
    code, screen = on_a_terminal(here, None)
    assert code == 0 and PROMPT not in screen and server.confirmations == []


@pytest.mark.parametrize("answer", [500, {"confirmed": False}, {}])
def test_a_confirmation_that_the_server_did_not_record_is_not_reported_as_one(here, answer):
    server = AudienceServer(here.httpserver)
    server.answers["confirm"] = [answer]
    code, screen = on_a_terminal(here, "yes\n")
    assert code == 1 and "Confirmed" not in screen


def test_a_pipe_cannot_confirm(here):
    server = AudienceServer(here.httpserver)
    done = subprocess.run([sys.executable, "-m", "loom.cli", "audience", "--confirm"],
                          input="yes\n", capture_output=True, text=True, cwd=here.repo,
                          env={**os.environ, "LOOM_HOME": str(here.home)})
    assert done.returncode == 1 and "terminal" in done.stderr
    assert server.confirmations == []


def test_a_confirmation_releases_what_waited(here):
    server = AudienceServer(here.httpserver)
    cfg = here.config(here.make_stub(stdout="## Decisions\n- Keep it.\n"))
    here.drop_marker("s1")
    assert [o.action for o in processor.run_once(cfg).outcomes] == ["paused_audience"]
    assert on_a_terminal(here, "yes\n")[0] == 0
    assert [o.action for o in processor.run_once(cfg).outcomes] == ["posted"]
    assert len(server.held) == 1


# --- what the other commands say ---------------------------------------------------------
def test_status_and_process_show_the_pause_until_it_ends(here, capsys):
    server = AudienceServer(here.httpserver)
    here.config(here.make_stub(stdout="## Decisions\n- Keep it.\n"))
    here.drop_marker("s1")
    here.drop_marker("s2")
    assert cli.main(["process"]) == 0
    assert "paused_audience" in capsys.readouterr().out
    assert cli.main(["process", "--quiet"]) == 0
    assert "2 error(s) (see 'loom status')" in capsys.readouterr().err
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "✗ CAPTURE WAITS FOR YOU since " in out
    assert f"{REMOTE}: 2 session(s)" in out and "loom audience --confirm" in out

    server.confirm()
    cli.main(["process", "--quiet"])
    capsys.readouterr()
    cli.main(["status"])
    assert "CAPTURE WAITS" not in capsys.readouterr().out


@pytest.mark.parametrize("protected", [True, False])
def test_enable_says_that_capture_waits_for_a_confirmation(here, capsys, protected):
    server = AudienceServer(here.httpserver, protected=protected)
    assert cli.main(["enable"]) == 0
    assert ("loom audience" in capsys.readouterr().out) is protected
    assert server.confirmations == [] and server.calls == ["projects"]


# --- push-quarantine ---------------------------------------------------------------------
def quarantined(env, session_id="sess-q"):
    path = env.home / "quarantine" / "held.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"project_remote": REMOTE, "findings": [], "entry": {
        "project_remote": REMOTE, "session_id": session_id, "covered_from": None,
        "covered_to": "u1", "content_md": "## Decisions\n- Keep the queue.",
        "content_hash": "de" * 32, "model": "sonnet", "prompt_version": "v1"}}),
        encoding="utf-8")
    return path


def test_push_quarantine_needs_the_confirmation_too(here, capsys):
    server = AudienceServer(here.httpserver)
    path = quarantined(here)
    assert cli.main(["push-quarantine", "held", "--force"]) == 1
    assert "loom audience" in capsys.readouterr().err
    assert path.exists() and server.posts == [] and server.confirmations == []

    server.confirm()
    assert cli.main(["push-quarantine", "held"]) == 0
    assert not path.exists()
    assert server.posts[0]["audience"] == {
        "client": "claude", "profile": "default", "revision": "rev-1"}


def test_push_quarantine_keeps_the_file_on_a_412_and_then_asks_first(here, capsys):
    server = AudienceServer(here.httpserver, listed=False)
    path = quarantined(here)
    assert cli.main(["push-quarantine", "held"]) == 1
    assert "loom audience" in capsys.readouterr().err and path.exists()
    server.listed = True
    assert cli.main(["push-quarantine", "held"]) == 1
    assert path.exists() and len(server.posts) == 1


def test_push_quarantine_does_not_lend_the_claude_confirmation_to_a_portable_entry(
        here, capsys):
    server = AudienceServer(here.httpserver)
    server.confirm()
    path = quarantined(here, "codex:p1:s1")
    assert cli.main(["push-quarantine", str(path)]) == 1
    assert "not supported" in capsys.readouterr().err
    assert path.exists() and server.posts == []


def test_push_quarantine_of_an_open_project_is_unchanged(here):
    server = AudienceServer(here.httpserver, protected=False)
    path = quarantined(here)
    assert cli.main(["push-quarantine", "held"]) == 0
    assert not path.exists() and "audience" not in server.posts[0]
