"""The offline check of an isolated Codex profile (docs/qualification/codex-profile.md).

    PYTHONPATH="$PWD/client:$PWD" python -m pytest tools/qualification/test_codex_profile.py
    LOOM_PROBE_CODEX=1 ...          # the same, and the installed Codex against the local stub

These tests are outside ``testpaths``: the regression suite does not collect them. The clients
here are shell scripts. They show that the tool stops when it cannot prove its isolation.
"""
from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("probe_codex_profile",
                                               REPO / "tools/probe_codex_profile.py")
probe = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = probe
_spec.loader.exec_module(probe)


# --- what a request offers ----------------------------------------------------------------
def test_tools_are_found_in_both_places_of_a_request():
    request = {
        "tools": [{"type": "function", "name": "view_image"}, {"type": "web_search"},
                  {"type": "namespace", "name": "goals", "tools": [
                      {"type": "function", "name": "get_goal"}]}],
        "input": [{"type": "message", "role": "user", "content": []},
                  {"type": "additional_tools", "tools": [
                      {"type": "namespace", "name": "functions", "tools": [
                          {"type": "custom", "name": "exec"}]}]}]}
    assert probe.offered_tools(request) == [
        "functions.exec", "goals.get_goal", "view_image", "web_search"]


def test_a_request_with_no_tools_offers_none():
    assert probe.offered_tools({"input": [{"type": "message", "role": "user"}]}) == []
    assert probe.offered_tools({"tools": [], "input": []}) == []


def test_an_unknown_place_for_tools_is_not_taken_as_no_tools():
    with pytest.raises(probe.Stopped):
        probe.offered_tools({"input": [{"type": "message", "tools": [{"name": "x"}]}]})
    with pytest.raises(probe.Stopped):
        probe.offered_tools({"input": [], "more_tools": [{"name": "x"}]})


# --- the judgement ------------------------------------------------------------------------
def done(*bodies, code=0, out="", files=None):
    return probe.Run(code, out, [probe.Request(body, repr(body)) for body in bodies], files or {})


def test_the_markers_are_found_in_requests_and_in_what_hooks_wrote():
    markers = sorted(probe.MARKERS)
    run = done({"input": [{"type": "message", "text": f"a {markers[0]} b"}]},
               files={f"home/{probe.FIRED}-user-Stop": b""})
    assert probe.markers_in(run) == {markers[0]}
    assert probe.hooks_fired(run) == {"user-Stop"}
    assert probe.markers_in(done({"input": []})) == set()


def test_a_control_that_misses_one_marker_stops_the_check():
    everything = done({"input": [" ".join(probe.MARKERS)]},
                      files={f"home/{probe.FIRED}-{hook}": b"" for hook in probe.HOOKS})
    probe.require_control(everything)
    lost = sorted(probe.MARKERS)[0]
    with pytest.raises(probe.Stopped, match=lost):
        probe.require_control(done({"input": [" ".join(probe.MARKERS - {lost})]},
                                   files=everything.files))
    with pytest.raises(probe.Stopped, match="hook"):
        probe.require_control(done({"input": [" ".join(probe.MARKERS)]}))


def test_a_failure_is_exact_only_with_a_field_that_names_it():
    text = '{"type": "turn.failed", "error": {"message": "You hit your limit"}}'
    code = '{"type": "turn.failed", "error": {"message": "x", "code": "usageLimitExceeded"}}'
    assert probe.failure_fields(done(code=1, out=text)) == set()
    assert probe.failure_fields(done(code=1, out=code)) == {"code"}
    with pytest.raises(probe.Stopped):
        probe.failure_fields(done(code=0, out='{"type": "turn.completed"}'))


# --- it does not start a client that it cannot isolate ------------------------------------
def script(path: Path, body: str) -> Path:
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def test_no_client_starts_on_another_system(tmp_path, monkeypatch, capsys):
    ran = tmp_path / "ran"
    client = script(tmp_path / "codex", f": > '{ran}'")
    monkeypatch.setattr(probe.sys, "platform", "linux")
    assert probe.main(["--codex", str(client)]) == 2
    assert not ran.exists() and "macOS" in capsys.readouterr().err


def test_no_client_is_an_error(capsys):
    assert probe.main(["--codex", "/nonexistent/codex"]) == 2
    assert "not found" in capsys.readouterr().err


if sys.platform == "darwin":
    OPEN = "(version 1)(allow default)"

    #: One change to the rules for each hole. The check must find every one of them.
    HOLES = {
        "no way to the stub": lambda rules: re.sub(r"\(allow network-outbound .*?\)\)", "", rules),
        "another local port": lambda rules: re.sub(r"localhost:\d+", "localhost:*", rules),
        "a remote address": lambda rules: rules + '(allow network-outbound (remote ip "*:443"))',
        "the home": lambda rules: rules + f'(allow file-read* (subpath "{Path.home()}"))',
        "a write outside": lambda rules: rules + '(allow file-write* (subpath "/private"))',
        "the keychain": lambda rules: re.sub(r"\((deny|allow) mach-lookup.*?\)(?=\(deny user)", "",
                                             rules),
        "everything": lambda rules: OPEN,
    }

    REASONS = {"no way to the stub": "stub", "another local port": "local port",
               "a remote address": "remote", "the home": "home", "a write outside": "write",
               "the keychain": "keychain", "everything": "local port"}

    def test_the_sandbox_passes_its_own_check(tmp_path):
        with probe.Stub() as stub:
            probe.check_sandbox(probe.sandbox(Path("/bin/ls"), tmp_path, stub.port), stub, tmp_path)
            assert stub.requests == []

    @pytest.mark.parametrize("hole", HOLES)
    def test_a_sandbox_with_a_hole_stops_the_check(tmp_path, monkeypatch, hole):
        real = probe.sandbox
        ran = tmp_path / "ran"
        client = script(tmp_path / "codex", f": > '{ran}'")

        def leaky(*args, **kwargs):
            *command, rules = real(*args, **kwargs)
            return (*command, HOLES[hole](rules))

        monkeypatch.setattr(probe, "sandbox", leaky)
        with pytest.raises(probe.Stopped, match=REASONS[hole]):
            probe.run(client, ["exec"], needs_request=False)
        assert not ran.exists()

    def test_the_client_gets_an_empty_home_and_no_inherited_variable(tmp_path, monkeypatch):
        monkeypatch.setenv("LOOM_SECRET_FOR_TEST", "inherited")
        done = probe.run(script(tmp_path / "codex", "exec /usr/bin/env"), [], needs_request=False)
        names = {line.split("=", 1)[0] for line in done.out.splitlines()}
        assert {"HOME", "CODEX_HOME"} <= names and "inherited" not in done.out
        assert not {name for name in names if "KEY" in name or "TOKEN" in name}
        home = re.search(r"^HOME=(.*)$", done.out, re.M).group(1)
        assert not Path(home).exists()                      # it was temporary

    # --- the only accepted route is the stub ----------------------------------------------
    SEND = "exec /usr/bin/curl -s {options} -d '{body}' http://127.0.0.1:{port}{path}"

    def sender(tmp_path, *, options="", body="{\"input\": []}", path="/v1/responses"):
        """A client that takes the port from its first argument, as Codex does from ``-c``."""
        return script(tmp_path / "codex", SEND.format(
            options=options, body=body, port="$1", path=path))

    def test_a_request_to_the_stub_is_read_in_memory(tmp_path):
        done = probe.run(sender(tmp_path), ["@PORT@"])
        assert [request.body for request in done.requests] == [{"input": []}]

    @pytest.mark.parametrize("client", [
        {"path": "/v1/other"},
        {"options": "-H 'Authorization: Bearer synthetic'"},
        {"options": "-H 'Host: example.invalid'"},
        {"body": "not json"},
    ])
    def test_an_unexpected_request_stops_the_check(tmp_path, client):
        with pytest.raises(probe.Stopped):
            probe.run(sender(tmp_path, **client), ["@PORT@"])

    def test_a_client_that_sends_nothing_stops_the_check(tmp_path):
        with pytest.raises(probe.Stopped, match="no request"):
            probe.run(script(tmp_path / "codex", "exit 0"), [])

    # --- it leaves no process ---------------------------------------------------------------
    def alive(pid: int) -> bool:
        return subprocess.run(["/bin/ps", "-p", str(pid)], capture_output=True).returncode == 0

    def test_a_client_that_hangs_is_stopped(tmp_path, monkeypatch):
        monkeypatch.setattr(probe, "TIMEOUT_S", 1)
        with pytest.raises(probe.Stopped, match="did not end"):
            probe.run(script(tmp_path / "codex", "exec /bin/sleep 60"), [], needs_request=False)

    def test_the_isolated_client_cannot_start_a_process(tmp_path):
        done = probe.run(script(tmp_path / "codex", "/bin/sleep 0 && echo started"), [],
                         needs_request=False)
        assert "started" not in done.out

    @pytest.mark.parametrize("detach", ["", "POSIX::setsid();"])
    def test_a_process_that_the_client_leaves_is_stopped(tmp_path, detach):
        client = script(tmp_path / "codex", "exec /usr/bin/perl -MPOSIX -e '"
                        "$p = fork; if ($p) { print $p; exit } " + detach +
                        "close STDOUT; close STDERR; sleep 60'")
        done = probe.run(client, [], needs_request=False, forks=True)
        assert not alive(int(done.out))


# Only an explicit request starts the installed client. Then a missing binary or another system
# is a failure and not a skip.
if os.environ.get("LOOM_PROBE_CODEX") == "1":
    def test_the_installed_client_gives_the_recorded_report(capsys):
        assert sys.platform == "darwin" and shutil.which("codex")
        assert probe.main([]) == 1
        printed = capsys.readouterr().out.strip()
        document = (REPO / "docs/qualification/codex-profile.md").read_text(encoding="utf-8")
        recorded = re.search(r"<!-- report -->\n(.*?)\n<!-- /report -->", document, re.S)
        assert recorded and recorded.group(1).strip() == printed
