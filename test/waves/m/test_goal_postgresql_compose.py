"""FROZEN GOAL — the PostgreSQL Compose example (`deploy/compose/compose.postgresql.yml`).
Read-only to implementers.

The boundary is the REAL Compose file and the repo's own ``Dockerfile``, driven with
``docker compose``; the database is a real PostgreSQL 17 in a container of its own that
this wave starts, standing in for the one an operator already runs. Everything is
synthetic, and every container, network and image carries this run's own project name.

No fixed subnet: Docker picks the network, so this stack needs no host lock and must not
have a ``compose.goal.yml`` (``test/waves/README.md``).

The tests that need the server's own PostgreSQL support say so through
``_require_postgresql``: without it they skip, and under ``LOOM_GATE=1`` they fail.

Run: .venv/bin/python -m pytest test/waves/m/test_goal_postgresql_compose.py -q
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import _goalkit as kit  # noqa: E402

REPO_ROOT = kit.REPO_ROOT
COMPOSE_FILE = REPO_ROOT / "deploy" / "compose" / "compose.postgresql.yml"
LOOM_GATE = os.environ.get("LOOM_GATE") == "1"

# --------------------------------------------------------------------------- #
# Contract literals (duplicated, never imported)                               #
# --------------------------------------------------------------------------- #
INTERNAL_PORT = 8080                # the Dockerfile CMD's --port
GRACEFUL_SHUTDOWN_S = 25            # the Dockerfile CMD's --timeout-graceful-shutdown
SQLITE_PROJECT = "loom"             # docker-compose.yml's project: another deployment
# Where the file mounts the operator's CA certificate: what `sslrootcert` names in the URL.
CA_IN_CONTAINER = "/etc/loom/postgresql-ca.crt"
# Generated, so no credential-shaped literal is in the repo. `$` is what Compose would
# interpolate, and `%24` what a careless decode would turn into one.
PASSWORD = f"goal$m%24{uuid.uuid4().hex}"


def _require(reason: str) -> None:
    if LOOM_GATE:
        pytest.fail(f"LOOM_GATE=1 forbids skipping — {reason}")
    pytest.skip(reason)


def _docker(*args: str, timeout: int = 300) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)


class Stack:
    """The production file under a project name, an env file and a port of its own."""

    def __init__(self, work: Path, url: str | None, *, network: str | None = None,
                 ca: Path | None = None):
        self.project = f"loom-goal-m-{uuid.uuid4().hex[:10]}"
        self.port = kit.find_free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.env_file = work / f"{self.project}.env"
        # Written as docs/DATABASE.md tells the operator to: the value in single quotes.
        self.env_file.write_text(
            (f"LOOM_DATABASE_URL='{url}'\n" if url is not None else "")
            + (f"LOOM_DATABASE_CA_FILE={ca}\n" if ca is not None else "")
            + f"LOOM_PORT={self.port}\n", encoding="utf-8")
        self.files = [COMPOSE_FILE]
        if network is not None:
            layer = work / f"{self.project}.yml"
            layer.write_text("networks:\n  default:\n    external: true\n"
                             f"    name: {network}\n", encoding="utf-8")
            self.files.append(layer)

    def compose(self, *args: str, project: bool = True,
                timeout: int = 1800) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("LOOM_", "COMPOSE_"))}
        named = ["-p", self.project] if project else []
        files = [arg for path in self.files for arg in ("-f", str(path))]
        return subprocess.run(
            ["docker", "compose", *named, "--env-file", str(self.env_file), *files, *args],
            capture_output=True, text=True, timeout=timeout, env=env)

    def container(self) -> str:
        found = self.compose("ps", "-aq", "loom")
        assert found.returncode == 0 and found.stdout.strip(), found.stderr
        return found.stdout.strip()

    def logs(self) -> str:
        done = self.compose("logs", "--no-color", "loom")
        return done.stdout + done.stderr

    def remove(self) -> None:
        self.compose("down", "-v", "--rmi", "local", "--remove-orphans", "--timeout", "30")


@pytest.fixture
def make_stack(tmp_path):
    if shutil.which("docker") is None:
        _require("the Compose stack is the boundary (AGENTS.md §10)")
    stacks: list[Stack] = []

    def make(url: str | None, **kwargs) -> Stack:
        stacks.append(Stack(tmp_path, url, **kwargs))
        return stacks[-1]

    yield make
    for stack in stacks:
        stack.remove()


def _unreachable_url() -> str:
    return f"postgresql://loom:{PASSWORD}@db.invalid:5432/loom"


# --------------------------------------------------------------------------- #
# The file                                                                     #
# --------------------------------------------------------------------------- #
def test_the_stack_is_the_server_alone_on_loopback_with_the_operators_url(make_stack):
    """One service, no database of its own, no place to keep data, nothing published beyond
    this host, and no fixed subnet that could collide on somebody else's."""
    stack = make_stack(_unreachable_url())
    shown = stack.compose("config", "--format", "json", project=False)
    assert shown.returncode == 0, shown.stderr
    config = json.loads(shown.stdout)

    assert set(config["services"]) == {"loom"}, sorted(config["services"])
    assert not config.get("volumes"), config.get("volumes")
    assert config["name"] != SQLITE_PROJECT, (
        "sharing the SQLite stack's project would make `up` replace that server")
    assert not any((net or {}).get("ipam", {}).get("config")
                   for net in config["networks"].values()), config["networks"]

    loom = config["services"]["loom"]
    assert Path(loom["build"]["context"]) == REPO_ROOT, loom["build"]
    assert loom["build"].get("dockerfile", "Dockerfile") == "Dockerfile", loom["build"]
    assert not loom["build"].get("args"), "a build argument stays in the image's history"
    # The one mount is the CA certificate: a file, read-only, empty unless it is named, and
    # never made up by Docker when the name is wrong.
    [mount] = loom["volumes"]
    assert (mount["type"], mount["source"], mount["target"], mount["read_only"]) == (
        "bind", "/dev/null", CA_IN_CONTAINER, True), mount
    assert not mount.get("bind", {}).get("create_host_path"), mount
    assert [(p["host_ip"], p["published"], p["target"]) for p in loom["ports"]] == [
        ("127.0.0.1", str(stack.port), INTERNAL_PORT)], loom["ports"]
    assert loom["environment"]["LOOM_DATABASE_URL"].replace("$$", "$") == _unreachable_url()
    assert "LOOM_DB" not in loom["environment"], loom["environment"].keys()
    assert loom["environment"]["LOOM_CLIENT_IP_SOURCE"] == "peer"
    assert "LOOM_PUBLIC_URL" not in {k for k, v in loom["environment"].items() if v == ""}, (
        "an unset public URL must stay unset, not become an empty one")
    grace = re.fullmatch(r"(\d+)s", loom["stop_grace_period"])
    assert grace and int(grace[1]) >= GRACEFUL_SHUTDOWN_S + 5, loom["stop_grace_period"]

    text = COMPOSE_FILE.read_text(encoding="utf-8")
    assert not re.search(r"postgres(ql)?://[^\s:]+:[^\s@]+@", text), (
        "the example must hold no URL with a password, not even an invented one")


@pytest.mark.parametrize("url", [None, ""], ids=["missing", "blank"])
def test_without_a_url_compose_refuses_and_names_it(make_stack, url):
    refused = make_stack(url).compose("config", "--quiet")
    assert refused.returncode != 0, "the stack must not start on a database nobody named"
    assert "LOOM_DATABASE_URL" in refused.stderr, refused.stderr


def test_the_container_gets_the_url_as_written_and_no_data_directory(make_stack):
    """The process the image starts under this file: `app`, the URL byte for byte (Compose
    must not interpolate the `$` in a password), and no /data. No database involved."""
    probe = ("import json, os, pwd; print(json.dumps([pwd.getpwuid(os.getuid()).pw_name, "
             "os.environ['LOOM_DATABASE_URL'], os.path.lexists('/data')]))")
    ran = make_stack(_unreachable_url()).compose(
        "run", "--rm", "--build", "-T", "loom", "python", "-c", probe)
    assert ran.returncode == 0, ran.stderr[-3000:]
    assert json.loads(ran.stdout.strip().splitlines()[-1]) == [
        "app", _unreachable_url(), False]


# --------------------------------------------------------------------------- #
# The server on a real PostgreSQL                                              #
# --------------------------------------------------------------------------- #
def _require_postgresql(stack: Stack) -> None:
    """Without a driver in the image the server cannot be on PostgreSQL at all."""
    probe = stack.compose("run", "--rm", "--build", "-T", "loom",
                          "python", "-c", "import psycopg, server.storage")
    if probe.returncode != 0:
        assert "ModuleNotFoundError" in probe.stderr, probe.stderr[-3000:]
        _require("this server has no PostgreSQL support yet")


@contextmanager
def _postgresql(*aliases: str) -> Iterator[tuple[str, str, str]]:
    """(network, container, URL): an empty PostgreSQL 17 that answers to `aliases` on a
    network of its own; the URL names the first."""
    try:
        from server.tests.pg_support import postgres
    except ImportError:
        _require("server/tests/pg_support.py is not here yet")
    network = f"loom-goal-m-{uuid.uuid4().hex[:10]}-net"
    made = _docker("network", "create", network)
    assert made.returncode == 0, made.stderr
    try:
        with postgres() as url:
            parts = urlsplit(url)
            running = _docker("ps", "--format", "{{.ID}} {{.Ports}}").stdout.splitlines()
            container = next(line.split()[0] for line in running
                             if f"127.0.0.1:{parts.port}->5432/" in line)
            joined = _docker("network", "connect",
                             *(arg for alias in aliases for arg in ("--alias", alias)),
                             network, container)
            assert joined.returncode == 0, joined.stderr
            yield network, container, url.replace(f"@127.0.0.1:{parts.port}/",
                                                  f"@{aliases[0]}:5432/")
    finally:
        removed = _docker("network", "rm", network)
        assert removed.returncode == 0, removed.stderr


@pytest.fixture
def database():
    with _postgresql("db") as (network, _container, url):
        yield network, url


def _failed_start(stack: Stack, password: str, reason: str) -> None:
    """Run the server as deployed, to its end: it tried to connect and gave up for `reason`.

    Compose also exits non-zero when it never starts a container, `docker diff` of a
    container that is not there prints nothing, and a URL the server refuses to read stops
    it before it connects. So this asserts that the application itself ran and what the
    connection failed with, before it asserts what is absent.
    """
    name = f"{stack.project}-failed"
    try:
        ran = stack.compose("run", "--build", "-T", "--name", name, "loom", timeout=300)
        output = ran.stdout + ran.stderr
        assert password not in output, "the password is in the output"
        inspected = _docker("inspect", "-f", "{{json .State}}", name)
        assert inspected.returncode == 0, f"no container was created:\n{output[-3000:]}"
        state = json.loads(inspected.stdout)
        assert state["Status"] == "exited" and not state["StartedAt"].startswith("0001"), state
        assert state["ExitCode"] == ran.returncode != 0, (state, ran.returncode)
        assert "Application startup failed" in output, (
            f"the server must have been the one to stop:\n{output[-3000:]}")
        failure = f"cannot connect to the PostgreSQL of LOOM_DATABASE_URL: {reason}"
        assert failure in output, f"not the connection failure expected:\n{output[-3000:]}"
        written = _docker("diff", name)
        assert written.returncode == 0, written.stderr
        assert written.stdout.strip(), "a server that ran leaves at least Python's caches"
        changed = [line.split(" ", 1)[1] for line in written.stdout.splitlines()]
        assert not [path for path in changed if ".db" in path
                    or path == "/data" or path.startswith("/data/")], changed
    finally:
        _docker("rm", "-f", name)


def test_the_logbook_is_in_postgresql_and_outlives_the_container(database, make_stack):
    """`up`, the operator's CLI and a client, then `down` and `up`: with no volume in the
    file, what the second container answers can only come from PostgreSQL. `database` comes
    first so that the stack is off its network before it goes."""
    network, url = database
    password = urlsplit(url).password
    stack = make_stack(url, network=network)
    _require_postgresql(stack)

    def up() -> str:
        started = stack.compose("up", "-d", "--build", "--wait", "--wait-timeout", "120")
        assert started.returncode == 0, f"{started.stderr[-2000:]}\n{stack.logs()[-3000:]}"
        return stack.container()

    container = up()
    made = stack.compose("exec", "-T", "-u", "app", "loom", "python", "-m", "server.admin",
                         "adduser", "--name", "goal-m", "--email", "goal-m@example.invalid")
    assert made.returncode == 0, made.stderr
    auth = {"Authorization": f"Bearer {kit.parse_admin_token(made.stdout)}"}
    remote = "git@github.com:example-group/postgresql-compose.git"
    project = requests.post(f"{stack.url}/api/projects", timeout=15, headers=auth,
                            json={"remote_url": remote})
    assert project.status_code == 201, project.text
    entry = requests.post(f"{stack.url}/api/entries", timeout=15, headers=auth, json={
        "project_remote": remote, "session_id": "goal-m",
        "content_md": "# The capybara decision", "content_hash": uuid.uuid4().hex})
    assert entry.status_code == 201, entry.text

    process = _docker("exec", container, "python", "-c",
                      "import os, pwd; print(pwd.getpwuid(os.stat('/proc/1').st_uid).pw_name, "
                      "os.path.lexists('/data')); print(open('/proc/1/cmdline').read())")
    assert process.stdout.split()[:2] == ["app", "False"], process.stdout + process.stderr
    assert password not in process.stdout, "the URL must not be on the command line"
    written = _docker("diff", container)
    assert written.returncode == 0, written.stderr
    assert ".db" not in written.stdout, (
        f"no database file on the container's disk: {written.stdout}")
    first_logs = stack.logs()

    down = stack.compose("down", "--timeout", "30")
    assert down.returncode == 0, down.stderr
    assert up() != container
    for params in ({}, {"q": "capybara"}):      # a read, then a search
        found = requests.get(f"{stack.url}/api/projects/{project.json()['id']}/entries",
                             timeout=15, headers=auth, params=params)
        assert found.status_code == 200, f"{params}: {found.text}"
        assert [e["id"] for e in found.json()["entries"]] == [entry.json()["id"]], (
            f"{params}: {found.text}")
    assert password not in first_logs + stack.logs(), "the URL's password is in the log"


def test_a_database_that_does_not_answer_stops_the_server(database, make_stack):
    """No fallback: the process ends, says nothing of the URL and leaves no file. The host
    is there and refuses the port, so the server did go to the network."""
    network, url = database
    stack = make_stack(url.replace("@db:5432/", "@db:5433/"), network=network)
    _require_postgresql(stack)
    _failed_start(stack, urlsplit(url).password, "connection refused")


# --------------------------------------------------------------------------- #
# TLS to the database                                                          #
# --------------------------------------------------------------------------- #
# https://www.postgresql.org/docs/17/libpq-ssl.html: `verify-full` checks the chain up to
# the root certificate `sslrootcert` names, and that the certificate is for the URL's host.
# A CA made for this test, in the database's own container: its key is never on this host.
_MAKE_CERTIFICATES = r"""
set -eu; umask 077; mkdir /tmp/tls; cd /tmp/tls
key='-newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes'
for ca in ca other-ca; do
  openssl req -x509 $key -days 2 -subj "/CN=goal-m $ca" -keyout $ca.key -out $ca.crt
done
openssl req $key -subj /CN=db -keyout server.key -out server.csr
echo subjectAltName=DNS:db > san
openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial -days 2 \
  -extfile san -out server.crt
sed -i 's/^host /hostssl /' "$PGDATA/pg_hba.conf"
"""


@dataclass(frozen=True)
class TLSDatabase:
    network: str
    url: str            # host `db`, the name in the certificate
    ca: Path            # the CA that signed it
    other_ca: Path      # one that did not


@pytest.fixture
def tls_database(tmp_path):
    """PostgreSQL 17 with a certificate for `db`, which refuses a connection without TLS. It
    answers to `elsewhere` too, a name its certificate does not have."""
    with _postgresql("db", "elsewhere") as (network, container, url):
        def as_postgres(*command: str) -> str:
            done = _docker("exec", "-u", "postgres", container, *command)
            assert done.returncode == 0, done.stderr
            return done.stdout

        def sql(*statements: str) -> str:
            return as_postgres("psql", "-U", "loom", "-d", "loom", "-qtA", *(
                arg for statement in statements for arg in ("-c", statement)))

        as_postgres("sh", "-c", _MAKE_CERTIFICATES)
        authorities = []
        for name in ("ca", "other-ca"):
            authorities.append(tmp_path / f"{name}.crt")
            authorities[-1].write_text(as_postgres("cat", f"/tmp/tls/{name}.crt"))
            authorities[-1].chmod(0o644)
        sql("ALTER SYSTEM SET ssl_cert_file = '/tmp/tls/server.crt'",
            "ALTER SYSTEM SET ssl_key_file = '/tmp/tls/server.key'",
            "ALTER SYSTEM SET ssl = on", "SELECT pg_reload_conf()")
        deadline = time.monotonic() + 30
        while sql("SHOW ssl").strip() != "on":
            assert time.monotonic() < deadline, "PostgreSQL did not turn TLS on"
            time.sleep(0.2)
        yield TLSDatabase(network, f"{url}?sslmode=verify-full&sslrootcert={CA_IN_CONTAINER}",
                          *authorities)


def test_the_operators_ca_file_makes_verify_full_work(tls_database, make_stack):
    """docs/DATABASE.md's recipe: the CA file in `.env`, its path in the container in the
    URL, and nothing else. `listusers` is the guide's own check."""
    stack = make_stack(tls_database.url, network=tls_database.network, ca=tls_database.ca)
    _require_postgresql(stack)
    checked = stack.compose("run", "--rm", "--build", "-T", "loom",
                            "python", "-m", "server.admin", "listusers")
    assert checked.returncode == 0, checked.stderr[-3000:]
    assert checked.stdout.strip().splitlines()[-1] == "(no users)", checked.stdout

    started = stack.compose("up", "-d", "--wait", "--wait-timeout", "120")
    assert started.returncode == 0, f"{started.stderr[-2000:]}\n{stack.logs()[-3000:]}"
    assert requests.get(f"{stack.url}/api/health", timeout=10).status_code == 200
    mounts = json.loads(_docker("inspect", "-f", "{{json .Mounts}}", stack.container()).stdout)
    assert [(m["Type"], m["Destination"], m["RW"]) for m in mounts] == [
        ("bind", CA_IN_CONTAINER, False)], mounts


@pytest.mark.parametrize("wrong", ["another-ca", "no-ca-file", "another-host-name"])
def test_verify_full_refuses_a_server_it_cannot_verify(tls_database, make_stack, wrong):
    """The same server each time, and it answers: only the verification can stop these."""
    url, ca = tls_database.url, tls_database.ca
    if wrong == "another-ca":
        ca = tls_database.other_ca
    elif wrong == "no-ca-file":
        ca = None
    else:
        url = url.replace("@db:", "@elsewhere:")
    stack = make_stack(url, network=tls_database.network, ca=ca)
    _require_postgresql(stack)
    _failed_start(stack, urlsplit(url).password, "TLS certificate problem")


def test_a_ca_file_that_is_not_there_is_refused_and_not_created(make_stack, tmp_path):
    """Docker would otherwise make a directory with that name on the host and mount it."""
    missing = tmp_path / "missing-ca.crt"
    ran = make_stack(_unreachable_url(), ca=missing).compose(
        "run", "--rm", "--build", "-T", "loom", "true")
    assert ran.returncode != 0
    assert str(missing) in ran.stderr, ran.stderr[-2000:]
    assert not missing.exists()
