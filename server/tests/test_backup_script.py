"""`server/backup.sh` (DESIGN.md D8 requirement, D18 Compose implementation), driven for real.

The script is run as a subprocess with bash, against throwaway SQLite files in tmp_path —
the same entry point the Compose `backup` service and an operator use. Nothing in it is
imported or mocked. The schema is a stand-in: one table with an index to plant rows and
damage in, and the three tables, empty, that both `restore.sh` scripts count and without
which a copy cannot be restored.

Expected values are literals: the file-name shape, the modes, the row sets planted here.
The Docker boundary (the `backup` service, its volume, restore into a new volume) is goal
wave `s`.
"""
import io
import os
import re
import signal
import sqlite3
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "backup.sh"
BACKUP_NAME = re.compile(r"loom-\d{8}T\d{6}\.\d{6}Z\.db")
MARKER = "MARKER-ROW-AAAAAAAAAAAAAAAA"
LOOM_TABLES = ("users", "projects", "entries")   # what both restore.sh scripts count


def _env(db: Path, backups: Path, keep: str = "14") -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("LOOM_")}
    env.update(LOOM_DB=str(db), LOOM_BACKUP_DIR=str(backups), LOOM_BACKUP_KEEP=keep,
               LOOM_SERVER_PY=sys.executable)
    return env


def _run(db: Path, backups: Path, *args: str, keep: str = "14",
         umask: str | None = None) -> subprocess.CompletedProcess:
    cmd = ["bash", str(SCRIPT), *args]
    if umask is not None:
        cmd = ["bash", "-c", f'umask {umask}; exec bash "$0" "$@"', str(SCRIPT), *args]
    return subprocess.run(cmd, env=_env(db, backups, keep), capture_output=True,
                          timeout=60)


def _make_db(path: Path, rows, *, wal: bool = False, tables=LOOM_TABLES) -> Path:
    conn = sqlite3.connect(path)
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE t (x TEXT)")
    conn.execute("CREATE INDEX t_x ON t (x)")
    conn.executemany("INSERT INTO t (x) VALUES (?)", [(r,) for r in rows])
    for table in tables:
        conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()
    return path


def _rows(path: Path) -> list[str]:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return sorted(r[0] for r in conn.execute("SELECT x FROM t"))
    finally:
        conn.close()


def _corrupt_db(path: Path) -> Path:
    """A database that opens and copies, but whose index disagrees with its table.

    The marker is rewritten in the table's leaf page only (page 2 comes before the index's
    page 3 in the file), so the online backup copies the damage verbatim and only
    `PRAGMA integrity_check` can see it.
    """
    _make_db(path, [MARKER, "other-1", "other-2"])
    data = path.read_bytes()
    assert data.count(MARKER.encode()) == 2, "the marker must sit in the table and the index"
    path.write_bytes(data.replace(MARKER.encode(), MARKER.replace("A", "B").encode(), 1))
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)], (
            "the fixture must really be corrupt, or the failure test proves nothing")
    finally:
        conn.close()
    return path


def _backups(backups: Path) -> list[str]:
    return sorted(p.name for p in backups.iterdir() if BACKUP_NAME.fullmatch(p.name))


def _plant(backups: Path, name: str, rows=("planted",)) -> Path:
    backups.mkdir(mode=0o700, exist_ok=True)
    return _make_db(backups / name, rows)


# --------------------------------------------------------------------------- #
# One backup                                                                   #
# --------------------------------------------------------------------------- #
def test_a_backup_is_a_verified_self_contained_copy_named_by_its_utc_time(tmp_path):
    db = _make_db(tmp_path / "loom.db", ["a", "b", "c"], wal=True)
    backups = tmp_path / "backups"
    done = _run(db, backups)
    assert done.returncode == 0, done.stderr
    [name] = _backups(backups)
    assert _rows(backups / name) == ["a", "b", "c"]
    assert b"integrity_check ok" in done.stdout, done.stdout
    # One file, not a WAL database whose last commits sit in a sidecar a copy could miss.
    conn = sqlite3.connect(backups / name)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("delete",)
    finally:
        conn.close()
    assert sorted(p.name for p in backups.iterdir()) == [".lock", name]


def test_the_copy_is_consistent_while_a_writer_holds_an_open_transaction(tmp_path):
    db = _make_db(tmp_path / "loom.db", [f"committed-{i}" for i in range(100)], wal=True)
    writer = sqlite3.connect(db, isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("INSERT INTO t (x) VALUES ('uncommitted')")
        done = _run(db, tmp_path / "backups")
        assert done.returncode == 0, done.stderr
    finally:
        writer.execute("ROLLBACK")
        writer.close()
    [name] = _backups(tmp_path / "backups")
    rows = _rows(tmp_path / "backups" / name)
    assert len(rows) == 100 and "uncommitted" not in rows


def test_the_backup_never_writes_the_source(tmp_path):
    db = _make_db(tmp_path / "loom.db", ["a"])
    before = db.read_bytes()
    assert _run(db, tmp_path / "backups").returncode == 0
    assert db.read_bytes() == before

    missing = tmp_path / "absent" / "loom.db"
    done = _run(missing, tmp_path / "backups")
    assert done.returncode != 0
    assert b"no source database" in done.stderr, done.stderr
    assert not missing.exists(), "a backup must never create the database it copies"


def test_a_corrupt_copy_fails_loudly_and_purges_nothing(tmp_path):
    backups = tmp_path / "backups"
    old = ["loom-20200101T000000.000000Z.db", "loom-20200102T000000.000000Z.db"]
    for name in old:
        _plant(backups, name)
    db = _corrupt_db(tmp_path / "loom.db")
    done = _run(db, backups, keep="2")
    assert done.returncode != 0, done.stdout
    assert b"integrity_check" in done.stderr and b"nothing purged" in done.stderr, done.stderr
    assert sorted(p.name for p in backups.iterdir()) == [".lock", *old], (
        "a failed copy must leave neither a new file nor a temporary one, and delete none")


@pytest.mark.parametrize("tables, missing", [
    (None, b"users, projects, entries"), ((), b"users, projects, entries"),
    (("users", "projects"), b"entries")],
    ids=["zero-length-file", "no-loom-table", "half-made-schema"])
def test_a_copy_without_the_schema_is_refused_and_purges_nothing(tmp_path, tables, missing):
    """The window between the server creating the file and installing its schema, or a live
    file cut to nothing: `integrity_check` says ok, and restore.sh would refuse the copy."""
    backups = tmp_path / "backups"
    old = "loom-20200101T000000.000000Z.db"
    _plant(backups, old)
    db = tmp_path / "loom.db"
    if tables is None:
        db.touch()
    else:
        _make_db(db, ["a"], tables=tables)
    done = _run(db, backups, keep="1")
    assert done.returncode != 0, done.stdout
    assert b"no table " + missing in done.stderr and b"nothing purged" in done.stderr, done.stderr
    assert sorted(p.name for p in backups.iterdir()) == [".lock", old], (
        "it must leave no file, and must not rotate the last good backup out")


def test_the_copy_and_its_directory_are_private_even_under_a_permissive_umask(tmp_path):
    db = _make_db(tmp_path / "loom.db", ["a"])
    backups = tmp_path / "new" / "backups"
    done = _run(db, backups, umask="000")
    assert done.returncode == 0, done.stderr
    [name] = _backups(backups)
    assert (backups / name).stat().st_mode & 0o777 == 0o600
    assert backups.stat().st_mode & 0o777 == 0o700


def test_retention_keeps_the_newest_and_deletes_only_what_it_named(tmp_path):
    backups = tmp_path / "backups"
    planted = [f"loom-2020010{d}T000000.000000Z.db" for d in range(1, 5)]
    for name in planted:
        _plant(backups, name)
    foreign = ["notes.txt", "loom-manual.db", "loom-2026-09-01-030000.db"]
    for name in foreign:
        (backups / name).write_text("not a backup this script wrote\n")
    db = _make_db(tmp_path / "loom.db", ["a"])
    done = _run(db, backups, keep="3")
    assert done.returncode == 0, done.stderr
    kept = _backups(backups)
    assert len(kept) == 3 and kept[:2] == planted[2:], kept
    assert _rows(backups / kept[2]) == ["a"], "the newest must be the copy just written"
    assert all((backups / name).exists() for name in foreign)
    assert b"purged 2" in done.stdout, done.stdout


def test_a_held_backup_outlives_the_rotation_whatever_keep_is(tmp_path):
    """What an upgrade needs to go back: KEEP=1 and the new version's own backups after it."""
    db = _make_db(tmp_path / "loom.db", ["before the upgrade"])
    backups = tmp_path / "backups"
    held_run = _run(db, backups, "--hold", keep="1")
    assert held_run.returncode == 0, held_run.stderr
    [held] = _backups(backups)
    assert f"{held} is held" in held_run.stdout.decode(), held_run.stdout
    db.unlink()
    _make_db(db, ["after the upgrade"])
    for _ in range(3):
        assert _run(db, backups, keep="1").returncode == 0
    [first, newest] = _backups(backups)          # KEEP counts the others, and not this one
    assert first == held and _rows(backups / held) == ["before the upgrade"]
    assert _rows(backups / newest) == ["after the upgrade"]
    # It is a backup like the others for whoever pulls or restores one.
    export = _run(db, backups, "--export")
    with tarfile.open(fileobj=io.BytesIO(export.stdout), mode="r:") as tar:
        assert sorted(tar.getnames()) == [held, newest]
    # Released by deleting its marker, the way the guide has it: the next run rotates it out.
    (backups / f"{held}.hold").unlink()
    assert _run(db, backups, keep="1").returncode == 0
    assert len(_backups(backups)) == 1 and held not in _backups(backups)


def test_a_hold_whose_backup_fails_holds_nothing(tmp_path):
    db = _corrupt_db(tmp_path / "loom.db")
    backups = tmp_path / "backups"
    assert _run(db, backups, "--hold").returncode != 0
    assert [p.name for p in backups.iterdir()] == [".lock"]


@pytest.mark.parametrize("count, left", [(1, 1), (2, 1), (4, 2), (5, 3), (40, 20)])
def test_free_half_makes_room_with_any_number_of_backups(tmp_path, count, left):
    """The volume is full, so no new backup fits and the rotation never runs. It never takes
    the last one, and never one that is held."""
    backups = tmp_path / "backups"
    names = [f"loom-20260101T0000{n:02d}.000000Z.db" for n in range(count)]
    held = "loom-20250101T000000.000000Z.db"
    for name in (held, *names):
        _plant(backups, name)
    (backups / f"{held}.hold").touch()
    done = _run(tmp_path / "no-database-needed.db", backups, "--free-half")
    assert done.returncode == 0, done.stderr
    assert _backups(backups) == [held, *names[count - left:]]
    assert f"{left} left" in done.stdout.decode(), done.stdout


def test_a_stale_temporary_file_is_neither_counted_nor_left_behind(tmp_path):
    backups = tmp_path / "backups"
    backups.mkdir(mode=0o700)
    stale = backups / ".loom-20990101T000000.000000Z.db.tmp"
    stale.write_bytes(b"half a database, from a run that was killed")
    db = _make_db(tmp_path / "loom.db", ["a"])
    done = _run(db, backups, keep="1")
    assert done.returncode == 0, done.stderr
    [name] = _backups(backups)
    assert sorted(p.name for p in backups.iterdir()) == [".lock", name]


@pytest.mark.parametrize("keep", ["0", "-1", "abc", "007"])
def test_an_invalid_keep_is_refused_before_anything_is_written(tmp_path, keep):
    db = _make_db(tmp_path / "loom.db", ["a"])
    done = _run(db, tmp_path / "backups", keep=keep)
    assert done.returncode != 0
    assert b"LOOM_BACKUP_KEEP" in done.stderr, done.stderr
    assert not (tmp_path / "backups").exists()


# --------------------------------------------------------------------------- #
# --export: what an off-host copy pulls                                        #
# --------------------------------------------------------------------------- #
def test_export_streams_exactly_the_backups_as_a_tar(tmp_path):
    backups = tmp_path / "backups"
    planted = ["loom-20200101T000000.000000Z.db", "loom-20200102T000000.000000Z.db"]
    for i, name in enumerate(planted):
        _plant(backups, name, rows=(f"row-{i}",))
        os.chmod(backups / name, 0o600)
    (backups / ".loom-20990101T000000.000000Z.db.tmp").write_bytes(b"partial")
    (backups / "notes.txt").write_text("not a backup\n")
    done = _run(tmp_path / "unused.db", backups, "--export")
    assert done.returncode == 0, done.stderr
    with tarfile.open(fileobj=io.BytesIO(done.stdout), mode="r:") as tar:
        members = tar.getmembers()
        assert [m.name for m in members] == planted
        assert all(m.isreg() and m.mode & 0o777 == 0o600 for m in members), members
        for member in members:
            assert tar.extractfile(member).read() == (backups / member.name).read_bytes()


# --------------------------------------------------------------------------- #
# --every: the Compose service's loop                                          #
# --------------------------------------------------------------------------- #
def _start_every(db: Path, backups: Path, interval: str) -> subprocess.Popen:
    return subprocess.Popen(["bash", str(SCRIPT), "--every", interval],
                            env=_env(db, backups), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)


def _wait_for_backups(backups: Path, count: int, proc: subprocess.Popen) -> None:
    deadline = time.monotonic() + 30
    while not (backups.is_dir() and len(_backups(backups)) >= count):
        assert proc.poll() is None, proc.communicate()
        assert time.monotonic() < deadline, f"fewer than {count} backups after 30 s"
        time.sleep(0.1)


def test_every_backs_up_at_once_and_then_once_per_interval(tmp_path):
    db = _make_db(tmp_path / "loom.db", ["a"])
    backups = tmp_path / "backups"
    proc = _start_every(db, backups, "1")
    try:
        _wait_for_backups(backups, 3, proc)
    finally:
        proc.send_signal(signal.SIGTERM)
        proc.communicate(timeout=10)


def test_every_stops_at_once_and_cleanly_on_sigterm(tmp_path):
    db = _make_db(tmp_path / "loom.db", ["a"])
    backups = tmp_path / "backups"
    proc = _start_every(db, backups, "3600")
    _wait_for_backups(backups, 1, proc)
    started = time.monotonic()
    proc.send_signal(signal.SIGTERM)
    out, err = proc.communicate(timeout=10)
    assert proc.returncode == 0, err
    assert time.monotonic() - started < 5, "a sleeping loop must not wait out its interval"
    assert b"stopping" in out, out


@pytest.mark.parametrize("interval", ["bogus", "0", "", "6x", "-1"])
def test_every_refuses_an_interval_it_cannot_sleep(tmp_path, interval):
    db = _make_db(tmp_path / "loom.db", ["a"])
    done = _run(db, tmp_path / "backups", "--every", interval)
    assert done.returncode != 0
    assert b"LOOM_BACKUP_INTERVAL" in done.stderr, done.stderr
    assert not (tmp_path / "backups").exists()


def test_every_exits_with_the_failure_instead_of_looping_past_it(tmp_path):
    """A failed backup ends the loop non-zero, so the container's restart policy retries
    it and `docker compose ps` shows it — a loop that logged and slept would hide it."""
    proc = _start_every(tmp_path / "absent.db", tmp_path / "backups", "3600")
    out, err = proc.communicate(timeout=30)
    assert proc.returncode != 0
    assert b"no source database" in err, err


def test_an_unknown_argument_is_refused(tmp_path):
    db = _make_db(tmp_path / "loom.db", ["a"])
    done = _run(db, tmp_path / "backups", "--bogus")
    assert done.returncode != 0
    assert b"usage" in done.stderr.lower(), done.stderr


def test_a_stalled_export_does_not_hold_up_a_backup(tmp_path):
    """A puller that stops reading (a sleeping laptop, a slow link) must not block the
    next backup: the export takes the lock only long enough to open the files."""
    backups = tmp_path / "backups"
    big = _plant(backups, "loom-20200101T000000.000000Z.db",
                 rows=[f"{i:08d}" + "x" * 500 for i in range(4000)])  # far past a pipe buffer
    original = big.read_bytes()
    exporter = subprocess.Popen(["bash", str(SCRIPT), "--export"],
                                env=_env(tmp_path / "unused.db", backups),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        time.sleep(1)  # the exporter is now blocked writing to a pipe nobody reads
        assert exporter.poll() is None, "the export must still be streaming"
        db = _make_db(tmp_path / "loom.db", ["a"])
        done = subprocess.run(["bash", str(SCRIPT)], env=_env(db, backups, keep="1"),
                              capture_output=True, timeout=20)
        assert done.returncode == 0, done.stderr
        assert not big.exists(), "retention ran while the export was still streaming"
        out, _ = exporter.communicate(timeout=30)
    finally:
        exporter.kill()
    assert exporter.returncode == 0
    with tarfile.open(fileobj=io.BytesIO(out), mode="r:") as tar:
        [member] = tar.getmembers()
        assert tar.extractfile(member).read() == original, (
            "the export carries what was there when it started, intact")
