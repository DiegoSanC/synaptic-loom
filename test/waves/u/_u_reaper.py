"""Removes what one run of wave `u` started in Docker, however that run ends.

The wave's node is a ``--privileged`` container. A pytest ``finally`` does not run when the
process is SIGKILLed, and that is how the gate that drives the waves ends a run that takes
too long. So the clean-up is a process of its own, in a session of its own, started BEFORE
the first resource: it waits for the end of its stdin, which the kernel closes when the run
dies, and then removes every container, network and image that carries the run's label. The
ordinary end of a run takes the same path (`reaped`), so there is one clean-up and not two; it
sends a word first, because then no request is left that could still make something. Without
that word the reaper keeps looking for 30 s. What the daemon makes later than that is not removed.

It says what it could not remove and exits 1; a removal that fails is never silent.

    python _u_reaper.py <run> [<seconds before it gives up>]
"""
from __future__ import annotations

import subprocess
import sys
import time
from contextlib import contextmanager

LABEL = "loom-goal-u"
QUIET_S, QUIET_AFTER_A_KILL_S = 2, 30
_KINDS = (("container", ("ps", "-aq"), ("rm", "-f", "-v")),
          ("network", ("network", "ls", "-q"), ("network", "rm")),
          ("image", ("image", "ls", "-q"), ("rmi", "-f")))


def _docker(*args: str) -> tuple[bool, str]:
    try:
        done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"docker {' '.join(args)}: {exc}"
    return done.returncode == 0, (done.stdout if done.returncode == 0
                                  else f"docker {' '.join(args)}: {done.stderr.strip()}")


def reap(run: str, seconds: float = 180, quiet: float = QUIET_S) -> list[str]:
    """Remove everything labelled with ``run``; what is left, and why, when time is up.

    Clean means that every look in the last ``quiet`` seconds found nothing: a request that was
    in flight when the run was killed can still make its container after the first look.
    """
    deadline, clean_since = time.monotonic() + seconds, None
    while True:
        problems = []
        for kind, listing, removal in _KINDS:
            ok, out = _docker(*listing, "--filter", f"label={LABEL}={run}")
            if not ok:
                problems.append(out)
                continue
            for item in dict.fromkeys(out.split()):
                ok, why = _docker(*removal, item)
                problems.append(f"{kind} {item}: {'was still there' if ok else why}")
        now = time.monotonic()
        clean_since = None if problems else clean_since or now
        if clean_since and now - clean_since >= quiet:
            return []
        if now > deadline:
            return problems or [f"nothing was seen, but for less than {quiet} s"]
        time.sleep(2 if clean_since else 0.5)


@contextmanager
def reaped(run: str):
    """Everything labelled ``loom-goal-u=<run>`` inside this block is removed after it, also
    if this process is killed. A removal that fails fails the run."""
    reaper = subprocess.Popen([sys.executable, __file__, run], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                              start_new_session=True)
    try:
        yield
    finally:
        out, _ = reaper.communicate("ended", timeout=300)
        assert reaper.returncode == 0, f"wave u left resources behind:\n{out}"


if __name__ == "__main__":
    ended = sys.stdin.read()
    left = reap(sys.argv[1], float(sys.argv[2]) if len(sys.argv) > 2 else 180,
                QUIET_S if ended else QUIET_AFTER_A_KILL_S)
    if left:
        # The run may be gone, and its end of this pipe with it.
        try:
            print("\n".join(left), flush=True)
        except OSError:
            pass
        sys.exit(1)
