#!/usr/bin/env python3
"""Offline qualification of the installed Codex CLI against R1 and R2.

    python tools/qualify_codex.py [--codex PATH] [--json]

Requirements: changes/2026-12-29-portable-client.md ("Release gates") and contract/FLAGS.md
("Additional executors"). The recorded result is docs/qualification/codex.md.

It makes no model request and reads no session of a person. The client runs with an empty
temporary HOME and CODEX_HOME, with no inherited variable, and inside ``sandbox-exec``, which
denies the network, the keychain and the home of the person. The tool tests that denial first; if it does not
hold, the client does not start. Only these commands run: ``--version``, ``exec --help``,
``features list``, ``login status``, ``debug prompt-input``, ``app-server
generate-json-schema``, and an app-server that gets ``initialize``, ``account/read`` and
``thread/list``. **Do not add ``thread/start``**: in 0.180.0 it tries to connect to the model
endpoint before any turn.

Status of a check: ``proven`` (seen here, on this version), ``declared`` (the help or the
official schema says it, and nothing showed it), ``unproven``, ``failed`` (what was seen or
declared contradicts the requirement). A gate passes only when all its checks are proven, and
several need a recorded session or a real call. So this tool alone cannot pass a gate.

Exit code: 0 both gates passed, 1 blocked, 2 the check could not run.
"""
from __future__ import annotations

import argparse
import json
import os
import pwd
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from loom import portable_codex

TIMEOUT_S = 30
CANARIES = {"PROJECT": "loom-canary-project-7d1f", "USER": "loom-canary-user-c02a"}
#: Switching this off removes the tool list from the rendered prompt, not the tools.
LIST_SWITCH = "incremental_tools"
GATES = ("R1", "R2")


@dataclass(frozen=True)
class Check:
    gate: str
    area: str
    name: str
    status: str
    evidence: str
    missing: str = ""


# --- isolation ----------------------------------------------------------------------------
def macos_guard(binary: Path, root: Path) -> tuple[str, ...]:
    """The command prefix that denies the network and the person's home, except ``binary``."""
    home = pwd.getpwuid(os.getuid()).pw_dir
    rules = ["(version 1)", "(allow default)", "(deny network*)",
             # The keychain answers through a service and not through a file.
             '(deny mach-lookup (global-name "com.apple.SecurityServer")'
             ' (global-name "com.apple.securityd.xpc"))',
             f"(deny file-read* file-write* (subpath {json.dumps(os.path.realpath(home))}))",
             "(allow file-read-metadata)",
             f"(allow file-read* (literal {json.dumps(os.path.realpath(binary))}))",
             f"(allow file-read* file-write* (subpath {json.dumps(os.path.realpath(root))}))"]
    return ("/usr/bin/sandbox-exec", "-p", "".join(rules))


def guard_problem(guard: Sequence[str]) -> str | None:
    """Why ``guard`` cannot be trusted. It is tried on a local port and on the home."""
    def works(*command: str) -> bool:
        return subprocess.run([*guard, *command], stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=TIMEOUT_S).returncode == 0

    if not works("/usr/bin/true"):
        return "the sandbox does not start"
    with socket.create_server(("127.0.0.1", 0)) as server:
        if works("/usr/bin/nc", "-z", "-w", "2", "127.0.0.1", str(server.getsockname()[1])):
            return "the network is reachable"
    if works("/bin/ls", pwd.getpwuid(os.getuid()).pw_dir):
        return "the home of the person is readable"
    return None


class Box:
    """One client in an empty profile under ``root``."""

    def __init__(self, binary: Path, root: Path, guard: Sequence[str]):
        root = Path(os.path.realpath(root))
        self.root, self.guard, self.binary = root, tuple(guard), os.path.realpath(binary)
        self.home, self.codex_home, self.cwd = root / "home", root / "codex", root / "cwd"
        for directory in (self.home, self.codex_home, self.cwd):
            directory.mkdir()
        self.env = {"HOME": str(self.home), "CODEX_HOME": str(self.codex_home),
                    "TMPDIR": str(self.home), "PATH": "/usr/bin:/bin", "TERM": "dumb"}

    def _start(self, args: Sequence[str]) -> subprocess.Popen:
        return subprocess.Popen(
            [*self.guard, self.binary, *args], cwd=self.cwd, env=self.env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=True)

    def run(self, *args: str) -> tuple[int, str]:
        """The exit code and the standard output, or ``(-1, "")`` when it does not end."""
        process = self._start(args)
        try:
            out, _ = process.communicate(timeout=TIMEOUT_S)
            return process.returncode, out.decode("utf-8", "replace")
        except subprocess.TimeoutExpired:
            return -1, ""
        finally:
            _end(process)

    def ask(self, *requests: tuple[str, dict]) -> list[dict | None]:
        """The ``result`` of each app-server request in order, ``None`` for no answer."""
        process = self._start(("app-server", "--stdio"))
        results: list[dict | None] = []
        try:
            buffer = b""
            for number, (method, params) in enumerate(requests, 1):
                messages = [{"id": number, "method": method, "params": params}]
                if number == 2:
                    messages.insert(0, {"method": "initialized"})
                process.stdin.write(b"".join(json.dumps(m).encode() + b"\n" for m in messages))
                process.stdin.flush()
                answer, buffer = _answer(process.stdout.fileno(), buffer, number)
                results.append(answer)
        except OSError:
            pass
        finally:
            _end(process)
        return results + [None] * (len(requests) - len(results))


def _answer(stream: int, buffer: bytes, number: int) -> tuple[dict | None, bytes]:
    end = time.monotonic() + TIMEOUT_S
    while True:
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            message = _json(line)
            if isinstance(message, dict) and message.get("id") == number:
                result = message.get("result")
                return (result if isinstance(result, dict) else None), buffer
        ready, _, _ = select.select([stream], [], [], max(0.0, end - time.monotonic()))
        data = os.read(stream, 65536) if ready else b""
        if not data:
            return None, buffer
        buffer += data


def _end(process: subprocess.Popen) -> None:
    """Stop the client and what it started: its own process group, never a name."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    process.wait()
    for stream in (process.stdin, process.stdout):
        try:
            stream.close()
        except OSError:
            pass


def _json(text: str | bytes) -> object:
    try:
        return json.loads(text)
    except ValueError:
        return None


# --- the official schema ------------------------------------------------------------------
class Schema:
    """What ``generate-json-schema`` wrote. What is absent or unreadable is empty."""

    def __init__(self, root: Path):
        self.root = root
        history = self._file("v2/ThreadReadResponse.json").get("definitions") or {}
        limits = self._file("v2/GetAccountRateLimitsResponse.json").get("definitions") or {}
        self.definitions = {**limits, **history,
                            "Account": self._file("v2/GetAccountResponse.json")}
        self.methods = self._methods("ClientRequest.json")
        self.notifications = self._methods("ServerNotification.json")

    def _file(self, name: str) -> dict:
        try:
            value = _json((self.root / name).read_bytes())
        except OSError:
            value = None
        return value if isinstance(value, dict) else {}

    def _methods(self, name: str) -> set[str]:
        return {method for variant in self._file(name).get("oneOf") or []
                for method in variant.get("properties", {}).get("method", {}).get("enum", [])}

    def field(self, name: str) -> str | None:
        """How ``Type.field`` is declared, or ``None`` when it is not."""
        kind, field = name.split(".")
        definition = self.definitions.get(kind) or {}
        declared = (definition.get("properties") or {}).get(field)
        if declared is None:
            return None
        optional = field not in (definition.get("required") or [])
        nullable = "null" in json.dumps(declared.get("type", declared.get("anyOf", "")))
        notes = [note for note, holds in (("optional", optional), ("nullable", nullable))
                 if holds]
        return f"`{name}` ({', '.join(notes) or 'required'})"

    def values(self, kind: str) -> set[str]:
        """The names in the enumerations of a type, and the ``type`` of each variant."""
        definition = self.definitions.get(kind) or {}
        found = set(definition.get("enum") or [])
        for variant in (definition.get("oneOf") or []) + (definition.get("anyOf") or []):
            found |= set(variant.get("enum") or [])
            found |= set((variant.get("properties") or {}).get("type", {}).get("enum") or [])
        return found


# --- the check ----------------------------------------------------------------------------
def qualify(box: Box) -> dict:
    """Ask the client in ``box`` and judge the answers."""
    found = re.search(r"\d+\.\d+\.\d+\S*", box.run("--version")[1])
    version = found.group() if found else "unknown"
    checks = [*_reader(box, version), *_executor(box)]
    passed = {gate: all(c.status == "proven" for c in checks if c.gate == gate)
              for gate in GATES}
    return {"client": "codex", "version": version,
            "gates": {gate: "passed" if passed[gate] else "blocked" for gate in GATES},
            "checks": [asdict(check) for check in checks]}


def _reader(box: Box, version: str) -> list[Check]:
    out = box.root / "schema"
    box.run("app-server", "generate-json-schema", "--out", str(out))
    schema = Schema(out)
    started, account, listed = box.ask(
        ("initialize", {"clientInfo": {"name": "loom-qualification", "version": "0"}}),
        ("account/read", {}), ("thread/list", {}))

    def check(name: str, status: str, evidence: str, missing: str = "") -> Check:
        return Check("R1", "reader", name, status, evidence, missing)

    def declared(name: str, fields: Sequence[str], missing: str, *, status: str = "declared",
                 values: Sequence[tuple[str, str]] = ()) -> Check:
        lost = [field for field in fields if schema.field(field) is None]
        lost += [f"{kind}={value}" for kind, value in values if value not in schema.values(kind)]
        if lost:
            return check(name, "failed", f"not in the schema: {', '.join(lost)}", missing)
        said = [schema.field(field) for field in fields]
        said += [f"`{kind}` has `{value}`" for kind, value in values]
        return check(name, status, "; ".join(said), missing)

    methods = ("thread/list", "thread/read", "thread/turns/list")
    lost = [method for method in methods if method not in schema.methods]
    known = {"userMessage", "agentMessage", *portable_codex._OTHER_ITEMS}
    unknown = sorted(schema.values("ThreadItem") - known)
    problems = [f"no method {method}" for method in lost]
    problems += [f"item type unknown to the normalizer: {kind}" for kind in unknown]
    same_profile = (started or {}).get("codexHome") == str(box.codex_home)
    empty = (listed or {}).get("data") == []
    supported = version == portable_codex.SCHEMA_VERSION
    return [
        check("schema", "failed" if problems else "declared",
              "; ".join(problems) or f"the export has {', '.join(f'`{m}`' for m in methods)}, "
              "and the normalizer knows every item type",
              "The owner's approval of this schema (the help marks the app-server "
              "experimental), and a synthetic recorded session read through it."),
        check("location", "declared" if same_profile and empty else "unproven",
              "the server names the given empty `CODEX_HOME` and lists no thread"
              if same_profile and empty else "the server did not confirm the empty profile",
              "A recorded session, listed by its own profile only."),
        check("version", "proven" if supported else "failed",
              f"installed {version}; the normalizer is for {portable_codex.SCHEMA_VERSION}",
              "" if supported else "The normalizer checked against this version."),
        declared("turn id", ("Turn.id",),
                 "The same turn and item ids in two reads, after a restart and a resume."),
        declared("time", ("Turn.startedAt", "Turn.completedAt", "Thread.updatedAt"),
                 "A start time in every turn of a recorded session."),
        declared("project directory", ("Thread.cwd",),
                 "What a thread reports when it works in more than one directory: the stable "
                 "schema shows one."),
        declared("open turns", ("Turn.status", "Turn.itemsView"),
                 "What a second process reads while another one runs the turn.",
                 values=(("TurnStatus", "inProgress"), ("TurnStatus", "interrupted"))),
        declared("compaction", (), "A compacted session that still returns its old turns.",
                 values=(("ThreadItem", "contextCompaction"),)),
        declared("copied turns", ("Thread.forkedFromId", "Thread.parentThreadId"),
                 "A mark on each copied turn, or proof that copies keep the ids of the "
                 "original. The schema marks only the thread.", status="unproven"),
        declared("account change", ("Account.userId",),
                 "A mark that is always there. With no sign-in the server gave "
                 + ("no account" if account is not None and account.get("account") is None
                    else "no usable answer")
                 + "; an API key account has no id in the schema.", status="unproven"),
    ]


def _executor(box: Box) -> list[Check]:
    _, text = box.run("exec", "--help")
    help_text = " ".join(text.split())
    schema = Schema(box.root / "schema")
    switches = [line.split()[0] for line in box.run("features", "list")[1].splitlines()
                if line.split()[-1:] == ["true"] and " removed " not in line
                and line.split()[0] != LIST_SWITCH]
    (box.cwd / "AGENTS.md").write_text(CANARIES["PROJECT"], encoding="utf-8")
    (box.codex_home / "AGENTS.md").write_text(CANARIES["USER"], encoding="utf-8")
    off = [part for switch in switches for part in ("--disable", switch)]
    prompt = _json(box.run("debug", "prompt-input", *off, "-c", "project_doc_max_bytes=0",
                           "synthetic")[1])
    signed_out, _ = box.run("login", "status")

    def check(area: str, name: str, status: str, evidence: str, missing: str) -> Check:
        return Check("R2", area, name, status, evidence, missing)

    def documented(area: str, name: str, words: Sequence[str], missing: str) -> Check:
        lost = [word for word in words if word not in help_text]
        shown = ", ".join(f"`{word}`" for word in lost or words)
        return check(area, name, "unproven" if lost else "declared",
                     f"{'not in' if lost else 'in'} the `exec` help: {shown}", missing)

    codes = schema.values("CodexErrorInfo")
    reset = schema.field("RateLimitWindow.resetsAt")
    return [
        documented("transport", "text by stdin", ("instructions are read from stdin",),
                   "A run of `exec` in which a planted text arrives by stdin and is in no "
                   "argument."),
        documented("isolation", "neutral directory", ("--cd", "--skip-git-repo-check"),
                   "A run of `exec` in an empty directory that is not a repository."),
        _tools(prompt, len(switches)),
        check("isolation", "no file reads", "unproven",
              "the help of `--sandbox` names no mode that stops reads",
              "A run that cannot return a planted file."),
        documented("isolation", "no network for the model", ("--sandbox", "--web-search"),
                   "A run that cannot reach a local port, with web search off."),
        _instructions(prompt),
        check("isolation", "no hooks, rules or plugins",
              "declared" if "--ignore-rules" in help_text and {"hooks", "plugins"} <= set(switches)
              else "unproven",
              f"`--ignore-rules` in the `exec` help: {_yes('--ignore-rules' in help_text)}; "
              f"features to switch off: `hooks` {_yes('hooks' in switches)}, "
              f"`plugins` {_yes('plugins' in switches)}",
              "A run of `exec` in which a planted hook and a planted plugin stay silent."),
        documented("isolation", "own session recognized", ("--ephemeral", "--thread-source"),
                   "A run that leaves no session, or one that `thread/list` returns with the "
                   "given source."),
        check("isolation", "separate profiles", "unproven",
              "`CODEX_HOME` selects the profile of the app-server",
              "Two signed-in test profiles, each used by its own `exec` only."),
        check("failures", "sign-in failure", "declared" if signed_out == 1 else "unproven",
              f"`login status` exits {signed_out} in an empty profile; schema code "
              f"`unauthorized`: {_yes('unauthorized' in codes)}",
              "The exit code and output of `exec` when signed out and when the sign-in expired."),
        check("failures", "quota failure",
              "declared" if "usageLimitExceeded" in codes and reset else "unproven",
              f"schema code `usageLimitExceeded`: {_yes('usageLimitExceeded' in codes)}"
              f"; reset time: {reset or 'not in the schema'}",
              "The exit code and output of `exec` at the limit, with the reset time."),
        check("failures", "no silent fallback", "unproven",
              "the schema has `model/rerouted`: the server can change the model in a turn"
              if "model/rerouted" in schema.notifications else "no offline evidence",
              "A run that reports the model that answered, and fails if it is another one."),
    ]


def _yes(value: bool) -> str:
    return "yes" if value else "no"


def _tools(prompt: object, switches: int) -> Check:
    missing = ("A way to run `exec` with no tool, and a run that cannot return a planted file. "
               "`debug prompt-input` is not `exec`.")
    records = [m for m in _records(prompt) if m.get("type") == "additional_tools"]
    if not records:
        return Check("R2", "isolation", "no tools", "unproven",
                     "the rendered prompt has no tool list, which does not show that there "
                     "are no tools", missing)
    names: list[str] = []
    for space in (space for record in records for space in record.get("tools") or []):
        for tool in space.get("tools") or [{"name": ""}]:
            nested = re.findall(r"^### `([^`]+)`", tool.get("description") or "", re.M)
            names.append(f"{space.get('name')}.{tool['name']}".strip(".")
                         + (f" ({', '.join(nested)})" if nested else ""))
    if not any(space.get("tools") for record in records for space in record.get("tools") or []):
        names = []
    return Check("R2", "isolation", "no tools", "failed" if names else "declared",
                 f"with {switches} features off, the prompt still offers: {'; '.join(names)}"
                 if names else f"with {switches} features off, the tool list is empty", missing)


def _instructions(prompt: object) -> Check:
    missing = "A run of `exec` with planted instructions in the profile and the directory."
    if not _records(prompt):
        return Check("R2", "isolation", "no inherited instructions", "unproven",
                     "the prompt was not rendered", missing)
    text = json.dumps(prompt)
    left = [kind.lower() for kind, canary in CANARIES.items() if canary in text]
    return Check("R2", "isolation", "no inherited instructions", "failed" if left else "declared",
                 "with `project_doc_max_bytes=0`, the rendered prompt "
                 + (f"still has the planted `AGENTS.md` of: {', '.join(left)}" if left
                    else "has no planted `AGENTS.md`"), missing)


def _records(prompt: object) -> list[dict]:
    return [m for m in prompt if isinstance(m, dict)] if isinstance(prompt, list) else []


# --- output -------------------------------------------------------------------------------
def render(report: dict) -> str:
    lines = [f"Codex CLI {report['version']}", "", "| Gate | Result |", "|---|---|"]
    lines += [f"| {gate} | {result} |" for gate, result in report["gates"].items()]
    lines += ["", "| Gate | Area | Requirement | Status | Evidence | Missing proof |",
              "|---|---|---|---|---|---|"]
    lines += ["| " + " | ".join(check[key].replace("|", "\\|") for key in (
        "gate", "area", "name", "status", "evidence", "missing")) + " |"
        for check in report["checks"]]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline qualification of the Codex CLI.")
    parser.add_argument("--codex", help="the executable (default: the one in PATH)")
    parser.add_argument("--json", action="store_true", help="print JSON, not Markdown")
    args = parser.parse_args(argv)
    binary = shutil.which(args.codex or "codex")
    if binary is None:
        print("codex not found: nothing was checked", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="loom-qualify-", ignore_cleanup_errors=True) as root:
        guard = macos_guard(Path(binary), Path(root)) if sys.platform == "darwin" else ()
        problem = (guard_problem(guard) if guard
                   else "this check has a sandbox for macOS only")
        if problem is not None:
            print(f"no isolation, so codex was not started: {problem}", file=sys.stderr)
            return 2
        report = qualify(Box(Path(binary), Path(root), guard))
    print(json.dumps(report, indent=2) if args.json else render(report))
    return 0 if set(report["gates"].values()) == {"passed"} else 1


if __name__ == "__main__":
    sys.exit(main())
