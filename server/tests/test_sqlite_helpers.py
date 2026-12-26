"""`server/start.sh` and `server/backup.sh` serve SQLite only (DESIGN.md D28, §6.5).

Both scripts are run as real bash processes, in a HOME, a working directory and a TMPDIR
that live in tmp_path. Nothing in them is imported or mocked. Every database is synthetic.

A refused run must leave the whole of tmp_path exactly as it was. Its Python interpreter is
a tripwire that writes a file there, so a refusal that comes after Python fails too.
"""
import io
import os
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import tarfile
import time
import urllib.request
from pathlib import Path

import pytest

SERVER = Path(__file__).resolve().parents[1]
BACKUP_NAME = re.compile(r"loom-\d{8}T\d{6}\.\d{6}Z\.db")
SECRET = "SYNTHETIC-MARKER-7f3a"

COMMANDS = [("start.sh",), ("backup.sh",), ("backup.sh", "--every", "1h"),
            ("backup.sh", "--export"), ("backup.sh", "--bogus")]

# (the setting at fault, the environment that holds it)
REFUSED = [
    ("LOOM_DATABASE_URL", {"LOOM_DATABASE_URL": f"postgresql://loom:{SECRET}@127.0.0.1:1/loom"}),
    ("LOOM_DATABASE_URL", {"LOOM_DATABASE_URL": ""}),
    ("LOOM_DATABASE_URL", {"LOOM_DATABASE_URL": " \t"}),
    # An explicit, valid SQLite selection does not excuse the URL: it is a conflict.
    ("LOOM_DATABASE_URL", {"LOOM_DATABASE_URL": f"postgres://{SECRET}@127.0.0.1:1/loom",
                           "LOOM_DB_BACKEND": "sqlite", "LOOM_DB": "/nonexistent/loom.db"}),
    ("LOOM_DB_BACKEND", {"LOOM_DB_BACKEND": "postgresql"}),
    ("LOOM_DB_BACKEND", {"LOOM_DB_BACKEND": ""}),
    ("LOOM_DB_BACKEND", {"LOOM_DB_BACKEND": " "}),
    ("LOOM_DB_BACKEND", {"LOOM_DB_BACKEND": "SQLite"}),
    ("LOOM_DB_BACKEND", {"LOOM_DB_BACKEND": "sqlite "}),
    ("LOOM_DB_BACKEND", {"LOOM_DB_BACKEND": SECRET, "LOOM_DB": "/nonexistent/loom.db"}),
    ("LOOM_DB", {"LOOM_DB": ""}),
    ("LOOM_DB", {"LOOM_DB": " \t\n "}),
    ("LOOM_DB", {"LOOM_DB": f"postgresql://loom:{SECRET}@127.0.0.1:1/loom"}),
    ("LOOM_DB", {"LOOM_DB": f"sqlite:///tmp/{SECRET}.db", "LOOM_DB_BACKEND": "sqlite"}),
    ("LOOM_DB", {"LOOM_DB": f"\n  scheme://{SECRET}"}),
]


def _env(tmp_path: Path, **settings: str) -> dict:
    """The caller's environment without any Loom setting, confined to tmp_path."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("LOOM_")}
    for name in ("home", "cwd", "tmp"):
        (tmp_path / name).mkdir(exist_ok=True)
    env.update(HOME=str(tmp_path / "home"), TMPDIR=str(tmp_path / "tmp"),
               LOOM_SERVER_PY=sys.executable)
    env.update(settings)
    return env


def _run(tmp_path: Path, env: dict, script: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(SERVER / script), *args], env=env,
                          cwd=tmp_path / "cwd", capture_output=True, timeout=60)


def _make_db(path: Path, *rows: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE t (x TEXT)")
    conn.executemany("INSERT INTO t (x) VALUES (?)", [(r,) for r in rows])
    for table in ("users", "projects", "entries"):   # backup.sh refuses a copy without them
        conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()
    return path


def _rows(path: Path) -> list[str]:
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    try:
        return sorted(r[0] for r in conn.execute("SELECT x FROM t"))
    finally:
        conn.close()


def _tree(root: Path) -> dict:
    """Every path under root with its mode, its modification time and its content."""
    found = {}
    for path in [root, *root.rglob("*")]:
        stat = path.lstat()
        found[str(path)] = (stat.st_mode, stat.st_mtime_ns,
                            path.read_bytes() if path.is_file() else None)
    return found


def _tripwire(tmp_path: Path) -> str:
    fake = tmp_path / "tripwire-python"
    fake.write_text(f'#!/bin/sh\necho called >"{tmp_path}/python-was-called"\nexit 97\n')
    fake.chmod(0o755)
    return str(fake)


# --------------------------------------------------------------------------- #
# Refusals                                                                     #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("used", [False, True], ids=["empty-home", "used-home"])
@pytest.mark.parametrize("command", COMMANDS, ids=" ".join)
@pytest.mark.parametrize("setting, settings", REFUSED,
                         ids=[f"{name}-{i}" for i, (name, _) in enumerate(REFUSED)])
def test_a_setting_that_is_not_sqlite_is_refused_before_anything_happens(
        tmp_path, setting, settings, command, used):
    env = _env(tmp_path, LOOM_SERVER_PY=_tripwire(tmp_path), **settings)
    if used:
        # What an earlier SQLite deployment leaves: a stale database, its backup, a log and
        # a pidfile. The pid is alive, so a script that reads it says "already running".
        state = tmp_path / "home" / ".loom-server"
        _make_db(state / "loom.db", "stale")
        _make_db(state / "backups" / "loom-20200101T000000.000000Z.db", "older")
        (state / "uvicorn.pid").write_text(f"{os.getpid()}\n")
        (state / "uvicorn.log").write_text("an earlier run\n")
    before = _tree(tmp_path)

    done = _run(tmp_path, env, *command)

    assert done.returncode == 1, (done.returncode, done.stdout, done.stderr)
    assert _tree(tmp_path) == before
    assert done.stdout == b""
    error = done.stderr.decode()
    assert error.startswith(f"{command[0]}: {setting} "), error
    assert error.count("\n") == 1, error
    assert re.search(r"docs/(DATABASE|POSTGRES-BACKUP)\.md", error), error
    assert SECRET not in error and "://" not in error, error


@pytest.mark.parametrize("command", COMMANDS, ids=" ".join)
@pytest.mark.parametrize("setting, settings", [
    (name, settings) for name, settings in REFUSED if SECRET in "".join(settings.values())])
def test_a_refusal_keeps_the_value_private_under_an_inherited_shell_trace(
        tmp_path, setting, settings, command):
    """An exported SHELLOPTS turns `set -x` on in the script, and the trace goes to stderr.
    The trace stays on, because it is a useful diagnostic, but it must not hold the value."""
    env = _env(tmp_path, LOOM_SERVER_PY=_tripwire(tmp_path), SHELLOPTS="xtrace", **settings)
    before = _tree(tmp_path)

    done = _run(tmp_path, env, *command)

    assert done.returncode == 1, (done.returncode, done.stdout, done.stderr)
    assert _tree(tmp_path) == before
    lines = done.stderr.decode().splitlines()
    assert "+ set -euo pipefail" in lines and "+ exit 1" in lines, "the trace must be on"
    assert any(line.startswith(f"{command[0]}: {setting} ") for line in lines), lines
    assert SECRET.encode() not in done.stdout + done.stderr, lines


@pytest.mark.parametrize("backend", ["SQLite", "SQLITE"])
@pytest.mark.parametrize("command", COMMANDS, ids=" ".join)
def test_the_backend_name_is_exact_under_an_inherited_nocasematch(tmp_path, command, backend):
    """`nocasematch` makes `case` ignore case. A caller hands it down with BASHOPTS (Bash 4.1
    and later) or with a BASH_ENV file (every version), which is what this test uses."""
    options = tmp_path / "bash-env"
    options.write_text("shopt -s nocasematch\n")
    env = _env(tmp_path, LOOM_SERVER_PY=_tripwire(tmp_path), BASH_ENV=str(options),
               SHELLOPTS="xtrace", LOOM_DB_BACKEND=backend)
    before = _tree(tmp_path)

    done = _run(tmp_path, env, *command)

    assert done.returncode == 1, (done.returncode, done.stdout, done.stderr)
    assert _tree(tmp_path) == before
    lines = done.stderr.decode().splitlines()
    assert "+ shopt -s nocasematch" in lines, "the option must be on"
    assert any(line.startswith(f"{command[0]}: LOOM_DB_BACKEND ") for line in lines), lines
    assert backend.encode() not in done.stderr.replace(b"SQLite only", b""), lines


# --------------------------------------------------------------------------- #
# start.sh on SQLite                                                           #
# --------------------------------------------------------------------------- #
def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _stop(pid: int) -> None:
    """Stop the server this test started, by its pid, and wait until it is gone."""
    for signum, seconds in ((signal.SIGTERM, 15), (signal.SIGKILL, 5)):
        if not _alive(pid):
            return
        os.kill(pid, signum)
        deadline = time.monotonic() + seconds
        while _alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
    assert not _alive(pid), f"the server {pid} is still running"


@pytest.mark.parametrize("settings, db", [
    ({}, "home/.loom-server/loom.db"),
    ({"LOOM_DB_BACKEND": "sqlite"}, "home/.loom-server/loom.db"),
    ({"LOOM_DB": "{tmp}/my data/loom.db"}, "my data/loom.db"),
    ({"LOOM_DB": "{tmp}/my data/loom.db", "LOOM_DB_BACKEND": "sqlite"}, "my data/loom.db"),
], ids=["defaults", "backend", "path", "backend-and-path"])
def test_start_serves_sqlite_at_its_default_and_at_an_explicit_path(tmp_path, settings, db):
    (tmp_path / "my data").mkdir()
    port = _free_port()
    env = _env(tmp_path, LOOM_PORT=str(port),
               **{k: v.format(tmp=tmp_path) for k, v in settings.items()})
    state = tmp_path / "home" / ".loom-server"
    try:
        done = _run(tmp_path, env, "start.sh")
        assert done.returncode == 0, done.stderr
        assert f"LOOM_DB={tmp_path / db}" in done.stdout.decode(), done.stdout
        deadline = time.monotonic() + 30
        while True:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2) as r:
                    assert r.status == 200
                    break
            except OSError:
                assert time.monotonic() < deadline, (state / "uvicorn.log").read_text()
                time.sleep(0.1)
        assert (tmp_path / db).read_bytes().startswith(b"SQLite format 3\x00")
        assert [str(p.relative_to(tmp_path)) for p in tmp_path.rglob("loom.db")] == [db]

        again = _run(tmp_path, env, "start.sh")
        assert again.returncode == 0 and b"already running" in again.stdout, again
    finally:
        if (state / "uvicorn.pid").exists():
            _stop(int((state / "uvicorn.pid").read_text()))


# --------------------------------------------------------------------------- #
# backup.sh on SQLite                                                          #
# --------------------------------------------------------------------------- #
def _backups(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    return sorted(p for p in directory.iterdir() if BACKUP_NAME.fullmatch(p.name))


@pytest.mark.parametrize("settings", [{}, {"LOOM_DB_BACKEND": "sqlite"}],
                         ids=["defaults", "backend"])
def test_backup_and_export_keep_their_defaults(tmp_path, settings):
    env = _env(tmp_path, **settings)
    state = tmp_path / "home" / ".loom-server"
    _make_db(state / "loom.db", "live")
    done = _run(tmp_path, env, "backup.sh")
    assert done.returncode == 0, done.stderr
    [backup] = _backups(state / "backups")
    assert _rows(backup) == ["live"]

    export = _run(tmp_path, env, "backup.sh", "--export")
    assert export.returncode == 0, export.stderr
    with tarfile.open(fileobj=io.BytesIO(export.stdout), mode="r:") as tar:
        [member] = tar.getmembers()
        assert member.name == backup.name
        assert tar.extractfile(member).read() == backup.read_bytes()


@pytest.mark.parametrize("settings", [{}, {"LOOM_DB_BACKEND": "sqlite"}],
                         ids=["as-shipped", "backend"])
def test_backup_runs_with_the_settings_of_the_compose_service(tmp_path, settings):
    """The command and the four variables of the `backup` service (D18), under tmp_path:
    the loop, one more backup by hand, rotation, and the export."""
    db = _make_db(tmp_path / "data" / "loom.db", "live")
    backups = tmp_path / "backups"
    old = [_make_db(backups / f"loom-2020010{d}T000000.000000Z.db", "old") for d in (1, 2)]
    env = _env(tmp_path, LOOM_DB=str(db), LOOM_BACKUP_DIR=str(backups), LOOM_BACKUP_KEEP="2",
               **settings)
    loop = subprocess.Popen(["bash", str(SERVER / "backup.sh"), "--every", "6h"], env=env,
                            cwd=tmp_path / "cwd", stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    try:
        # The first backup rotates the older planted one out.
        deadline = time.monotonic() + 30
        while old[0].exists():
            assert loop.poll() is None, loop.communicate()
            assert time.monotonic() < deadline, "no rotation after 30 s"
            time.sleep(0.05)
        by_hand = _run(tmp_path, env, "backup.sh")
        assert by_hand.returncode == 0, by_hand.stderr
    finally:
        loop.send_signal(signal.SIGTERM)  # its trap also stops its own `sleep`
        _, err = loop.communicate(timeout=15)
    assert loop.returncode == 0, err
    kept = _backups(backups)
    assert [_rows(p) for p in kept] == [["live"], ["live"]]

    export = _run(tmp_path, env, "backup.sh", "--export")
    assert export.returncode == 0, export.stderr
    with tarfile.open(fileobj=io.BytesIO(export.stdout), mode="r:") as tar:
        assert tar.getnames() == [p.name for p in kept]
