"""Offline compatibility check of lookup and feedback for the three clients that can use
them: Claude Code, Codex and Google Antigravity CLI (docs/CLIENT-COMPATIBILITY.md).

It runs the two real installers in a temporary HOME, then looks for the skills where each
client looks. It never starts a client: ``ROOTS`` and the frontmatter limits are the
documented evidence, and the document says where each one comes from.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
CLI = "~/.loom/venv/bin/loom"
SHARED = {"loom", "loom-feedback"}
AGENTS = ".agents/skills"
# The user-level skill directories of each client, under HOME.
ROOTS = {
    "claude": (".claude/skills",),
    "codex": (".codex/skills", AGENTS),
    "antigravity": (".gemini/config/skills", ".gemini/antigravity-cli/skills",
                    ".gemini/skills", AGENTS),
}


class Machine:
    def __init__(self, env, home: Path):
        self.env, self.home = env, home
        loom = home / ".loom" / "venv" / "bin" / "loom"
        loom.parent.mkdir(parents=True)
        loom.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m loom.cli "$@"\n',
                        encoding="utf-8")
        loom.chmod(0o755)

    def run(self, *argv, ok=True) -> str:
        """One command with nothing of the developer's own configuration in reach."""
        inherited = {k: v for k, v in os.environ.items()
                     if not k.startswith(("LOOM_", "CODEX_", "GEMINI_", "CLAUDE"))}
        result = subprocess.run(
            [str(a) for a in argv], cwd=self.env.repo, text=True, capture_output=True,
            env={**inherited, "HOME": str(self.home), "LOOM_HOME": str(self.env.home),
                 "PYTHONPATH": str(REPO_ROOT / "client"), "LOOM_SKIP_VENV": "1",
                 "LOOM_SKIP_GITLEAKS": "1", "LOOM_SKIP_TRIGGER": "1"})
        assert not ok or result.returncode == 0, result.stderr
        return result.stdout

    def loom(self, *argv) -> str:
        return self.run(sys.executable, "-m", "loom.cli", *argv)

    def install(self) -> None:
        self.run("bash", REPO_ROOT / "client" / "install.sh", "--yes")
        self.shared("install")

    def shared(self, command: str) -> None:
        self.run(sys.executable, REPO_ROOT / "client" / "shared_skills.py", command)

    def skills(self, client: str) -> dict[str, list[Path]]:
        """Skill name -> every SKILL.md that ``client`` finds for it."""
        found: dict[str, list[Path]] = {}
        for root in ROOTS[client]:
            for path in sorted((self.home / root).glob("*/SKILL.md")):
                found.setdefault(path.parent.name, []).append(path)
        return found

    def consent(self) -> bytes | None:
        path = self.env.home / "projects_local.json"
        return path.read_bytes() if path.exists() else None


@pytest.fixture
def machine(env, tmp_path) -> Machine:
    env.config("claude", capture_mode="opt_in")
    env.register_projects()
    return Machine(env, tmp_path / "home")


# --- discovery and packaging --------------------------------------------------------------
@pytest.mark.parametrize("client, names", [
    ("claude", SHARED | {"loom-register"}),
    ("codex", SHARED),
    ("antigravity", SHARED),
])
def test_each_client_finds_each_skill_once(machine, client, names):
    assert machine.skills(client) == {}

    machine.install()

    found = machine.skills(client)
    assert set(found) == names
    assert all(len(paths) == 1 for paths in found.values()), found


@pytest.mark.parametrize("client", ROOTS)
def test_the_frontmatter_is_within_the_strictest_known_limits(machine, client):
    """Those of the validator that Codex ships with its skill-creator skill."""
    machine.install()
    for name in SHARED:
        [path] = machine.skills(client)[name]
        opening, block, body = path.read_text(encoding="utf-8").split("---\n", 2)
        fields = dict(line.split(": ", 1) for line in block.splitlines())
        assert opening == "" and body.strip()
        assert set(fields) == {"name", "description"}
        assert fields["name"] == name and re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", name)
        assert 0 < len(fields["description"]) <= 1024
        assert not re.search(r"[<>]|: | #", fields["description"])


def test_every_client_is_given_the_same_commands(machine):
    machine.install()

    def commands(client):
        text = "".join(machine.skills(client)[name][0].read_text(encoding="utf-8")
                       for name in sorted(SHARED)).replace(" $ARGUMENTS", "")
        return {c for c in re.findall(r"`([^`]+)`", text) if c.startswith(f"{CLI} ")}

    expected = {
        f"{CLI} check",
        f"{CLI} log --source skill --limit 30",
        f"{CLI} extract <entry> --scan='<exact text>'",
        f'{CLI} feedback --item <id> --verdict <verdict> --note "<one line>"',
        f"{CLI} stats",
    }
    assert {client: commands(client) for client in ROOTS} == dict.fromkeys(ROOTS, expected)


def test_remove_takes_the_skills_from_codex_and_antigravity_only(machine):
    machine.install()
    claude = {p: p.read_bytes() for [p] in machine.skills("claude").values()}

    machine.shared("remove")

    assert machine.skills("codex") == machine.skills("antigravity") == {}
    assert {p: p.read_bytes() for [p] in machine.skills("claude").values()} == claude
    assert not (machine.home / ".codex").exists() and not (machine.home / ".gemini").exists()


# --- consent ------------------------------------------------------------------------------
@pytest.mark.parametrize("state, answer", [
    (None, "registered_undecided"), ("disabled", "disabled"), ("enabled", "enabled")])
def test_no_step_changes_the_consent(machine, state, answer):
    """Install, look up, record feedback, remove: the person's decision stays as it was."""
    http = machine.env.httpserver
    http.expect_request("/api/projects/1/entries").respond_with_json({"entries": []})
    http.expect_request("/api/feedback", method="POST").respond_with_json({"id": 1}, status=201)
    if state:
        machine.env.set_local_state(state)
    before = machine.consent()

    steps = [machine.install,
             lambda: machine.loom("log", "--source", "skill", "--grep", "retry"),
             lambda: machine.loom("feedback", "--item", "17.2", "--verdict", "useful",
                                  "--note", "named the cap"),
             lambda: machine.shared("remove")]
    for step in steps:
        step()
        assert machine.consent() == before
        assert machine.loom("check") == f"{answer}\n"


@pytest.mark.parametrize("state", [None, "disabled"])
def test_nothing_is_captured_without_consent_after_an_install(machine, state):
    if state:
        machine.env.set_local_state(state)
    machine.install()
    machine.env.drop_marker()

    machine.loom("process")

    log = (machine.env.home / "log" / "processor.log").read_text(encoding="utf-8")
    assert "dropped_not_enabled" in log
    assert {r.method for r, _ in machine.env.httpserver.log} == {"GET"}
    assert machine.env.state() == {}
