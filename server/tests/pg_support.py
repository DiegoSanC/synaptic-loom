"""A disposable PostgreSQL 17 for a test: ``with postgres() as url: ...``.

Each block gets its own container, so its own empty database, on a loopback port Docker
picks. The data directory is a tmpfs: nothing is stored outside the container, and the
container is removed when the block ends, also when it raises. Nothing here imports the
product or a PostgreSQL driver, and nothing prints the URL, which holds a password: it is
a :class:`Secret`.

The URL is all a client in the test process needs. libpq would also read the ``PG*``
variables of the machine, and some of them win over the URL, so a block takes them out of
the environment and puts them back when it ends.

Docker is the boundary (AGENTS.md §10), and only an engine on this machine: whatever
``DOCKER_HOST`` or the current context selects must be a local Unix socket, which is checked
before anything is sent to it. As in ``test/waves``, a machine without such an engine skips
the test that needs it, and under ``LOOM_GATE=1`` that is a failure. A container that does
not start is always a failure.

A test process killed by a signal cannot clean up. What it leaves carries :data:`LABEL`:
``docker ps -a --filter label=loom.test=pg_support``.
"""
from __future__ import annotations

import os
import secrets
import shutil
import socket
import struct
import subprocess
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from functools import partial

import pytest

IMAGE = "postgres:17"
LABEL = "loom.test=pg_support"
_NAME = "loom"                  # the user and the database
_RUN_TIMEOUT_S = 600            # the first run on a machine pulls the image
_READY_TIMEOUT_S = 90
# The protocol's SSLRequest. A server answers one byte, before any authentication.
_SSL_REQUEST = struct.pack("!ii", 8, 80877103)
Docker = Callable[..., subprocess.CompletedProcess]


class Secret(str):
    """Text that works as text and whose ``repr`` does not show it. pytest prints the
    ``repr`` of the arguments of a function that fails, and of what they hold.

    A string made from one (``+``, ``replace``, an f-string) is plain: wrap it again."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "<secret>"


def _run(endpoint: str | None, *args: str, timeout: int = 60,
         env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    host = {"DOCKER_HOST": endpoint} if endpoint else {}
    try:
        return subprocess.run(["docker", *args], capture_output=True, text=True,
                              timeout=timeout, env={**os.environ, **host, **(env or {})})
    except subprocess.TimeoutExpired:
        pass
    # Raised here, so that no traceback goes through a call that holds the environment.
    raise RuntimeError(f"docker {args[0]} did not end in {timeout} s")


def _unavailable(reason: str) -> None:
    reason += ", and a PostgreSQL test needs a real server"
    if os.environ.get("LOOM_GATE") == "1":
        pytest.fail(f"LOOM_GATE=1 forbids skipping: {reason}")
    pytest.skip(reason)


def local_endpoint() -> str:
    """The socket of the engine the caller's Docker settings select. Reads settings only:
    no engine is contacted, and one that is not on a local Unix socket never will be."""
    if shutil.which("docker") is None:
        _unavailable("docker is not installed")
    selected = _run(None, "context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    endpoint = selected.stdout.strip()
    if selected.returncode != 0 or not endpoint.startswith("unix:///"):
        _unavailable("the selected Docker engine is not on a local Unix socket")
    return endpoint


def local_docker() -> Docker:
    """The ``docker`` command, tied to the engine :func:`local_endpoint` has checked."""
    docker = partial(_run, local_endpoint())
    if docker("version", "--format", "{{.Server.Version}}").returncode != 0:
        _unavailable("the Docker daemon does not answer")
    return docker


def _answers(port: int) -> bool:
    """Does PostgreSQL itself answer there? Docker's proxy accepts a connection before the
    server listens, and the server the image runs while it initialises has no TCP port."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2) as conn:
            conn.sendall(_SSL_REQUEST)
            return conn.recv(1) in (b"S", b"N")
    except OSError:
        return False


def _wait_until_ready(docker: Docker, container: str) -> int:
    """The container's loopback port, once PostgreSQL answers on it."""
    deadline = time.monotonic() + _READY_TIMEOUT_S
    while time.monotonic() < deadline:
        published = docker("port", container, "5432/tcp")
        if published.returncode == 0 and published.stdout.strip():
            port = int(published.stdout.split()[0].rsplit(":", 1)[1])
            if _answers(port):
                return port
        elif docker("inspect", "-f", "{{.State.Running}}", container).stdout.strip() != "true":
            break
        time.sleep(0.1)
    logs = docker("logs", "--tail", "20", container)
    raise RuntimeError(f"PostgreSQL did not start:\n{logs.stdout}{logs.stderr}")


@contextmanager
def _without_libpq_settings() -> Generator[None, None, None]:
    settings = {name: os.environ.pop(name) for name in list(os.environ)
                if name.startswith("PG")}
    try:
        yield
    finally:
        os.environ.update(settings)


@contextmanager
def postgres() -> Generator[Secret, None, None]:
    """The URL of an empty PostgreSQL 17 database that lives as long as the block."""
    docker = local_docker()
    container = f"loom-test-pg-{secrets.token_hex(6)}"
    password = Secret(secrets.token_hex(16))
    try:
        started = docker(
            "run", "--detach", "--name", container, "--label", LABEL,
            "--publish", "127.0.0.1::5432", "--tmpfs", "/var/lib/postgresql/data",
            # The value goes through the environment: an argument would show in `ps`.
            "--env", "POSTGRES_PASSWORD", "--env", f"POSTGRES_USER={_NAME}",
            "--env", f"POSTGRES_DB={_NAME}", IMAGE, "postgres", "-c", "fsync=off",
            timeout=_RUN_TIMEOUT_S, env={"POSTGRES_PASSWORD": password})
        if started.returncode != 0:
            raise RuntimeError(f"docker run {IMAGE} failed: {started.stderr.strip()}")
        port = _wait_until_ready(docker, container)
        with _without_libpq_settings():
            yield Secret(f"postgresql://{_NAME}:{password}@127.0.0.1:{port}/{_NAME}")
    finally:
        # By name, so a `docker run` that was interrupted or half-failed is covered too.
        removed = docker("rm", "--force", "--volumes", container)
        if removed.returncode != 0 and "No such container" not in removed.stderr:
            raise RuntimeError(f"could not remove {container}: {removed.stderr.strip()}")
