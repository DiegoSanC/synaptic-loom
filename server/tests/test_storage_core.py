"""Which store the server and `server.admin` use: configuration only, no PostgreSQL needed.

`LOOM_DB_BACKEND` is `postgresql` or `sqlite`; `LOOM_DATABASE_URL` is a secret;
`LOOM_DB` alone keeps selecting an existing SQLite file. Nothing falls back in silence.
"""
import os
import socket
import sqlite3
import subprocess
import sys
import time
import traceback
from pathlib import Path

import pytest

from server import db, storage

REPO = Path(__file__).parents[2]
SECRET = "hunter2-secret"
URL = f"postgresql://loom:{SECRET}@db.example.test:5432/loom"
VARIABLES = ("LOOM_DB_BACKEND", "LOOM_DATABASE_URL", "LOOM_DB")


@pytest.fixture
def configure(monkeypatch):
    def _set(**values):
        for name in VARIABLES:
            monkeypatch.delenv(name, raising=False)
        for name, value in values.items():
            monkeypatch.setenv(name, value)
    return _set


# --------------------------------------------------------------------------- #
# The selection matrix                                                         #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("environ, path", [
    ({"LOOM_DB": "/srv/loom.db"}, "/srv/loom.db"),
    ({"LOOM_DB_BACKEND": "sqlite", "LOOM_DB": "/srv/loom.db"}, "/srv/loom.db"),
    ({"LOOM_DB_BACKEND": "sqlite"}, "./loom.db"),
])
def test_a_sqlite_configuration_names_its_file(environ, path):
    assert storage.settings(environ) == storage.SQLite(path)


@pytest.mark.parametrize("url", [URL, URL.replace("postgresql://", "postgres://"),
                                 "postgresql:///loom?host=/run/postgresql"])
@pytest.mark.parametrize("backend", [{}, {"LOOM_DB_BACKEND": "postgresql"}])
def test_a_database_url_selects_postgresql(url, backend):
    assert storage.settings({"LOOM_DATABASE_URL": url, **backend}) == storage.PostgreSQL(url)


@pytest.mark.parametrize("environ, named", [
    ({}, "LOOM_DATABASE_URL"),                                      # the default is PostgreSQL
    ({"LOOM_DB_BACKEND": "postgresql"}, "LOOM_DATABASE_URL"),
    ({"LOOM_DB_BACKEND": ""}, "LOOM_DB_BACKEND"),
    ({"LOOM_DB_BACKEND": "mysql", "LOOM_DB": "x.db"}, "LOOM_DB_BACKEND"),
    ({"LOOM_DB_BACKEND": "SQLite", "LOOM_DB": "x.db"}, "LOOM_DB_BACKEND"),
    ({"LOOM_DB": ""}, "LOOM_DB"),
    ({"LOOM_DB": "  "}, "LOOM_DB"),
    ({"LOOM_DB_BACKEND": "sqlite", "LOOM_DB": ""}, "LOOM_DB"),
    ({"LOOM_DATABASE_URL": ""}, "LOOM_DATABASE_URL"),
    ({"LOOM_DATABASE_URL": " "}, "LOOM_DATABASE_URL"),
    ({"LOOM_DATABASE_URL": "", "LOOM_DB": "x.db"}, "LOOM_DATABASE_URL"),
    ({"LOOM_DATABASE_URL": URL, "LOOM_DB": "x.db"}, "LOOM_DB"),
    ({"LOOM_DB_BACKEND": "postgresql", "LOOM_DATABASE_URL": URL, "LOOM_DB": "x.db"}, "LOOM_DB"),
    ({"LOOM_DB_BACKEND": "sqlite", "LOOM_DATABASE_URL": URL}, "LOOM_DATABASE_URL"),
    ({"LOOM_DB_BACKEND": "postgresql", "LOOM_DB": "x.db"}, "LOOM_DB"),
    ({"LOOM_DB": URL}, "LOOM_DATABASE_URL"),
    ({"LOOM_DATABASE_URL": f"mysql://loom:{SECRET}@h/loom"}, "LOOM_DATABASE_URL"),
    ({"LOOM_DATABASE_URL": f"host=h password={SECRET} dbname=d"}, "LOOM_DATABASE_URL"),
    ({"LOOM_DATABASE_URL": f"postgresql://loom:{SECRET}@h:port/loom"}, "LOOM_DATABASE_URL"),
    ({"LOOM_DATABASE_URL": f"postgresql://loom:{SECRET}@h/loom?nonsense={SECRET}"},
     "LOOM_DATABASE_URL"),
    ({"LOOM_DATABASE_URL": f"{URL}?connect_timeout=soon"}, "connect_timeout"),
    ({"LOOM_DATABASE_URL": "postgresql://"}, "LOOM_DATABASE_URL"),
    ({"LOOM_DATABASE_URL": f"postgresql://loom:{SECRET}@h"}, "LOOM_DATABASE_URL"),  # no database
    ({"LOOM_DATABASE_URL": "postgresql:///loom"}, "LOOM_DATABASE_URL"),             # no host
])
def test_an_ambiguous_or_invalid_configuration_is_refused_without_its_secret(environ, named):
    with pytest.raises(storage.ConfigError) as refused:
        storage.settings(environ)
    assert named in str(refused.value)
    shown = "".join(traceback.format_exception(refused.value)) + repr(refused.value)
    assert SECRET not in shown
    assert refused.value.__context__ is None and refused.value.__cause__ is None


def test_the_settings_never_show_the_url():
    chosen = storage.settings({"LOOM_DATABASE_URL": URL})
    assert SECRET not in repr(chosen) + str(chosen) + f"{chosen}"
    assert "db.example.test" not in repr(chosen)


# --------------------------------------------------------------------------- #
# Every connection uses those settings                                         #
# --------------------------------------------------------------------------- #
def test_an_explicit_path_is_a_native_sqlite_connection_whatever_the_environment(
        configure, tmp_path):
    configure(LOOM_DATABASE_URL=URL)
    conn = db.init_db(str(tmp_path / "explicit.db"))
    try:
        assert type(conn) is sqlite3.Connection
    finally:
        conn.close()
    conn = db.connect(str(tmp_path / "explicit.db"))
    assert type(conn) is sqlite3.Connection
    conn.close()


def test_a_path_object_opens_that_file(tmp_path):
    conn = db.init_db(tmp_path / "explicit.db")
    conn.close()
    assert (tmp_path / "explicit.db").exists()


@pytest.mark.parametrize("name", ["postgresql/loom.db", "postgres-17/loom.db",
                                  "postgresql:loom.db", "a:b/loom.db", " spaced dir/loom.db"])
@pytest.mark.parametrize("kind", [str, Path, os.fsencode])
def test_an_ordinary_path_is_not_taken_for_a_url(tmp_path, kind, name):
    file = tmp_path / name
    file.parent.mkdir(exist_ok=True)
    db.init_db(kind(file)).close()
    assert file.is_file()


def test_loom_db_alone_still_opens_that_file(configure, tmp_path):
    configure(LOOM_DB=str(tmp_path / "old.db"))
    conn = db.init_db()
    try:
        assert type(conn) is sqlite3.Connection
        assert conn.execute("PRAGMA database_list").fetchone()[2] == os.path.realpath(
            tmp_path / "old.db")
    finally:
        conn.close()


@pytest.mark.parametrize("opened", [db.connect, db.init_db])
def test_no_configuration_opens_nothing(configure, tmp_path, monkeypatch, opened):
    configure()
    monkeypatch.chdir(tmp_path)
    with pytest.raises(storage.ConfigError):
        opened()
    assert list(tmp_path.iterdir()) == []      # no ./loom.db by accident


UNREACHABLE = f"postgresql://loom:{SECRET}@127.0.0.1:1/loom?connect_timeout=2"


def test_an_unreachable_server_is_an_error_without_the_secret_and_no_file(
        configure, tmp_path, monkeypatch):
    configure(LOOM_DATABASE_URL=UNREACHABLE)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(storage.ConnectionFailed) as failed:
        db.connect()
    shown = "".join(traceback.format_exception(failed.value)) + repr(failed.value)
    assert "LOOM_DATABASE_URL" in shown and SECRET not in shown
    assert failed.value.__context__ is None
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("query", ["", "?connect_timeout=0", "?connect_timeout=-1",
                                   "?connect_timeout=999999999999"])
def test_a_server_that_accepts_and_never_answers_is_given_up_in_time(
        configure, monkeypatch, query):
    monkeypatch.setattr(storage, "_CONNECT_TIMEOUT_S", 2)
    monkeypatch.setattr(storage, "_CONNECT_TIMEOUT_MAX_S", 2)
    with socket.create_server(("127.0.0.1", 0)) as silent:
        configure(LOOM_DATABASE_URL=f"postgresql://loom:{SECRET}@127.0.0.1:"
                                    f"{silent.getsockname()[1]}/loom{query}")
        began = time.monotonic()
        with pytest.raises(storage.ConnectionFailed, match="timed out"):
            db.connect()
    assert time.monotonic() - began < 10


# --------------------------------------------------------------------------- #
# The two processes read the same configuration                                #
# --------------------------------------------------------------------------- #
def _environ(tmp_path, **values) -> dict:
    kept = {k: v for k, v in os.environ.items() if not k.startswith(("LOOM_", "PG", "FLY_"))}
    return {**kept, "HOME": str(tmp_path), "PYTHONPATH": f"{REPO / 'client'}:{REPO}", **values}


def _run(tmp_path, *argv, **values) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, *argv], cwd=tmp_path, capture_output=True, text=True,
                          timeout=60, env=_environ(tmp_path, **values))


BROKEN = [({}, "LOOM_DATABASE_URL"),
          ({"LOOM_DB_BACKEND": "oracle"}, "LOOM_DB_BACKEND"),
          ({"LOOM_DATABASE_URL": URL, "LOOM_DB": "x.db"}, "LOOM_DB"),
          ({"LOOM_DATABASE_URL": UNREACHABLE}, "LOOM_DATABASE_URL")]


@pytest.mark.parametrize("values, named", BROKEN)
def test_admin_reports_a_broken_configuration_in_one_line(tmp_path, values, named):
    ran = _run(tmp_path, "-m", "server.admin", "listusers", **values)
    assert ran.returncode == 1 and ran.stdout == ""
    assert ran.stderr.startswith("error: ") and named in ran.stderr
    assert "Traceback" not in ran.stderr and SECRET not in ran.stderr
    assert not list(tmp_path.glob("*.db"))


@pytest.mark.parametrize("values, named", BROKEN)
def test_the_server_does_not_start_with_a_broken_configuration(tmp_path, values, named):
    ran = _run(tmp_path, "-m", "uvicorn", "server.app:app", "--port", "0", **values)
    assert ran.returncode != 0
    assert named in ran.stderr and SECRET not in ran.stdout + ran.stderr
    assert not list(tmp_path.glob("*.db"))


# A database URL where a SQLite path belongs. Every part of it is a marker, and the
# directory does not exist: SQLite would create a file of that name, or show it in an error.
MISPLACED = "postgresql://marker-user:marker-pw@marker-host/marker-db"
URLS = [MISPLACED, MISPLACED.replace("postgresql", "postgres"), f"/data/{MISPLACED}",
        f" {MISPLACED}", "sqlite:///marker.db"]


@pytest.mark.parametrize("backend", [{}, {"LOOM_DB_BACKEND": "sqlite"}])
@pytest.mark.parametrize("url", URLS)
def test_admin_refuses_a_url_in_loom_db_without_repeating_it(tmp_path, url, backend):
    ran = _run(tmp_path, "-m", "server.admin", "listusers", LOOM_DB=url, **backend)
    assert ran.returncode == 1 and ran.stdout == ""
    assert ran.stderr.startswith("error: LOOM_DB ") and "Traceback" not in ran.stderr
    assert "marker" not in ran.stderr
    assert list(tmp_path.iterdir()) == []


def test_the_server_refuses_a_url_in_loom_db_without_repeating_it(tmp_path):
    ran = _run(tmp_path, "-m", "uvicorn", "server.app:app", "--port", "0", LOOM_DB=MISPLACED)
    assert ran.returncode != 0 and "LOOM_DB " in ran.stderr
    assert "marker" not in ran.stdout + ran.stderr
    assert list(tmp_path.iterdir()) == []


# `Path` turns the `//` of a URL into `/`.
OPEN_A_URL = """
import os, pathlib, sys
from server import db
touched = []
sys.addaudithook(lambda event, args: touched.append(event) if event.startswith(
    ("sqlite3.", "socket.", "os.mkdir", "os.listdir")) or event == "open" else None)
kind, opened, url = sys.argv[1:]
given = {"str": (url,), "Path": (pathlib.Path(url),), "LOOM_DB": ()}[kind]
if kind == "LOOM_DB":
    os.environ["LOOM_DB"] = url
try:
    getattr(db, opened)(*given)
except Exception as exc:
    print(type(exc).__name__, exc, touched)
"""


@pytest.mark.parametrize("opened", ["connect", "init_db"])
@pytest.mark.parametrize("kind, error", [("str", "ValueError"), ("Path", "ValueError"),
                                         ("LOOM_DB", "ConfigError")])
def test_a_url_as_a_path_is_refused_before_any_file_or_socket(tmp_path, kind, error, opened):
    ran = _run(tmp_path, "-c", OPEN_A_URL, kind, opened, MISPLACED)
    assert ran.returncode == 0, ran.stderr
    assert ran.stdout.startswith(f"{error} ") and ran.stdout.endswith(" []\n"), ran.stdout
    assert "marker" not in ran.stdout + ran.stderr
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("opened", [db.connect, db.init_db])
@pytest.mark.parametrize("scheme", ["postgresql", "postgres", "PostgreSQL", "postgresql+psycopg"])
@pytest.mark.parametrize("prefix", ["", " ", "data", "data/deeper", "db="])
def test_a_url_composed_into_a_path_is_refused_also_where_sqlite_could_open_it(
        tmp_path, monkeypatch, opened, scheme, prefix):
    """The directory that the normalized URL names exists, so nothing but the refusal keeps
    SQLite from creating a file there."""
    monkeypatch.chdir(tmp_path)
    url = MISPLACED.replace("postgresql", scheme)
    joined = f"{prefix}/{url}" if prefix.startswith("data") else f"{prefix}{url}"
    for path in (Path(joined), tmp_path / joined):
        path.parent.mkdir(parents=True, exist_ok=True)
        with pytest.raises(ValueError) as refused:
            opened(path)
        assert "marker" not in str(refused.value)
        assert list(path.parent.iterdir()) == []


def test_an_explicit_sqlite_file_needs_no_postgresql_driver(tmp_path):
    ran = _run(tmp_path, "-c",
               "import sys; sys.modules['psycopg'] = None\n"
               "import server.app\nfrom server import db\ndb.init_db().close()",
               LOOM_DB=str(tmp_path / "loom.db"))
    assert ran.returncode == 0, ran.stderr
