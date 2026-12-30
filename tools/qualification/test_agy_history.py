"""Offline history diagnostic of ``agy``: ``tools/probe_agy_history.py``.

Opt-in, outside the default suite:

    PYTHONPATH="$PWD/client:$PWD" python -m pytest tools/qualification/test_agy_history.py

A shell script stands in for the client, except in the last test, which runs the installed
``agy`` in the same sandbox with an empty profile. No test signs in or sends a prompt.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
import probe_agy_history as probe  # noqa: E402

TOOL = TOOLS / "probe_agy_history.py"
DOC = TOOLS.parent / "docs" / "qualification" / "agy-history.md"
macos = pytest.mark.skipif(sys.platform != "darwin", reason="needs macOS sandbox-exec")

# From the brief: replay, identity, time, stdin is not history, isolation controls.
HISTORY = {"replay", "replay-schema", "message-id", "message-time"}
NOT_HISTORY = {"stream-json", "resume-and-fork"}
ISOLATION = {"customizations", "plugins", "tools"}
# Recorded by hand from agy 1.6.5 in an empty profile, before the tool existed.
OBSERVED = {"load-offered": "yes", "unknown-method": "-32601 Method not found",
            "load-without-id": "-32602 Missing sessionId",
            "load-synthetic-id": "-32000 Authentication required", "replayed-updates": "0"}

FAKE = r"""#!/bin/sh
[ "$1" = --version ] && echo 9.9.9
[ "$*" = "acp --disable-telemetry" ] || exit 0
@START@
say() { echo "{\"jsonrpc\":\"2.0\",\"id\":$id,$1}"; }
while read -r line; do
  id=$(printf '%s' "$line" | /usr/bin/sed 's/.*"id": \([0-9]*\).*/\1/')
  case "$line" in
    *'"initialize"'*) say '"result":{"agentCapabilities":{"loadSession":true}}' ;;
    *'"session/load"'*'"sessionId"'*) @LOAD@ ;;
    *'"session/load"'*) say '"error":{"code":-32602,"message":"Missing sessionId"}' ;;
    *'"session/list"'*) say '"error":{"code":-32000,"message":"Authentication required"}' ;;
    *) say '"error":{"code":-32601,"message":"Method not found: x"}' ;;
  esac
done
"""
REFUSED = """say '"error":{"code":-32000,"message":"Authentication required"}'"""


@pytest.fixture
def fake(tmp_path):
    def make(load: str = REFUSED, start: str = "") -> Path:
        path = tmp_path / "agy"
        path.write_text(FAKE.replace("@LOAD@", load).replace("@START@", start))
        path.chmod(0o755)
        return path
    return make


def reviewed(**observed: str) -> dict:
    sources: dict[str, str] = {}
    for claim in probe.CLAIMS:
        for source, text in claim.quotes:
            sources[source] = sources.get(source, "") + text + "\n"
        for source, _ in claim.absent:
            sources.setdefault(source, "")
    return {"version": "1.6.5", "sha256": probe.base.REVIEWED_SHA256, "sources": sources,
            "observed": OBSERVED | observed}


def rows(report: dict) -> dict:
    return {row["need"]: row for row in report["rows"]}


def test_every_gap_of_the_brief_is_reported_and_history_stays_blocked():
    report = probe.assess(reviewed())
    assert set(rows(report)) == HISTORY | NOT_HISTORY | ISOLATION
    assert report["history"] == "blocked" and report["capture"] == "disabled"
    assert all(row["missing"].strip() for row in report["rows"])
    assert "proven" not in {row["status"] for row in report["rows"]}


def test_a_live_stream_is_never_counted_as_history():
    found = rows(probe.assess(reviewed()))
    assert {need for need, row in found.items() if row["status"] == "not-history"} == NOT_HISTORY


@pytest.mark.parametrize("change", [
    {"load-synthetic-id": "-32002 other text"},     # it looked for the session: no sign-in needed
    {"load-synthetic-id": "result"},
    {"replayed-updates": "3"},
    {"load-offered": "no"},
])
def test_a_different_answer_reopens_the_review_of_the_replay(change):
    report = probe.assess(reviewed(**change))
    assert rows(report)["replay"]["status"] == "unverified"
    assert report["history"] == "blocked"


@pytest.mark.parametrize("field, value", [("version", "1.6.6"), ("sha256", "0" * 64)])
def test_the_review_does_not_carry_over_to_another_build(field, value):
    report = probe.assess(reviewed() | {field: value})
    assert {row["status"] for row in report["rows"]} == {"unverified"}


def test_a_time_on_the_replayed_messages_reopens_the_review():
    evidence = reviewed()
    evidence["sources"]["changelog"] += "Added a `timestamp` to `agent_message_chunk` updates.\n"
    assert rows(probe.assess(evidence))["message-time"]["status"] == "unverified"


@macos
def test_the_probe_tells_apart_no_method_bad_input_and_no_sign_in(fake):
    assert probe.collect(fake())["observed"] == OBSERVED


def test_the_probe_has_no_call_that_signs_in_or_sends_a_prompt():
    sent = [method for method, _ in probe.CALLS.values()]
    assert set(sent) == {"initialize", "loom/unknown", "session/load", "session/list"}
    assert probe.CALLS["load-synthetic-id"][1]["sessionId"] == (
        "00000000-0000-4000-8000-000000000000")


@macos
def test_updates_are_counted_and_their_text_never_reaches_the_report(fake):
    update = """echo '{"jsonrpc":"2.0","method":"session/update","params":{"t":"SECRET"}}'; """
    refusal = """say '"error":{"code":-32050,"message":"SECRET /Users/someone"}'"""
    evidence = probe.collect(fake(load=update + refusal))
    assert evidence["observed"]["replayed-updates"] == "1"
    assert evidence["observed"]["load-synthetic-id"] == "-32050 other text"
    report = probe.assess(evidence)
    assert "SECRET" not in json.dumps(report) + probe.markdown(report)


@macos
def test_nothing_is_left_after_the_probe(fake, tmp_path, monkeypatch):
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(probe.tempfile, "tempdir", str(temp))
    mark = f"317.{uuid.uuid4().int % 10**12:012d}"
    probe.collect(fake(start=f"/bin/sleep {mark} &"))
    assert list(temp.iterdir()) == []
    assert subprocess.run(["/usr/bin/pgrep", "-f", mark], capture_output=True).returncode == 1


@macos
def test_a_client_that_does_not_answer_is_not_a_result(fake, tmp_path, monkeypatch, capsys):
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(probe.tempfile, "tempdir", str(temp))
    monkeypatch.setattr(probe.base, "TIMEOUT", 0.5)
    assert probe.main(["--binary", str(fake(load=":"))]) == 2
    assert capsys.readouterr().out == "" and list(temp.iterdir()) == []


def test_without_isolation_the_client_is_never_run(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(probe.base, "SANDBOX", tmp_path / "absent")
    binary = tmp_path / "agy"
    binary.write_text(f"#!/bin/sh\ntouch '{tmp_path}/ran'\n")
    binary.chmod(0o755)
    assert probe.main(["--binary", str(binary)]) == 2
    assert not (tmp_path / "ran").exists() and "sandbox-exec" in capsys.readouterr().err


def test_the_recorded_result_has_every_gap_and_observation():
    recorded = DOC.read_text()
    assert "1.6.5" in recorded and "BLOCKED" in recorded
    for words in [*(f"`{need}`" for need in HISTORY | NOT_HISTORY | ISOLATION),
                  *OBSERVED, *OBSERVED.values()]:
        assert words in recorded


@macos
@pytest.mark.skipif(not shutil.which("agy"), reason="agy is not installed")
def test_the_installed_client_offline(tmp_path):
    done = subprocess.run([sys.executable, str(TOOL), "--json"], capture_output=True, text=True,
                          timeout=120, env=os.environ | {"TMPDIR": str(tmp_path)})
    assert done.returncode == 1, done.stderr
    report = json.loads(done.stdout)
    if not report["reviewed"]:
        pytest.skip(f"agy {report['version']} is not the reviewed build")
    assert report["observed"] == OBSERVED
    assert "unverified" not in {row["status"] for row in report["rows"]}
    assert list(tmp_path.iterdir()) == []
