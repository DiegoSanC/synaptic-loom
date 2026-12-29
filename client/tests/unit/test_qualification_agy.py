"""Offline qualification of ``agy`` (Antigravity CLI): ``tools/qualify_agy.py``.

Gates R1 and R2 of ``changes/2026-12-29-portable-client.md``. No test runs the real ``agy``:
a shell script stands in for it, and it prints what it was given so a test can look at it.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[3] / "tools" / "qualify_agy.py"
_spec = importlib.util.spec_from_file_location("qualify_agy", TOOL)
qualify = importlib.util.module_from_spec(_spec)
sys.modules["qualify_agy"] = qualify
_spec.loader.exec_module(qualify)

# Copied from the release-gate table of the change (R1) and from "Additional executors" in
# contract/FLAGS.md (R2), not from the tool.
R1 = {"recorded-session", "location", "format-version", "turn-id", "time", "project-directory",
      "open-turns", "compaction", "copied-turns", "account-change"}
R2 = {"stdin-text", "no-tools", "no-file-access", "no-network", "no-hooks", "no-plugins",
      "no-project-instructions", "neutral-directory", "separate-profiles", "own-session",
      "sign-in-failure", "quota-failure", "no-silent-fallback"}

FAKE = r"""#!/bin/sh
case "$*" in
  --version) echo 9.9.9 ;;
  "acp --disable-telemetry")
    while read -r line; do
      id=$(printf '%s' "$line" | /usr/bin/sed 's/.*"id": \([0-9]*\).*/\1/')
      echo "{\"jsonrpc\":\"2.0\",\"id\":$id,\"result\":{\"echo\":$line}}"
    done ;;
  --help)
    echo "FILES=$(ls -A . | wc -l | tr -d ' '),$(ls -A "$HOME" | wc -l | tr -d ' ')"
    env
    (echo x > "@OUTSIDE@/escaped") 2>/dev/null && echo WROTE_OUTSIDE
    /usr/bin/nc -v -w 1 -z 127.0.0.1 9 2>&1 ;;
  *) echo "ARGS=$*" ;;
esac
"""


@pytest.fixture
def fake(tmp_path):
    def make(script: str = FAKE) -> Path:
        path = tmp_path / "agy"
        path.write_text(script.replace("@OUTSIDE@", str(tmp_path)))
        path.chmod(0o755)
        return path
    return make


def reviewed(**changed: str) -> dict:
    """Evidence of the reviewed build that holds every quotation the review relies on."""
    sources: dict[str, str] = {}
    for claim in qualify.CLAIMS:
        for source, text in claim.quotes:
            sources[source] = sources.get(source, "") + text + "\n"
    sources.update(changed)
    return {"version": qualify.REVIEWED_VERSION, "sha256": qualify.REVIEWED_SHA256,
            "sources": sources}


def needs(report: dict, gate: str) -> dict:
    return {n["need"]: n for n in report["gates"][gate]["needs"]}


def test_every_requirement_is_reported_under_its_own_gate():
    report = qualify.assess(reviewed())
    assert set(needs(report, "R1")) == R1
    assert set(needs(report, "R2")) == R2


def test_the_reviewed_build_is_blocked_on_both_gates_with_the_missing_proof():
    report = qualify.assess(reviewed())
    assert report["reviewed"] is True and report["qualified"] is False
    assert [report["gates"][g]["status"] for g in ("R1", "R2")] == ["blocked", "blocked"]
    for gate in ("R1", "R2"):
        for need in needs(report, gate).values():
            assert need["status"] in ("partial", "missing", "against")
            assert need["missing"].strip()


@pytest.mark.parametrize("statuses, expected", [
    ([], "blocked"),
    (["proven", "proven"], "passed"),
    (["proven", "partial"], "blocked"),
    (["proven", "missing"], "blocked"),
    (["proven", "against"], "blocked"),
    (["proven", "unverified"], "blocked"),
])
def test_a_gate_passes_only_when_every_proof_is_there(statuses, expected):
    assert qualify.gate_status(statuses) == expected


@pytest.mark.parametrize("change", [{"version": "1.6.6"}, {"sha256": "0" * 64}])
def test_the_review_does_not_carry_over_to_another_build(change):
    report = qualify.assess({**reviewed(), **change})
    assert report["reviewed"] is False and report["qualified"] is False
    assert {n["status"] for g in ("R1", "R2") for n in needs(report, g).values()} == {
        "unverified"}


def test_a_quotation_that_is_gone_is_not_repeated_as_evidence():
    report = qualify.assess(reviewed(changelog="nothing"))
    assert needs(report, "R2")["quota-failure"]["status"] == "unverified"
    assert needs(report, "R2")["quota-failure"]["evidence"] == []


def test_a_new_option_reopens_the_review_of_what_was_absent():
    evidence = reviewed()
    evidence["sources"]["help"] += "\n  --no-tools   Run without tools\n"
    need = needs(qualify.assess(evidence), "R2")["no-tools"]
    assert need["status"] == "unverified" and "--no-tools" in need["missing"]


def test_quotations_match_across_the_line_wraps_of_the_guides():
    evidence = reviewed()
    evidence["sources"] = {k: v.replace(" ", "\n    ") for k, v in evidence["sources"].items()}
    assert needs(qualify.assess(evidence), "R1")["location"]["status"] == "partial"


# Require the real sandbox on macOS. Every platform checks refusal without it.
if sys.platform == "darwin":
    def test_the_client_gets_an_empty_profile_and_none_of_the_environment(fake, tmp_path, monkeypatch):
        monkeypatch.setenv("GEMINI_API_KEY", "synthetic-key")
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
        seen = qualify.collect(fake())["sources"]["help"]
        assert "FILES=0,0" in seen
        variables = {line.split("=", 1)[0] for line in seen.splitlines() if "=" in line}
        assert variables - {"FILES", "PWD", "SHLVL", "_", "OLDPWD", "exit"} == {
            "HOME", "TMPDIR", "PATH", "TERM", "AGY_CLI_DISABLE_AUTO_UPDATE"}
        home = next(line[5:] for line in seen.splitlines() if line.startswith("HOME="))
        assert home != os.path.expanduser("~")
        assert not Path(home).exists()          # removed at the end


    def test_the_client_cannot_write_outside_the_profile_or_open_a_connection(fake, tmp_path):
        seen = qualify.collect(fake())["sources"]["help"]
        assert "WROTE_OUTSIDE" not in seen and not (tmp_path / "escaped").exists()
        assert "Operation not permitted" in seen


    def test_no_command_can_start_a_model_or_a_sign_in(fake):
        sources = qualify.collect(fake())["sources"]
        asked = {line[5:] for text in sources.values() for line in text.splitlines()
                 if line.startswith("ARGS=")}
        assert asked == {"acp --help", "conversations --help", "login --help", "usage --help",
                         "login --status", "changelog"}
        methods = [json.loads(sources[f"acp/{m}"])["result"]["echo"]["method"]
                   for m in ("initialize", "session-list")]
        assert methods == ["initialize", "session/list"]
        assert len([name for name in sources if name.startswith("acp/")]) == 2


    def test_a_client_that_hangs_stops_the_check(fake, monkeypatch):
        monkeypatch.setattr(qualify, "TIMEOUT", 0.5)
        started = time.monotonic()
        with pytest.raises(qualify.CannotCheck, match="no answer"):
            qualify.collect(fake("#!/bin/sh\nsleep 30\n"))
        assert time.monotonic() - started < 10


    def test_command_line_reports_a_blocked_client_and_exits_1(fake):
        done = subprocess.run([sys.executable, str(TOOL), "--binary", str(fake()), "--json"],
                              capture_output=True, text=True, timeout=60)
        assert done.returncode == 1, done.stderr
        report = json.loads(done.stdout)
        assert (report["client"], report["version"], report["qualified"]) == ("agy", "9.9.9", False)


def test_without_isolation_the_client_is_never_run(fake, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(qualify, "SANDBOX", tmp_path / "absent")
    ran = tmp_path / "ran"
    binary = fake(f"#!/bin/sh\ntouch '{ran}'\necho 1.6.5\n")
    assert qualify.main(["--binary", str(binary)]) == 2
    assert not ran.exists() and "sandbox-exec" in capsys.readouterr().err


def test_an_absent_client_is_not_a_result(tmp_path, capsys):
    assert qualify.main(["--binary", str(tmp_path / "agy")]) == 2
    assert capsys.readouterr().out == ""


def test_the_text_report_keeps_the_gates_apart():
    text = qualify.markdown(qualify.assess(reviewed()))
    r1, r2 = text.split("## R1", 1)[1].split("## R2", 1)
    assert "`turn-id`" in r1 and "`turn-id`" not in r2
    assert "`no-tools`" in r2 and "`no-tools`" not in r1
    assert "NOT QUALIFIED" in text


def test_the_recorded_report_covers_every_requirement():
    recorded = (TOOL.parents[1] / "docs" / "qualification" / "agy.md").read_text()
    assert "1.6.5" in recorded and "NOT QUALIFIED" in recorded
    assert [need for need in sorted(R1 | R2) if f"`{need}`" not in recorded] == []
