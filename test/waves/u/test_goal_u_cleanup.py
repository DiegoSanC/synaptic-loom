"""Wave `u` never leaves a cluster, a network or an image behind (`_u_reaper.py`).

Real Docker, with a network and an idle container in place of the cluster.
"""
from __future__ import annotations

import ipaddress
import os
import re
import signal
import subprocess
import sys
import textwrap
import time
import uuid
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import _u_reaper  # noqa: E402
from test_goal_d24_kubernetes import (  # noqa: E402
    K3S_IMAGE, _create_network, _docker, _ok, _require_docker, _used_subnets)

RUN_SCRIPT = f"""
import subprocess, sys, time
sys.path.insert(0, {str(HERE)!r})
import _u_reaper
from test_goal_d24_kubernetes import _create_network
run = sys.argv[1]
with _u_reaper.reaped(run):
    _create_network(run)
    subprocess.run(["docker", "run", "-d", "--name", run, "--network", run, "--label",
                    f"loom-goal-u={{run}}", "--entrypoint", "sleep", {K3S_IMAGE!r}, "600"],
                   check=True, capture_output=True)
    print("up", flush=True)
    if sys.argv[2] == "hang":
        time.sleep(600)
"""


def _left(run: str) -> str:
    label = f"label=loom-goal-u={run}"
    return (_ok(_docker("ps", "-aq", "--filter", label))
            + _ok(_docker("network", "ls", "-q", "--filter", label)))


@pytest.mark.parametrize("end", ["hang", "return"])
def test_a_run_leaves_nothing_also_when_it_is_killed(end):
    _require_docker()
    run = f"loom-goal-u-reap-{uuid.uuid4().hex[:6]}"
    process = subprocess.Popen([sys.executable, "-c", RUN_SCRIPT, run, end], text=True,
                               stdout=subprocess.PIPE, start_new_session=True)
    assert process.stdout.readline() == "up\n"
    if end == "hang":
        assert len(_left(run).split()) == 2
        # What the gate does to a wave run that takes too long.
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        deadline = time.monotonic() + 60
        while _left(run) and time.monotonic() < deadline:
            time.sleep(1)
    else:
        assert process.wait(timeout=120) == 0
    assert _left(run) == ""


def test_a_removal_that_fails_is_reported(tmp_path):
    fake = tmp_path / "docker"
    fake.write_text(textwrap.dedent("""\
        #!/bin/sh
        case "$1" in
          ps) echo c0ffee ;;
          rm) echo "cannot remove: device is busy" >&2; exit 1 ;;
        esac
        """), encoding="utf-8")
    fake.chmod(0o755)
    done = subprocess.run([sys.executable, _u_reaper.__file__, "some-run", "1"], input="",
                          env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
                          capture_output=True, text=True, timeout=30)
    assert done.returncode == 1
    assert "container c0ffee" in done.stdout and "device is busy" in done.stdout


def test_the_docker_network_is_inside_172_16_whatever_the_daemon_would_pick():
    _require_docker()
    run = f"loom-goal-u-net-{uuid.uuid4().hex[:6]}"
    with _u_reaper.reaped(run):
        subnet = _create_network(run)
        seen = _ok(_docker("network", "inspect", "-f", "{{(index .IPAM.Config 0).Subnet}}", run))
        assert seen.strip() == str(subnet)
        assert subnet.subnet_of(ipaddress.ip_network("172.16.0.0/12"))


def test_a_run_never_takes_the_fixed_subnets_of_the_compose_waves():
    """Another suite can start wave r or s at any moment, and those waves can use no others."""
    _require_docker()
    fixed = [ipaddress.ip_network(subnet) for wave in "rs" for subnet in re.findall(
        r"- subnet: (\S+)", (HERE.parent / wave / "compose.goal.yml").read_text(encoding="utf-8"))]
    assert len(fixed) == 3
    taken = _used_subnets()
    assert all(any(subnet.overlaps(t) for t in taken) for subnet in fixed), (fixed, taken)


def test_what_the_daemon_makes_after_the_run_was_killed_is_removed_too(tmp_path):
    """The daemon can finish a request some seconds after the run that sent it is gone. The end
    of a killed run is a closed pipe without a word."""
    late, removed = tmp_path / "late", tmp_path / "removed"
    fake = tmp_path / "docker"
    fake.write_text(textwrap.dedent(f"""\
        #!/bin/sh
        case "$1" in
          ps) [ ! -e {late} ] || [ -e {removed} ] || echo c0ffee ;;
          rm) touch {removed} ;;
        esac
        """), encoding="utf-8")
    fake.chmod(0o755)
    reaper = subprocess.Popen([sys.executable, _u_reaper.__file__, "some-run"],
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"})
    try:
        time.sleep(8)
        late.touch()
        deadline = time.monotonic() + 10
        while not removed.exists() and time.monotonic() < deadline:
            time.sleep(0.2)
        assert removed.exists(), f"the reaper had ended: {reaper.poll()}"
    finally:
        reaper.kill()
        reaper.wait()
