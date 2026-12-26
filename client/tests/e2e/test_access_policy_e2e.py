"""`loom register` against a server whose policy hides a project (D27), across the REAL
boundary: a live ``uvicorn server.app:app`` that found a server plugin as an installed
distribution, and the real ``loom`` CLI as a subprocess, run inside a git repository.

Every expected value is a literal.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys

import pytest
from test_phase2_e2e import Server, _adduser, _free_port, _git_repo

pytestmark = pytest.mark.e2e

# User 1 reaches no project.
PLUGIN = """
from server import access

class Policy:
    name, version = "example", 1

    def scope(self, conn, user_id, action):
        return access.only(())

def register(app):
    access.use(Policy())
"""


@pytest.fixture
def server(tmp_path, monkeypatch):
    site = tmp_path / "site"
    dist_info = site / "example_plugin-0.1.dist-info"
    dist_info.mkdir(parents=True)
    (site / "example_plugin.py").write_text(PLUGIN)
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: example-plugin\nVersion: 0.1\n")
    (dist_info / "entry_points.txt").write_text(
        "[loom.server_plugins]\nexample = example_plugin:register\n")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(    # inherited by uvicorn
        [str(site), *filter(None, [os.environ.get("PYTHONPATH")])]))
    db = tmp_path / "server" / "loom.db"
    db.parent.mkdir()
    live = Server(db, _free_port())    # waits until it answers
    yield live
    live.terminate()


def test_registering_a_hidden_remote_prints_the_refusal_and_enables_nothing(tmp_path, server):
    db = tmp_path / "server" / "loom.db"
    token = _adduser(db, "dev1")
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO projects (canonical_remote, name, created_at) VALUES "
                     "('github.com/example-group/phase2-e2e', 'hidden-name', "
                     "'2026-01-01T00:00:00Z')")
    conn.close()
    repo = _git_repo(tmp_path / "repo")    # its origin is that remote
    home = tmp_path / "loom_home"
    home.mkdir()
    (home / "config.json").write_text(json.dumps(
        {"server_url": server.url, "token": token, "capture_mode": "opt_in"}))

    def loom(*args):
        done = subprocess.run([sys.executable, "-m", "loom.cli", *args], cwd=repo,
                              env={**os.environ, "LOOM_HOME": str(home)},
                              capture_output=True, text=True, timeout=60)
        return done.returncode, done.stdout, done.stderr

    assert loom("register") == (
        1, "", "Server error: HTTP 422 remote_not_available: This remote cannot be registered "
               "with your account. Ask an administrator of this server.\n")

    assert not (home / "projects_local.json").exists()
    assert loom("check")[1].split()[0] == "not_registered"
