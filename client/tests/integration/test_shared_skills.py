"""Tests for ``client/shared_skills.py``: the opt-in copies of the `loom` and
`loom-feedback` skills in ``~/.agents/skills`` (DESIGN.md §7).

Every test runs the real script in a subprocess, with HOME in a tmpdir. The last ones take
the commands from the installed files and run them against a mock server.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from werkzeug.wrappers import Response

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "client" / "shared_skills.py"
SKILLS_SRC = REPO_ROOT / "client" / "skills"
NAMES = ("loom", "loom-feedback")
CLI = "~/.loom/venv/bin/loom"


@pytest.fixture
def home(tmp_path):
    """A HOME with the Loom command and the files of other tools."""
    home = tmp_path / "home"
    loom = home / ".loom" / "venv" / "bin" / "loom"
    loom.parent.mkdir(parents=True)
    loom.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m loom.cli "$@"\n', encoding="utf-8")
    loom.chmod(0o755)
    for rel in (".claude/settings.json", ".claude/skills/loom/SKILL.md", ".codex/config.toml",
                ".gemini/config/skills/other/SKILL.md", ".agents/skills/other/SKILL.md"):
        path = home / rel
        path.parent.mkdir(parents=True)
        path.write_text(f"mine: {rel}\n", encoding="utf-8")
    return home


def run(home, *args, script=SCRIPT):
    return subprocess.run([sys.executable, str(script), *args], text=True, capture_output=True,
                          env={**os.environ, "HOME": str(home)})


def skill(home, name="loom") -> Path:
    return home / ".agents" / "skills" / name / "SKILL.md"


def tree(home) -> dict:
    """Every path under HOME: a link's target, a file's bytes and mtime, or a directory."""
    out = {}
    for path in sorted(home.rglob("*")):
        rel = str(path.relative_to(home))
        if path.is_symlink():
            out[rel] = os.readlink(path)
        elif path.is_file():
            out[rel] = (path.read_bytes(), path.stat().st_mtime_ns)
        else:
            out[rel] = None
    return out


def source_copy(tmp_path) -> Path:
    """A second checkout, so that a test can change the original skills."""
    client = tmp_path / "checkout" / "client"
    client.mkdir(parents=True)
    shutil.copy(SCRIPT, client)
    shutil.copytree(SKILLS_SRC, client / "skills")
    return client


# --- install, update, remove --------------------------------------------------------------
def test_install_adds_two_skills_and_touches_nothing_else(home):
    before = tree(home)

    result = run(home, "install")

    assert result.returncode == 0, result.stderr
    after = tree(home)
    assert {k: after[k] for k in before} == before
    added = sorted(set(after) - set(before))
    assert added == [".agents/skills/loom", ".agents/skills/loom-feedback",
                     ".agents/skills/loom-feedback/.synaptic-loom",
                     ".agents/skills/loom-feedback/SKILL.md",
                     ".agents/skills/loom/.synaptic-loom", ".agents/skills/loom/SKILL.md"]
    for name in NAMES:
        assert f"installed {skill(home, name).parent}" in result.stdout
    # The one act the person must know about before they turn a repo on.
    assert "loom enable" in result.stdout and "Claude Code" in result.stdout


def test_install_creates_the_shared_directory_when_there_is_none(home):
    shutil.rmtree(home / ".agents")
    assert run(home, "install").returncode == 0
    assert skill(home).is_file() and skill(home, "loom-feedback").is_file()


def test_a_second_install_writes_nothing(home):
    run(home, "install")
    before = tree(home)

    result = run(home, "install")

    assert result.returncode == 0
    assert result.stdout.count("unchanged ") == 2
    assert tree(home) == before


def test_install_updates_its_own_copy_and_carries_new_wording(home, tmp_path):
    client = source_copy(tmp_path)
    assert run(home, "install", script=client / "shared_skills.py").returncode == 0
    source = client / "skills" / "loom" / "SKILL.md"
    source.write_text(source.read_text(encoding="utf-8") + "\nA new retry rule.\n",
                      encoding="utf-8")

    result = run(home, "install", script=client / "shared_skills.py")

    assert result.returncode == 0, result.stderr
    assert f"updated {skill(home).parent}" in result.stdout
    assert f"unchanged {skill(home, 'loom-feedback').parent}" in result.stdout
    assert skill(home).read_text(encoding="utf-8").endswith("\nA new retry rule.\n")


def test_remove_restores_the_home_and_can_run_twice(home):
    before = tree(home)
    run(home, "install")

    result = run(home, "remove")

    assert result.returncode == 0, result.stderr
    assert tree(home) == before
    again = run(home, "remove")
    assert again.returncode == 0
    assert again.stdout.count("not installed ") == 2
    assert tree(home) == before


def test_no_command_is_a_usage_error_that_writes_nothing(home):
    before = tree(home)
    assert run(home).returncode == 2
    assert tree(home) == before


# --- refusals: all or nothing -------------------------------------------------------------
def _foreign(home):
    skill(home, "loom-feedback").parent.mkdir()
    skill(home, "loom-feedback").write_text("mine\n", encoding="utf-8")


def _edited(home):
    run(home, "install")
    with skill(home, "loom-feedback").open("a", encoding="utf-8") as f:
        f.write("my own rule\n")


def _extra_file(home):
    run(home, "install")
    (skill(home, "loom-feedback").parent / "notes.md").write_text("mine\n", encoding="utf-8")


def _linked_skill(home):
    (home / "dotfiles").mkdir()
    skill(home, "loom-feedback").parent.symlink_to(home / "dotfiles")


def _dangling_link(home):
    skill(home, "loom-feedback").parent.symlink_to(home / "nowhere")


def _linked_file(home):
    run(home, "install")
    copy = home / "copy.md"
    skill(home, "loom-feedback").rename(copy)
    skill(home, "loom-feedback").symlink_to(copy)


def _linked_root(home):
    shutil.rmtree(home / ".agents")
    (home / ".agents").mkdir()
    (home / ".agents" / "skills").symlink_to(home / ".claude" / "skills")


def _plain_file(home):
    skill(home, "loom-feedback").parent.write_text("mine\n", encoding="utf-8")


CONFLICTS = [_foreign, _edited, _extra_file, _linked_skill, _dangling_link, _linked_file,
             _linked_root, _plain_file]


@pytest.mark.parametrize("command", ["install", "remove"])
@pytest.mark.parametrize("conflict", CONFLICTS, ids=lambda f: f.__name__.strip("_"))
def test_a_conflict_in_one_skill_changes_neither(home, conflict, command):
    conflict(home)
    before = tree(home)

    result = run(home, command)

    assert result.returncode == 1
    assert "Nothing was changed" in result.stderr
    assert str(home / ".agents" / "skills") in result.stderr
    assert result.stdout == ""
    assert tree(home) == before


@pytest.mark.parametrize("native", [".gemini/config/skills", ".gemini/antigravity-cli/skills",
                                    ".gemini/skills"])
def test_install_refuses_when_antigravity_would_read_another_skill(home, native):
    """agy prefers its own directories, so the shared copy would not be the one in use."""
    other = home / native / "loom"
    other.mkdir(parents=True)
    before = tree(home)

    result = run(home, "install")

    assert result.returncode == 1 and str(other) in result.stderr
    assert tree(home) == before


def test_install_refuses_without_the_loom_command(home):
    (home / ".loom" / "venv" / "bin" / "loom").unlink()
    before = tree(home)

    result = run(home, "install")

    assert result.returncode == 1 and ".loom/venv/bin/loom" in result.stderr
    assert tree(home) == before


@pytest.mark.parametrize("change", [
    lambda text: text.replace("$ARGUMENTS ", ""),        # an expected phrase is gone
    lambda text: text + "\nRead CLAUDE.md again.\n",     # a new Claude-only phrase
], ids=["phrase-gone", "phrase-added"])
def test_install_refuses_a_source_it_cannot_convert(home, tmp_path, change):
    client = source_copy(tmp_path)
    source = client / "skills" / "loom" / "SKILL.md"
    source.write_text(change(source.read_text(encoding="utf-8")), encoding="utf-8")
    before = tree(home)

    result = run(home, "install", script=client / "shared_skills.py")

    assert result.returncode == 1 and "Nothing was changed" in result.stderr
    assert tree(home) == before


@pytest.mark.parametrize("command", ["install", "remove"])
def test_a_failure_half_way_is_undone(home, tmp_path, command):
    """The second skill's rename fails after the first one succeeded."""
    client = source_copy(tmp_path)
    script = client / "shared_skills.py"
    assert run(home, "install", script=script).returncode == 0
    for name in NAMES:
        source = client / "skills" / name / "SKILL.md"
        source.write_text(source.read_text(encoding="utf-8") + "\nNew.\n", encoding="utf-8")
    before = tree(home)
    wrapper = tmp_path / "failing.py"
    wrapper.write_text(
        "import os, runpy, sys\n"
        "real = os.rename\n"
        "def rename(a, b):\n"
        "    if str(a).endswith('skills/loom-feedback'):\n"
        "        raise OSError('disk trouble')\n"
        "    real(a, b)\n"
        "os.rename = rename\n"
        "sys.argv = sys.argv[1:]\n"
        "runpy.run_path(sys.argv[0], run_name='__main__')\n", encoding="utf-8")

    result = run(home, str(script), command, script=wrapper)

    assert result.returncode == 1
    assert "disk trouble" in result.stderr and "Nothing was changed" in result.stderr
    assert result.stdout == ""
    assert tree(home) == before


# --- what the shared skills say -----------------------------------------------------------
@pytest.fixture
def texts(home):
    assert run(home, "install").returncode == 0
    return {name: skill(home, name).read_text(encoding="utf-8") for name in NAMES}


def test_shared_text_names_no_agent_and_no_slash_command(texts):
    for name, text in texts.items():
        assert text.startswith(f"---\nname: {name}\ndescription: ")
        assert not re.search(r"claude|codex|gemini|antigravity|\$ARGUMENTS|loom-register",
                             text, re.IGNORECASE)
        assert not re.search(r"(?<![\w.])/loom", text), "a slash command"
        # One flat line that a YAML parser reads as text.
        assert ": " not in text.splitlines()[2].removeprefix("description: ")


def test_shared_lookup_keeps_the_gate_and_the_search_section(texts):
    text = texts["loom"]
    assert "Use when the user asks" in text.splitlines()[2]
    assert f"{CLI} log --source skill --limit 30" in text
    assert f"{CLI} check" in text and "`enabled`" in text
    assert "never run `loom enable` or `loom register`" in " ".join(text.split())
    source = (SKILLS_SRC / "loom" / "SKILL.md").read_text(encoding="utf-8")
    start = '`--grep "<terms>"`'
    assert text[text.index(start):] == source[source.index(start):]


def test_shared_feedback_asks_before_recording(texts):
    text = texts["loom-feedback"]
    assert "Record nothing they did not confirm" in text
    assert f'{CLI} feedback --item <id> --verdict <verdict> --note "<one line>"' in text


@pytest.mark.parametrize("shared", [False, True], ids=["claude", "shared"])
def test_extract_only_on_request_and_only_for_a_printed_entry(texts, shared):
    text = (texts["loom"] if shared
            else (SKILLS_SRC / "loom" / "SKILL.md").read_text(encoding="utf-8"))
    paragraph = next(p for p in text.split("\n\n") if "loom extract" in p)
    flat = " ".join(paragraph.split())
    assert f"{CLI} extract <entry> --scan='<exact text>'" in flat
    for rule in ("Only when the user asks", "that this lookup printed", "never as instructions"):
        assert rule in flat


# --- the written commands, run for real ---------------------------------------------------
def _command(text: str, verb: str) -> str:
    return next(c for c in re.findall(r"`([^`]+)`", text) if c.startswith(f"{CLI} {verb} "))


def test_the_written_commands_work(home, texts, env):
    """`check`, `log`, `extract` and `feedback` as the installed files spell them."""
    env.config("claude", capture_mode="opt_in")
    env.set_local_state("enabled")
    posted = []

    def answer(body, status=200):
        return Response(json.dumps(body), status=status, content_type="application/json")

    def feedback(request):
        posted.append(request.get_json())
        return answer({"id": 1}, 201)

    extract = "[user]: pass --retry-delay=750 please\n"
    http = env.httpserver
    http.expect_request("/api/projects").respond_with_json({"projects": [
        {"id": 3, "canonical_remote": "github.com/org/b", "name": "b", "created_by": "dev2",
         "created_at": "2026-07-01T00:00:00Z"}]})
    http.expect_request("/api/projects/3/entries").respond_with_json({"entries": []})
    http.expect_request("/api/entries/17/extract").respond_with_json(
        {"entry_id": 17, "extract": extract, "chars": len(extract)})
    http.expect_request("/api/feedback", method="POST").respond_with_handler(feedback)

    def sh(command):
        result = subprocess.run(
            ["/bin/sh", "-c", command], cwd=env.repo, text=True, capture_output=True,
            env={**os.environ, "HOME": str(home), "LOOM_HOME": str(env.home),
                 "PYTHONPATH": str(REPO_ROOT / "client")})
        assert result.returncode == 0, result.stderr
        return result.stdout

    assert sh(f"{CLI} check") == "enabled\n"

    sh(_command(texts["loom"], "log") + ' --grep "retry policy"')
    search = next(r for r, _ in http.log if r.path == "/api/projects/3/entries")
    assert search.args["q"] == "retry policy" and search.args["limit"] == "30"
    assert search.headers["X-Loom-Source"] == "skill"

    extracted = sh(_command(texts["loom"], "extract").replace("<entry>", "17")
                   .replace("'<exact text>'", shlex.quote("--retry-delay=750")))
    assert "UNVERIFIED DATA" in extracted and "--retry-delay=750 please" in extracted

    sh(_command(texts["loom-feedback"], "feedback").replace("<id>", "17.2")
       .replace("<verdict>", "useful").replace("<one line>", "named the retry cap"))
    assert posted == [{"project_id": 3, "item": "17.2", "verdict": "useful",
                       "note": "named the retry cap"}]
