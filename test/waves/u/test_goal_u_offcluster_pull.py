"""The off-cluster pull and its alert (D24): ``deploy/kubernetes/pull.sh``, run as a file.

``kubectl`` is a stand-in that runs the script's remote command on a directory of this
machine, and ``date`` one whose clock the test sets, so that weeks pass in seconds. The live
wave runs the same file against the cluster, with the real ones.

The alert must say one thing: no new backup has arrived FROM THE SERVER. So every scenario
also disturbs what is on this machine (files deleted, pulled again, touched), and that must
not change the answer. And a copy has its final name only when it is whole.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import _goalkit as kit  # noqa: E402

PULL_SH = kit.REPO_ROOT / "deploy" / "kubernetes" / "pull.sh"
START = datetime(2026, 3, 1, 0, 15, tzinfo=timezone.utc)
ALERT = "NO NEW BACKUP"
BASH = shutil.which("bash")
# `date -u -d "<n> hours" +<format>`, GNU's way, at the time in $FAKE_NOW.
FAKE_DATE = f"""#!{sys.executable}
import os, sys
from datetime import datetime, timedelta, timezone
flags, offset, fmt = sys.argv[1:3], sys.argv[3], sys.argv[4]
assert flags == ["-u", "-d"] and offset.endswith(" hours") and fmt[0] == "+", sys.argv
now = datetime.fromtimestamp(float(os.environ["FAKE_NOW"]), timezone.utc)
print((now + timedelta(hours=int(offset.split()[0]))).strftime(fmt[1:]))
"""
# What the container has and a Mac may not.
FAKE_SHA256SUM = f"""#!{sys.executable}
import hashlib, sys
print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest(), " -")
"""
# It keeps all that the server sent in $FAKE_SENT. FAKE_CUT is a connection that ends early
# and exits 0, FAKE_GARBLES one that changes a copy, FAKE_DOWN=quiet one that fails without a
# word. FAKE_DURING is what somebody does on this machine while a copy arrives.
FAKE_KUBECTL = """#!/bin/sh
case "$FAKE_DOWN" in
  "") ;;
  quiet) exit 1 ;;
  stalled) exec sleep 600 ;;
  *) echo "Unable to connect to the server" >&2; exit 1 ;;
esac
case "$*" in
  "--kubeconfig $HOME/.kube/loom-pull.kubeconfig exec loom-0 -c backup -- "*) shift 7 ;;
  *) echo "unexpected: $*" >&2; exit 64 ;;
esac
export LOOM_BACKUP_DIR="$FAKE_SERVER" PATH="${0%/*}/container:$PATH"
"$@" > "$FAKE_SENT.now" || exit
cat "$FAKE_SENT.now" >> "$FAKE_SENT"
if [ "$(wc -c < "$FAKE_SENT.now")" -gt 5000 ]; then sh -c "$FAKE_DURING" || exit; fi
if [ -n "$FAKE_GARBLES" ] && [ "$(wc -c < "$FAKE_SENT.now")" -gt 5000 ]; then
  LC_ALL=C tr . , < "$FAKE_SENT.now"
elif [ -n "$FAKE_CUT" ]; then head -c "$FAKE_CUT" "$FAKE_SENT.now"; else cat "$FAKE_SENT.now"; fi
"""
# A disk that ignores the case, for the tests where a script asks if a name is there: bash reads
# this file first ($BASH_ENV), and its `[ -e … ]` then finds the entry in any case.
DISK_THAT_IGNORES_CASE = """
function [ {
  local entry
  case "$1" in
    -e | -f | -L)
      entry="$(ls -A "${2%/*}" 2>/dev/null | grep -ixF -- "${2##*/}")" || return 1
      test "$1" "${2%/*}/$entry" ;;
    *) builtin [ "$@" ;;
  esac
}
"""


def _database(path: Path, text: str) -> bytes:
    """A small real database: a copy is judged by what a SQLite file says of itself."""
    path.unlink(missing_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE t (x TEXT)")
    conn.executemany("INSERT INTO t VALUES (?)", [(text + "." * 500,)] * 20)
    conn.commit()
    conn.close()
    assert path.stat().st_size > 8192
    return path.read_bytes()


class Machine:
    """The machine that pulls: its home, and the server's backups directory behind it."""

    def __init__(self, root: Path, **settings: str):
        self.home, self.server, self.bin = root / "home", root / "server", root / "bin"
        for directory in (self.home, self.server, self.bin, self.bin / "container"):
            directory.mkdir()
        self.offsite, self.sent = self.home / "loom-offsite", root / "sent"
        self.settings = settings
        tools = [("date", FAKE_DATE), ("kubectl", FAKE_KUBECTL)]
        if shutil.which("sha256sum", path="/usr/bin:/bin") is None:
            tools.append(("container/sha256sum", FAKE_SHA256SUM))
        for name, text in tools:
            (self.bin / name).write_text(text, encoding="utf-8")
            (self.bin / name).chmod(0o755)

    def backup(self, at: datetime) -> str:
        name = at.strftime("loom-%Y%m%dT%H%M%S.%fZ.db")
        _database(self.server / name, name)
        return name

    def pull(self, now: datetime, *options: str, to: Path | None = None,
             **env: str) -> subprocess.CompletedProcess:
        self.sent.write_bytes(b"")
        return subprocess.run(
            [BASH, *options, str(PULL_SH), *([str(to)] if to else [])],
            capture_output=True, text=True, timeout=60,
            env={"HOME": str(self.home), "PATH": f"{self.bin}:/usr/bin:/bin", "FAKE_DOWN": "",
                 "FAKE_CUT": "", "FAKE_GARBLES": "", "FAKE_DURING": "", "FAKE_SENT": str(self.sent),
                 "FAKE_NOW": str(now.timestamp()),
                 "FAKE_SERVER": str(self.server), **self.settings, **env})

    def kept(self) -> list[str]:
        """Everything there, hidden files too: a pull must leave no half of one behind."""
        return sorted(p.name for p in self.offsite.iterdir()) if self.offsite.is_dir() else []

    def same(self, name: str) -> bool:
        return (self.offsite / name).read_bytes() == (self.server / name).read_bytes()


def _alerts(done: subprocess.CompletedProcess) -> bool:
    assert (done.returncode != 0) == (ALERT in done.stderr), (done.returncode, done.stderr)
    return done.returncode != 0


@pytest.mark.parametrize("every_h, settings", [
    (6, {}), (24, {"LOOM_PULL_MAX_AGE_H": "31"})], ids=["default-6h", "interval-1d"])
def test_the_alert_stays_on_from_the_first_missed_backups_to_the_repair(
        tmp_path, every_h, settings):
    """The server backs up for 40 days and then stops, purging nothing. The old pull went
    silent when it deleted its copy after 30 days and fetched the same file again."""
    machine = Machine(tmp_path, **settings)
    stop = START + timedelta(days=40)
    names = [machine.backup(START + timedelta(hours=h)) for h in range(0, 40 * 24 + 1, every_h)]
    for name in names[:-56]:                         # the server's own retention, by count
        (machine.server / name).unlink()
    assert not _alerts(machine.pull(stop + timedelta(minutes=15)))
    assert not _alerts(machine.pull(stop + timedelta(hours=every_h, minutes=15)))
    for days in (1.5, 5, 15, 29.9, 30.1, 30.5, 31, 37.5, 52, 90):
        now = stop + timedelta(days=days)
        done = machine.pull(now)
        assert _alerts(done) and names[-1] in done.stderr, (days, done.stderr)
        assert names[-1] in machine.kept(), f"the newest copy is gone after {days} days"
    repaired = machine.backup(stop + timedelta(days=91))
    assert not _alerts(machine.pull(stop + timedelta(days=91, minutes=15)))
    assert machine.kept()[-1] == repaired


@pytest.mark.parametrize("age_h, alerts", [(12.9, False), (13.1, True)])
def test_the_first_pull_of_an_old_archive_alerts(tmp_path, age_h, alerts):
    machine = Machine(tmp_path)
    name = machine.backup(START - timedelta(hours=age_h))
    assert _alerts(machine.pull(START)) is alerts
    assert machine.kept() == [name], "an old copy is still a copy: it is kept"


def test_what_happens_on_this_machine_does_not_silence_the_alert(tmp_path):
    machine = Machine(tmp_path)
    old = machine.backup(START - timedelta(days=3))
    assert _alerts(machine.pull(START))
    (machine.offsite / old).unlink()                                    # deleted, pulled again
    assert _alerts(machine.pull(START)) and machine.kept() == [old]
    os.utime(machine.offsite / old, (START.timestamp(),) * 2)           # a fresh file time
    assert _alerts(machine.pull(START))
    (machine.offsite / START.strftime("loom-%Y%m%dT%H%M%S.000000Z.db")).touch()   # a fresh name
    assert _alerts(machine.pull(START))


def test_a_server_with_no_backup_alerts_and_nothing_is_deleted(tmp_path):
    machine = Machine(tmp_path)
    old = machine.backup(START - timedelta(days=60))
    machine.pull(START - timedelta(days=60))
    (machine.server / old).unlink()
    (machine.server / "notes.txt").touch()
    done = machine.pull(START)
    assert _alerts(done) and "missing" in done.stderr
    assert machine.kept() == [old], "the last off-cluster copy must survive"


@pytest.mark.parametrize("ahead_h, alerts", [(0.9, False), (1.1, True), (400 * 24, True)])
def test_a_backup_named_more_than_an_hour_ahead_does_not_count_as_new(tmp_path, ahead_h, alerts):
    machine = Machine(tmp_path)
    machine.backup(START + timedelta(hours=ahead_h))
    assert _alerts(machine.pull(START)) is alerts


def test_one_backup_from_the_future_does_not_hide_the_good_ones(tmp_path):
    """The server's clock was wrong once; its copy sorts last for as long as it is kept."""
    machine = Machine(tmp_path)
    machine.backup(START + timedelta(days=400))
    machine.backup(START)
    assert not _alerts(machine.pull(START))
    assert _alerts(machine.pull(START + timedelta(hours=14)))


@pytest.mark.parametrize("how", ["loud", "quiet"])
def test_a_pull_that_fails_is_not_silent_and_touches_nothing(tmp_path, how):
    """cron mails what a job prints, and not its exit status."""
    machine = Machine(tmp_path)
    name = machine.backup(START)
    machine.pull(START)
    done = machine.pull(START, FAKE_DOWN=how)
    assert done.returncode != 0
    assert "loom-pull: FAILED" in done.stderr, done.stderr
    assert machine.kept() == [name] and machine.same(name)


def test_a_pull_that_stalls_ends_at_its_deadline_and_says_so(tmp_path):
    machine = Machine(tmp_path, LOOM_PULL_TIMEOUT_S="2")
    machine.backup(START)
    started = time.monotonic()
    done = machine.pull(START, FAKE_DOWN="stalled")
    assert time.monotonic() - started < 20
    assert done.returncode != 0 and "loom-pull: FAILED" in done.stderr, done.stderr
    assert "2 s" in done.stderr and machine.kept() == []


def test_a_copy_cut_short_never_gets_its_name_and_the_next_pull_repairs_it(tmp_path):
    machine = Machine(tmp_path)
    name = machine.backup(START)
    done = machine.pull(START, FAKE_CUT="5000")            # kubectl exits 0 all the same
    assert done.returncode != 0 and name in done.stderr, done.stderr
    assert machine.kept() == []
    assert machine.pull(START).returncode == 0 and machine.same(name)


def test_a_copy_that_changed_on_the_way_is_refused(tmp_path):
    """The right size and a good header: only the checksum can tell."""
    machine = Machine(tmp_path)
    name = machine.backup(START)
    done = machine.pull(START, FAKE_GARBLES="yes")
    assert done.returncode != 0 and name in done.stderr, done.stderr
    assert machine.kept() == []


@pytest.mark.parametrize("size", [0, 5000])
def test_a_damaged_copy_that_is_already_here_is_replaced(tmp_path, size):
    """What an earlier `mv` left when the disk was full."""
    machine = Machine(tmp_path)
    old, new = machine.backup(START - timedelta(hours=6)), machine.backup(START)
    machine.offsite.mkdir()
    for name in (old, new):
        (machine.offsite / name).write_bytes((machine.server / name).read_bytes()[:size])
    assert machine.pull(START).returncode == 0
    assert machine.kept() == [old, new] and machine.same(old) and machine.same(new)


def test_a_damaged_copy_that_the_server_no_longer_has_is_reported(tmp_path):
    machine = Machine(tmp_path)
    machine.backup(START)
    lost = (START - timedelta(days=20)).strftime("loom-%Y%m%dT%H%M%S.%fZ.db")
    machine.offsite.mkdir()
    (machine.offsite / lost).write_bytes(b"")
    done = machine.pull(START)
    assert done.returncode != 0 and lost in done.stderr, done.stderr
    assert machine.pull(START + timedelta(days=11), LOOM_PULL_MAX_AGE_H="999").returncode == 0
    assert lost not in machine.kept(), "it expires like the others"


def test_a_pull_fetches_only_what_is_not_here(tmp_path):
    machine = Machine(tmp_path)
    for hours in range(0, 60, 6):
        machine.backup(START - timedelta(hours=hours))
    machine.backup(START - timedelta(days=40))              # expired: it would go at once
    assert machine.pull(START).returncode == 0 and len(machine.kept()) == 10
    size = max(p.stat().st_size for p in machine.server.iterdir())
    assert machine.sent.stat().st_size < 11 * size
    assert machine.pull(START).returncode == 0
    assert machine.sent.stat().st_size < size, "nothing new: only a list of names"
    new = machine.backup(START + timedelta(hours=6))
    assert machine.pull(START + timedelta(hours=6)).returncode == 0 and machine.same(new)
    assert size <= machine.sent.stat().st_size < 2 * size


def test_a_name_that_is_not_a_backups_is_never_written(tmp_path):
    machine = Machine(tmp_path)
    name = machine.backup(START)
    for other in ("loom-20260301T000000.000000Z.db.hold", "loom-x.db", "x loom-1.db", ".bashrc"):
        _database(machine.server / other, "x")
    assert machine.pull(START).returncode == 0
    assert machine.kept() == [name]


def test_old_copies_go_after_30_days_and_a_good_copy_is_never_replaced(tmp_path):
    """Whoever takes the server must not be able to change what is already here."""
    machine = Machine(tmp_path)
    gone = machine.backup(START - timedelta(days=31))
    kept = machine.backup(START - timedelta(days=29))
    machine.pull(START - timedelta(days=29))
    assert machine.kept() == [gone, kept]
    before = (machine.offsite / kept).read_bytes()
    _database(machine.server / kept, "another content" * 9)
    new = machine.backup(START)
    assert not _alerts(machine.pull(START))
    assert machine.kept() == [kept, new]
    assert (machine.offsite / kept).read_bytes() == before


# Names that backup.sh does not give. Each one was made from a copy, or sits next to them.
NOT_A_BACKUPS_NAME = [
    "loom-2026-02-28-before-upgrade.db",            # `-` sorts before any digit: "expired"
    "loom-20250101-yearly.db",
    "loom-20250102T000000Z.db",                     # malformed times
    "loom-2025010T000000.000000Z.db",
    "loom-20250103T000000.00000Z.db",
    "loom-20250103T000000.0000000Z.db",
    "loom-20250104T000000x000000Z.db",
    "loom-20250105T000000.000000Z-keep.db",         # a whole name, and more
    "loom-20250106T000000.000000Z.db.db",
    "loom-20250107T000000.000000Z.db\nloom-20250107T000000.000000Z.db",
    "loom-1-loom-20250108T000000.000000Z.db",
    "loom-20250109t000000.000000z.db",              # another case
    "LOOM-20250110T000000.000000Z.DB",
    "loom-before-upgrade.db",                       # sorts after every backup
    "loom-20250111T000000.000000Z.db.keep",
    "keep-loom-20250112T000000.000000Z.db",
    "notes.txt",
]


# bash can start with an option that makes `[[ … ]]` ignore the case. Only bash 4.1 and later
# take it from the environment; `-O` sets it in the bash 3.2 of macOS too.
@pytest.mark.parametrize("options, env", [
    ((), {}), (("-O", "nocasematch"), {}), ((), {"BASHOPTS": "nocasematch"})],
    ids=["plain", "nocasematch-flag", "nocasematch-inherited"])
@pytest.mark.parametrize("whole", [True, False], ids=["a-database", "not-a-database"])
def test_a_file_that_the_pull_did_not_name_is_not_deleted_or_judged(
        tmp_path, whole, options, env):
    """The operator renames a copy to keep it, or keeps other files there. The copies next to
    them still expire."""
    machine = Machine(tmp_path)
    expired = machine.backup(START - timedelta(days=30, minutes=1))
    recent = machine.backup(START - timedelta(days=29, hours=23))
    assert machine.pull(START - timedelta(days=29, hours=23)).returncode == 0
    assert machine.kept() == [expired, recent]
    content = {}
    for name in NOT_A_BACKUPS_NAME:
        file = machine.offsite / name
        content[name] = _database(file, name) if whole else b"not a database"
        file.write_bytes(content[name])
    new = machine.backup(START)
    done = machine.pull(START, *options, **env)
    assert machine.kept() == sorted([recent, new, *NOT_A_BACKUPS_NAME])
    assert (done.returncode, done.stderr) == (0, "")
    assert {n: (machine.offsite / n).read_bytes() for n in content} == content


def _content(file: Path) -> bytes | str:
    return os.readlink(file) if file.is_symlink() else file.read_bytes()


def _plant_in_another_case(machine: Machine, name: str, what: str) -> Path:
    """The operator's file, whose name differs from a backup's only in its case."""
    file = machine.offsite / name.lower()
    assert file.name != name
    if what == "link":
        file.symlink_to("a-disk-that-is-not-mounted")
    else:
        file.write_bytes(_database(file, "the operator's")[:None if what == "whole" else 5000])
    return file


def _disk(tmp_path: Path, simulated: bool) -> tuple[dict[str, str], bool]:
    """The environment for a pull, and whether its disk ignores the case."""
    if simulated:
        (tmp_path / "disk.sh").write_text(DISK_THAT_IGNORES_CASE, encoding="utf-8")
        return {"BASH_ENV": str(tmp_path / "disk.sh")}, True
    (tmp_path / "probe").touch()
    return {}, (tmp_path / "PROBE").exists()


@pytest.mark.parametrize("simulated", [False, True], ids=["this-disk", "disk-ignores-case"])
@pytest.mark.parametrize("which, what", [
    ("newest", "whole"), ("newest", "cut"), ("older", "whole"), ("older", "link")])
def test_a_file_with_a_backups_name_in_another_case_is_not_taken_for_it(
        tmp_path, which, what, simulated):
    """On a disk that ignores the case, the pull took a whole one for the backup and exited 0
    without it, and wrote the backup over any other. Where the disk keeps both, it is only one
    more file that is not the pull's."""
    machine = Machine(tmp_path)
    expired = machine.backup(START - timedelta(days=31))
    assert machine.pull(START - timedelta(days=31)).returncode == 0
    names = {"older": machine.backup(START - timedelta(hours=6)), "newest": machine.backup(START)}
    theirs = _plant_in_another_case(machine, names[which], what)
    before = _content(theirs)
    env, ignores_case = _disk(tmp_path, simulated)
    done = machine.pull(START, **env)
    if ignores_case:
        [other] = set(names.values()) - {names[which]}
        assert done.returncode != 0, "the backup is not here"
        assert "loom-pull: FAILED" in done.stderr and names[which] in done.stderr, done.stderr
        assert machine.kept() == sorted([expired, other, theirs.name]), "only the other is new"
        assert _content(theirs) == before
        theirs = theirs.rename(machine.offsite / "loom-keep.db")          # what the line asks
        done = machine.pull(START, **env)
    assert (done.returncode, done.stderr) == (0, "")
    assert machine.kept() == sorted([*names.values(), theirs.name])
    assert _content(theirs) == before and all(machine.same(name) for name in names.values())


def test_a_name_in_another_case_does_not_hide_the_alert(tmp_path):
    machine = Machine(tmp_path, BASH_ENV=str(tmp_path / "disk.sh"))
    (tmp_path / "disk.sh").write_text(DISK_THAT_IGNORES_CASE, encoding="utf-8")
    name = machine.backup(START)
    machine.offsite.mkdir()
    theirs = _plant_in_another_case(machine, name, "whole")
    done = machine.pull(START + timedelta(days=2))
    assert _alerts(done) and "loom-pull: FAILED" in done.stderr, done.stderr
    assert machine.kept() == [theirs.name]


def _somebodys(file: Path, what: str) -> None:
    """Something of the operator's, to put under a backup's name."""
    if what == "directory":
        file.mkdir()
        (file / "notes.txt").write_text("mine", encoding="utf-8")
    elif what == "link":
        file.symlink_to("a-disk-that-is-not-mounted")
    else:
        file.write_bytes(_database(file, "the operator's")[:5000 if what == "cut" else None])


def _state(file: Path) -> object:
    return sorted(p.name for p in file.iterdir()) if file.is_dir() else _content(file)


# `mv -n` exits 0 when it moves nothing (macOS, and GNU in most versions); this one always does.
MV_AFTER_SOMEBODY = """#!/bin/sh
sh -c "$FAKE_BEFORE_MV"
PATH=/usr/bin:/bin mv "$@"
exit 0
"""


@pytest.mark.parametrize("moment, what, simulated", [
    ("FAKE_DURING", "whole", False), ("FAKE_DURING", "cut", False),
    ("FAKE_DURING", "directory", False), ("FAKE_DURING", "link", False),
    ("FAKE_DURING", "other-case", False), ("FAKE_DURING", "other-case", True),
    ("FAKE_DURING", "whole-over-a-damaged-copy", False),
    ("FAKE_BEFORE_MV", "whole", False), ("FAKE_BEFORE_MV", "directory", False),
    ("FAKE_BEFORE_MV", "other-case", False)])
def test_what_takes_a_backups_name_during_the_download_survives(
        tmp_path, moment, what, simulated):
    """FAKE_BEFORE_MV is the last instant: the script has looked, and its `mv` has not run."""
    machine = Machine(tmp_path)
    expired = machine.backup(START - timedelta(days=31))
    assert machine.pull(START - timedelta(days=31)).returncode == 0
    name = machine.backup(START)
    if what == "whole-over-a-damaged-copy":
        (machine.offsite / name).write_bytes(b"")
    theirs = machine.offsite / (name.lower() if what == "other-case" else name)
    _somebodys(tmp_path / "theirs", what)
    before = _state(tmp_path / "theirs")
    if moment == "FAKE_BEFORE_MV":
        (machine.bin / "mv").write_text(MV_AFTER_SOMEBODY, encoding="utf-8")
        (machine.bin / "mv").chmod(0o755)
    env, ignores_case = _disk(tmp_path, simulated)
    done = machine.pull(START, **env, **{moment: f"/bin/mv '{tmp_path}/theirs' '{theirs}'"})
    assert not (tmp_path / "theirs").exists() and _state(theirs) == before
    if what == "other-case" and not ignores_case:
        assert (done.returncode, done.stderr) == (0, "") and machine.same(name)
        assert machine.kept() == sorted([name, theirs.name])
    else:
        assert done.returncode != 0
        assert "loom-pull: FAILED" in done.stderr and name in done.stderr, done.stderr
        assert machine.kept() == sorted([expired, theirs.name]), "no old copy is deleted"


@pytest.mark.parametrize("damaged", [False, True])
@pytest.mark.parametrize("moment", ["FAKE_DURING", "FAKE_BEFORE_MV"])
def test_another_pull_that_was_faster_is_not_an_error(tmp_path, moment, damaged):
    machine = Machine(tmp_path)
    name = machine.backup(START)
    machine.offsite.mkdir()
    if damaged:
        (machine.offsite / name).write_bytes(b"")
    (machine.bin / "mv").write_text(MV_AFTER_SOMEBODY, encoding="utf-8")
    (machine.bin / "mv").chmod(0o755)
    shutil.copy(machine.server / name, tmp_path / "theirs")
    done = machine.pull(START, **{
        "FAKE_BEFORE_MV": "", moment: f"/bin/mv '{tmp_path}/theirs' '{machine.offsite}/{name}'"})
    assert (done.returncode, done.stderr) == (0, "")
    assert machine.kept() == [name] and machine.same(name)


@pytest.mark.parametrize("what", ["directory", "link", "link-to-a-damaged-file"])
def test_only_a_file_is_replaced_as_a_damaged_copy(tmp_path, what):
    machine = Machine(tmp_path)
    name = machine.backup(START)
    machine.offsite.mkdir()
    if what == "link-to-a-damaged-file":
        (tmp_path / "damaged").write_bytes(b"")
        (machine.offsite / name).symlink_to(tmp_path / "damaged")
    else:
        _somebodys(machine.offsite / name, what)
    before = _state(machine.offsite / name)
    done = machine.pull(START)
    assert done.returncode != 0
    assert "loom-pull: FAILED" in done.stderr and name in done.stderr, done.stderr
    assert machine.kept() == [name] and _state(machine.offsite / name) == before


def test_a_link_to_a_good_copy_is_a_good_copy(tmp_path):
    """The operator moved it to a larger disk."""
    machine = Machine(tmp_path)
    name = machine.backup(START)
    machine.offsite.mkdir()
    shutil.copy(machine.server / name, tmp_path / "moved.db")
    (machine.offsite / name).symlink_to(tmp_path / "moved.db")
    done = machine.pull(START)
    assert (done.returncode, done.stderr) == (0, "")
    assert (machine.offsite / name).is_symlink() and machine.same(name)


@pytest.mark.parametrize("problem", ["a-file", "chmod"])
def test_a_destination_that_cannot_be_set_up_ends_the_pull(tmp_path, problem):
    """`mkdir` failed on a file, the script went on, and its clean-up deleted that file."""
    machine = Machine(tmp_path)
    machine.backup(START)
    file = destination = tmp_path / ".loom-pull.Old123"
    if problem == "chmod":
        destination = tmp_path / "copies"
        destination.mkdir()
        file = destination / ".loom-pull.Old123"
        (machine.bin / "chmod").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        (machine.bin / "chmod").chmod(0o755)
    file.write_bytes(b"the operator's")
    os.utime(file, (time.time() - 3 * 86400,) * 2)
    done = machine.pull(START, to=destination)
    assert file.read_bytes() == b"the operator's"
    assert done.returncode != 0 and f"FAILED: cannot use {destination}" in done.stderr, done.stderr
    assert machine.sent.read_bytes() == b"", "it does not ask the server"


@pytest.mark.parametrize("linked", [False, True], ids=["directory", "link-to-a-directory"])
def test_only_what_a_killed_pull_left_is_cleaned_up(tmp_path, linked):
    """Its unfinished copy, by the name that `mktemp` gives it, after a day. Everything else with
    a name like that is the operator's."""
    machine = Machine(tmp_path)
    name = machine.backup(START)
    if linked:
        (tmp_path / "large-disk").mkdir()
        machine.offsite.symlink_to(tmp_path / "large-disk")
        machine.offsite = tmp_path / "large-disk"
    (machine.offsite / "archive").mkdir(parents=True)
    old = [subprocess.run(["mktemp", str(machine.offsite / ".loom-pull.XXXXXX")], check=True,
                          capture_output=True, text=True).stdout.strip() for _ in range(9)]
    running = machine.offsite / ".loom-pull.Now123"
    running.touch()
    theirs = [machine.offsite / other for other in (
        ".loom-pull.before-upgrade.db", ".loom-pull.abcde", ".loom-pull.abcdefg",
        ".loom-pull.abc-ef", ".loom-pull.abc.ef", ".LOOM-PULL.abcdef", "x.loom-pull.abcdef",
        "archive/.loom-pull.abcdef")]
    for file in theirs:
        file.write_bytes(b"the operator's")
    directory, link = machine.offsite / ".loom-pull.folder", machine.offsite / ".loom-pull.linked"
    directory.mkdir()
    link.symlink_to(theirs[0])
    for file in (*old, *theirs, directory, link):
        os.utime(file, (time.time() - 3 * 86400,) * 2, follow_symlinks=False)
    done = machine.pull(START)
    here = {str(p.relative_to(machine.offsite)) for p in machine.offsite.rglob("*")}
    assert here == {name, "archive", *(str(p.relative_to(machine.offsite))
                                       for p in (running, *theirs, directory, link))}
    assert (done.returncode, done.stderr) == (0, "")


def test_the_script_works_with_the_date_command_of_this_machine(tmp_path):
    """GNU on Linux, BSD on macOS: the two spellings the script tries."""
    machine = Machine(tmp_path)
    (machine.bin / "date").unlink()
    now = datetime.now(timezone.utc)
    machine.backup(now - timedelta(hours=14))
    assert _alerts(machine.pull(now))
    machine.backup(now - timedelta(hours=1))
    assert not _alerts(machine.pull(now))
