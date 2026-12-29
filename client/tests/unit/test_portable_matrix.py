"""The seven install combinations (A1 to A7) with synthetic sources.

The Claude Code column is the real, unchanged processor with a stub ``claude``; the other two
are the offline engine with synthetic readers and executors. This proves the core only: no
row here says that a released Codex or Antigravity works.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest

from loom import processor
from loom.api_client import ApiClient
from loom.config import Config
from loom.portable import ExecutorError
from test_portable import NINE, SUMMARY, Executor, World, turns

REMOTE = "example.test/org/a"
ROWS = {
    "A1": ("claude",), "A2": ("codex",), "A3": ("antigravity",),
    "A4": ("claude", "codex"), "A5": ("claude", "antigravity"),
    "A6": ("codex", "antigravity"), "A7": ("claude", "codex", "antigravity"),
}


def script(path: Path, body: str) -> Path:
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


class Install:
    """One home. Posts go through the real ``ApiClient`` to a local HTTP server."""

    def __init__(self, base: Path, httpserver, monkeypatch, clients):
        base.mkdir()
        self.world = World(base / "loom")
        self.bodies: list[bytes] = []
        self.ran = base / "ran"
        binaries = base / "bin"
        binaries.mkdir()
        for name in ("claude", "codex", "agy"):
            script(binaries / name, f"echo {name} >> '{self.ran}'; exit 1")
        monkeypatch.setenv("PATH", str(binaries), prepend=":")

        prefix = f"/{base.name}"
        hashes: set[str] = set()

        def entries(request):
            from werkzeug import Response
            self.bodies.append(request.get_data())
            key = json.loads(self.bodies[-1])["content_hash"]
            known = key in hashes
            hashes.add(key)
            return Response("{}", status=409 if known else 201, mimetype="application/json")

        httpserver.expect_request(f"{prefix}/api/entries").respond_with_handler(entries)
        httpserver.expect_request(f"{prefix}/api/projects").respond_with_json(
            {"projects": [{"canonical_remote": REMOTE}]})
        url = httpserver.url_for(prefix)
        self.world.server = ApiClient(url, "t")

        repo = base / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin",
                        f"https://{REMOTE}.git"], check=True)
        reply = base / "reply.md"
        reply.write_text(SUMMARY, encoding="utf-8")
        self.legacy = Config(
            loom_home=self.world.home, server_url=url, token="t", prompt_version="v4",
            prompt_path=self.world.home / "prompt.md", sweep_settle_s=0,
            sweep_transcripts_root=base / "transcripts",
            claude_bin=str(script(base / "claude-stub", f"cat > /dev/null; cat '{reply}'")))
        self.has_claude = "claude" in clients
        if self.has_claude:
            transcript = base / "transcripts" / "x" / "s1.jsonl"
            transcript.parent.mkdir(parents=True)
            transcript.write_text(json.dumps({
                "type": "user", "uuid": "t1", "cwd": str(repo),
                "timestamp": "2026-12-29T09:01:00Z",
                "message": {"role": "user", "content": "turn 1"}}) + "\n", encoding="utf-8")
        self.sources = {c: self.world.add(c) for c in clients if c != "claude"}
        for source in self.sources.values():
            source.reader.put(turns(1, 1))

    def pass_(self):
        """One scheduled moment: the processor of today, then the engine."""
        actions = []
        if self.has_claude:
            actions += [("claude", o.action) for o in processor.run_once(self.legacy).outcomes]
        report = self.world.engine.run_once()
        return actions + [(o.session_id.split(":")[0], o.action) for o in report.outcomes]

    def posted(self):
        return [json.loads(b)["session_id"] for b in self.bodies]


@pytest.fixture
def install(tmp_path, httpserver, monkeypatch):
    return lambda clients, name="home": Install(tmp_path / name, httpserver, monkeypatch,
                                                clients)


@pytest.mark.parametrize("row", ROWS)
def test_each_installed_client_is_captured_once_with_its_own_executor(install, row):
    clients = ROWS[row]
    home = install(clients)
    assert home.pass_() == [(c, "posted") for c in clients]
    assert home.pass_() == []
    assert home.posted() == ["s1" if c == "claude" else f"{c}:p1:s1" for c in clients]
    assert len({json.loads(b)["content_hash"] for b in home.bodies}) == len(clients)
    assert all(len(s.executor.inputs) == 1 for s in home.sources.values())
    assert not home.ran.exists()            # no client executable of the machine ever ran


@pytest.mark.parametrize("row", ["A4", "A5", "A6", "A7"])
def test_quota_of_one_does_not_stop_the_others(install, row):
    clients = ROWS[row]
    home = install(clients)
    stopped = next(iter(home.sources))
    home.sources[stopped].executor.reply = ExecutorError("quota")
    assert home.pass_() == [(c, "paused_quota" if c == stopped else "posted")
                            for c in clients]


def test_a7_one_source_is_removed_and_two_continue(install):
    home = install(ROWS["A7"])
    home.world.engine.sweep()
    [marker] = home.world.files(home.sources["codex"], "queue")
    before = marker.read_bytes()
    home.world.sources.remove(home.sources["codex"])
    assert home.pass_() == [("claude", "posted"), ("antigravity", "posted")]
    assert marker.read_bytes() == before


def _legacy_files(home: Path) -> dict[str, str]:
    """Every file outside ``sources/``, with the clock readings taken out."""
    clock = re.compile(r"\d{4}-\d\d-\d\dT[\d:.]+Z?")
    return {str(p.relative_to(home)): clock.sub("<time>", p.read_text(encoding="utf-8"))
            for p in sorted(home.rglob("*"))
            if p.is_file() and p.relative_to(home).parts[0] != "sources"}


def test_the_claude_code_profile_keeps_its_files_hashes_and_posted_bytes(install):
    alone, together = install(ROWS["A1"], "alone"), install(ROWS["A7"], "together")
    together.world.engine.run_once()            # the engine has state before the first pass
    together.bodies.clear()
    processor.run_once(alone.legacy)
    processor.run_once(together.legacy)
    clock = re.compile(rb'timestamp: \\"[^"]*\\"')
    assert [clock.sub(b"", b) for b in alone.bodies] == [
        clock.sub(b"", b) for b in together.bodies] != []

    def files(home):
        text = json.dumps(_legacy_files(home.world.home))
        text = text.replace(str(home.world.home.parent), "<base>")
        return re.sub(r'(stat_(?:dev|ino|mtime_ns|size)\\+": )\d+', r"\1N", text)

    assert files(alone) == files(together)


def test_the_engine_changes_no_file_outside_its_directory(install):
    home = install(ROWS["A7"])
    processor.run_once(home.legacy)
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns)
              for p in home.world.home.rglob("*") if p.is_file()
              and p.relative_to(home.world.home).parts[0] != "sources"}
    home.world.engine.run_once()
    after = {p: (p.read_bytes(), p.stat().st_mtime_ns)
             for p in home.world.home.rglob("*") if p.is_file()
             and p.relative_to(home.world.home).parts[0] != "sources"}
    assert after == before


def test_no_product_module_loads_the_engine():
    """Nothing installed can select it: only a Python caller can build one."""
    code = ("import sys, loom.cli, loom.processor, loom.plugin_runner, loom.curate;"
            "print([m for m in sys.modules if 'portable' in m])")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         check=True, env={"PYTHONPATH": str(Path(processor.__file__).parents[1]),
                                          "PATH": "/usr/bin:/bin"})
    assert out.stdout.strip() == "[]"


def test_a_real_connection_failure_is_a_kept_delivery(tmp_path):
    world = World(tmp_path / "loom")
    world.server = ApiClient("http://127.0.0.1:9", "t")
    codex = world.add(executor=Executor("codex"))
    codex.reader.put(turns(1, 1), idle_since=NINE - timedelta(hours=1))
    assert world.run() == [("kept_network_error", "server unreachable")]
