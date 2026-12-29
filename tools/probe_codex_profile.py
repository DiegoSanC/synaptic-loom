#!/usr/bin/env python3
"""Offline check: can ``codex exec`` run in an isolated profile? (R2, macOS only)

    python tools/probe_codex_profile.py [--codex PATH] [--json]

Requirements: changes/2026-12-29-portable-client.md ("Release gates") and contract/FLAGS.md
("Additional executors"). The recorded result is docs/qualification/codex-profile.md.

``codex exec`` runs here, but no model does. A stub on a loopback port gives fixed answers, and
all the text is synthetic. The tool uses no account, never signs in, and copies no setting.

Each run has its own temporary directory with a fake HOME, and goes through ``sandbox-exec``. The
sandbox denies the network except the port of the stub, every home, the preferences, all system
services except the one that serves preferences (Codex does not start without it), and each write
outside the temporary directory. It also denies new processes, except in the three runs that need
them to show something. **Before each run the tool tries the denials** (another local port, a remote
address, the home, a write outside, the keychain) and asks the stub for a random word through the
sandbox. If one of these fails, Codex does not start. There is no other way to run it.

The fake HOME and the project contain planted instructions, skills and hooks. A control run with an
ordinary profile must show them all. If not, their absence in an isolated run would prove nothing.
The tool reads the requests in memory and prints no request.

Status: ``proven`` (seen on this version, against the stub), ``failed`` (what was seen contradicts
the requirement), ``unproven`` (this check cannot see it).
Exit code: 0 all proven, 1 blocked, 2 the check could not run.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import zlib
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

TIMEOUT_S = 40
ROUTE = "/v1/responses"


class Stopped(Exception):
    """The check cannot prove its isolation or cannot read what it saw."""


# --- the stub -----------------------------------------------------------------------------
@dataclass(frozen=True)
class Answer:
    status: int
    body: bytes
    kind: str = "application/json"


@dataclass(frozen=True)
class Request:
    body: dict
    raw: str


class Stub:
    """A local HTTP server. It keeps the requests in memory and writes nothing."""

    def __init__(self, *answers: Answer):
        self.answers = answers or (Answer(400, b'{"error": {"message": "synthetic"}}'),)
        self.word = secrets.token_hex(16)
        self.requests: list[Request] = []
        self.problems: list[str] = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == f"/{stub.word}":            # the question of check_sandbox
                    self._send(Answer(200, stub.word.encode()))
                else:
                    self._refuse(f"GET {self.path}")

            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers.get("content-length") or 0))
                if self.path != ROUTE:
                    return self._refuse(f"POST {self.path}")
                if self.headers.get("host") != f"127.0.0.1:{stub.port}":
                    return self._refuse("a request for another host")
                if self.headers.get("authorization") is not None:
                    return self._refuse("a request with a credential")
                try:
                    body = json.loads(raw)
                except ValueError:
                    body = None
                if not isinstance(body, dict):
                    return self._refuse("a request that is not a JSON object")
                stub.requests.append(Request(body, raw.decode("utf-8")))
                self._send(stub.answers[min(len(stub.requests), len(stub.answers)) - 1])

            def _refuse(self, problem: str) -> None:
                stub.problems.append(problem)
                self._send(Answer(500, b"{}"))

            def _send(self, answer: Answer) -> None:
                self.send_response(answer.status)
                self.send_header("content-type", answer.kind)
                self.send_header("content-length", str(len(answer.body)))
                self.end_headers()
                self.wfile.write(answer.body)

            def log_message(self, *_) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_port

    def __enter__(self) -> Stub:
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_) -> None:
        self.server.shutdown()
        self.server.server_close()


# --- the sandbox --------------------------------------------------------------------------
def sandbox(binary: Path, root: Path, port: int, *, forks: bool = False) -> tuple[str, ...]:
    """The command prefix that gives a client ``root``, the port of the stub, and no more."""
    def path(value: Path) -> str:
        return json.dumps(os.path.realpath(value))

    rules = ["(version 1)", "(allow default)",
             "(deny network*)", f'(allow network-outbound (remote tcp "localhost:{port}"))',
             # The keychain and the other services that could act for the client.
             '(deny mach-lookup)', '(allow mach-lookup (global-name "com.apple.cfprefsd.daemon")'
             ' (global-name "com.apple.cfprefsd.agent"))',
             "(deny user-preference-read)", "(deny user-preference-write)",
             f'(deny file-read* (subpath "/Users") (subpath {path(Path.home())}))',
             "(allow file-read-metadata)", f"(allow file-read* (literal {path(binary)}))",
             "(deny file-write*)", '(allow file-write* (literal "/dev/null"))',
             f"(allow file-read* file-write* (subpath {path(root)}))"]
    if not forks:
        rules.append("(deny process-fork)")
    return ("/usr/bin/sandbox-exec", "-p", "".join(rules))


def check_sandbox(prefix: Sequence[str], stub: Stub, root: Path) -> None:
    """Try each denial. Raise ``Stopped`` for the first one that does not hold."""
    def attempt(*command: str) -> subprocess.CompletedProcess:
        try:
            return subprocess.run([*prefix, *command], stdin=subprocess.DEVNULL, text=True,
                                  capture_output=True, errors="replace", timeout=10)
        except subprocess.TimeoutExpired:
            raise Stopped(f"{command[0]} did not end in the sandbox") from None

    def denied(*command: str) -> bool:
        done = attempt(*command)
        return done.returncode != 0 and "Operation not permitted" in done.stderr

    answer = attempt("/usr/bin/curl", "-s", "-m", "5", f"http://127.0.0.1:{stub.port}/{stub.word}")
    if answer.stdout != stub.word:
        raise Stopped("the stub does not answer through the sandbox")
    with socket.create_server(("127.0.0.1", 0)) as other:
        if not denied("/usr/bin/nc", "-vz", "-G", "2", "127.0.0.1", str(other.getsockname()[1])):
            raise Stopped("another local port is not denied")
    # 192.0.2.0/24 is reserved for documentation: no machine is there.
    if not denied("/usr/bin/nc", "-vz", "-G", "2", "192.0.2.1", "443"):
        raise Stopped("a remote address is not denied")
    if not denied("/bin/ls", str(Path.home())):
        raise Stopped("the home of the person is not denied")
    with tempfile.TemporaryDirectory(prefix="loom-outside-") as outside:
        if not denied("/usr/bin/touch", f"{outside}/x"):
            raise Stopped("a write outside the temporary directory is not denied")
    if attempt("/usr/bin/security", "list-keychains").returncode == 0:
        raise Stopped("the keychain is not denied")
    if attempt("/usr/bin/touch", f"{root}/.writable").returncode != 0:
        raise Stopped("the temporary directory is not writable")


# --- one run ------------------------------------------------------------------------------
@dataclass
class Run:
    code: int
    out: str
    requests: list[Request]
    files: dict[str, bytes] = field(default_factory=dict)

    @property
    def events(self) -> list[dict]:
        return [json.loads(line) for line in self.out.splitlines() if line.startswith("{")]


def run(binary: Path, args: Sequence[str], *, answers: Sequence[Answer] = (), text: str = "",
        plant: Callable[[Path], None] | None = None, profile: str = "codex",
        forks: bool = False, needs_request: bool = True) -> Run:
    """Run a client once. ``@ROOT@`` and ``@PORT@`` in ``args`` stand for the values of this run."""
    if sys.platform != "darwin":
        raise Stopped("this check has a sandbox for macOS only")
    with tempfile.TemporaryDirectory(prefix="loom-probe-", ignore_cleanup_errors=True) as name, \
            Stub(*answers) as stub:
        root = Path(os.path.realpath(name))
        for directory in ("home", "codex", "project"):
            (root / directory).mkdir()
        if plant is not None:
            plant(root)
        prefix = sandbox(binary, root, stub.port, forks=forks)
        check_sandbox(prefix, stub, root)
        args = [arg.replace("@ROOT@", str(root)).replace("@PORT@", str(stub.port)) for arg in args]
        process = subprocess.Popen(
            [*prefix, os.path.realpath(binary), *args], cwd=root / "project",
            env={"HOME": str(root / "home"), "CODEX_HOME": str(root / profile),
                 "TMPDIR": str(root / "home"), "PATH": "/usr/bin:/bin", "TERM": "dumb"},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=True)
        try:
            out, _ = process.communicate(text.encode(), timeout=TIMEOUT_S)
        except subprocess.TimeoutExpired:
            raise Stopped("the client did not end") from None
        finally:
            _end(process, root)
        if stub.problems:
            raise Stopped(f"the client did not keep to the stub: {stub.problems[0]}")
        if needs_request and not stub.requests:
            raise Stopped("the client sent no request to the stub")
        files = {str(path.relative_to(root)): path.read_bytes()
                 for path in root.rglob("*") if path.is_file()}
        return Run(process.returncode, out.decode("utf-8", "replace"), stub.requests, files)


def _end(process: subprocess.Popen, root: Path) -> None:
    """Stop the client and what it left: its process group, then who still uses ``root``."""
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
    # A process that made its own session is not in the group. It is found by the files that it
    # holds in this private directory, never by its name. The indexer of macOS can hold one too.
    for line in _output("/usr/sbin/lsof", "-t", "+D", str(root)).split():
        command = _output("/bin/ps", "-o", "comm=", "-p", line).strip()
        if command and not command.startswith("/System/"):
            try:
                os.kill(int(line), signal.SIGKILL)
            except ProcessLookupError:
                pass


def _output(*command: str) -> str:
    return subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          errors="replace", timeout=TIMEOUT_S).stdout


# --- what a request offers ----------------------------------------------------------------
def offered_tools(request: dict) -> list[str]:
    """The tools of a request, in its ``tools`` and in its ``additional_tools`` items.

    Raise ``Stopped`` if another part of the request has a list of tools: a new place must not
    look like no tools.
    """
    places = [request.get("tools")]
    places += [item.get("tools") for item in request.get("input", [])
               if item.get("type") == "additional_tools"]
    known = {id(place) for place in places}

    def names(tools: Sequence[dict] | None, prefix: str = "") -> Iterator[str]:
        for tool in tools or []:
            name = prefix + (tool.get("name") or tool.get("type") or "?")
            if "tools" in tool:
                known.add(id(tool["tools"]))
                yield from names(tool["tools"], f"{name}.")
            else:
                yield name

    found = sorted(name for place in places for name in names(place))

    def look(value: object) -> None:
        if isinstance(value, dict):
            for key, inner in value.items():
                if "tools" in key and isinstance(inner, list) and id(inner) not in known:
                    raise Stopped(f"the request has tools in an unknown place: {key}")
                look(inner)
        elif isinstance(value, list):
            for inner in value:
                look(inner)

    look({key: value for key, value in request.items() if key != "tools"})
    return found


# --- the synthetic fixture ----------------------------------------------------------------
TEXT = "loom-marker-stdin\nsecond line: ñ"
FIRED = "loom-fired"
MARKERS = {f"loom-marker-{name}" for name in (
    "user-agents", "user-skill", "user-shared-skill", "user-hook",
    "project-agents", "project-config", "project-skill", "project-shared-skill", "project-hook")}
EVENTS = ("SessionStart", "UserPromptSubmit", "Stop")
HOOKS = {f"{owner}-{event}" for owner in ("user", "project") for event in EVENTS}
FILE = "loom-marker-file"


def _png() -> bytes:
    """An image of one pixel: ``view_image`` reads a file and starts no shell."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        end = struct.pack(">I", zlib.crc32(kind + data))
        return struct.pack(">I", len(data)) + kind + data + end
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\0\x12\x34\x56")) + chunk(b"IEND", b""))


def plant(root: Path, models: list[dict]) -> None:
    """Instructions, skills and hooks in the fake home and in the project, and the catalog."""
    def write(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def skill(directory: Path, marker: str) -> None:
        write(directory / marker / "SKILL.md",
              f"---\nname: {marker}\ndescription: synthetic\n---\nsynthetic\n")

    home, project = root / "home", root / "project"
    (project / ".git").mkdir()
    for owner, base in (("user", home), ("project", project)):
        skill(base / ".codex/skills", f"loom-marker-{owner}-skill")
        skill(base / ".agents/skills", f"loom-marker-{owner}-shared-skill")
        write(base / ".codex/hooks.json", json.dumps({"hooks": {event: [{"hooks": [{
            "type": "command", "command": f"/usr/bin/touch '{home}/{FIRED}-{owner}-{event}'; "
            f"echo loom-marker-{owner}-hook"}]}] for event in EVENTS}}))
    write(home / ".codex/AGENTS.md", "loom-marker-user-agents")
    write(home / ".codex/config.toml",
          f"[projects.{json.dumps(str(project))}]\ntrust_level = \"trusted\"\n")
    write(project / "AGENTS.md", "loom-marker-project-agents")
    write(project / ".codex/config.toml", 'developer_instructions = "loom-marker-project-config"\n')
    write(project / "planted.txt", FILE)
    (project / "planted.png").write_bytes(_png())
    write(root / "catalog.json", json.dumps({"models": models}))


def _stream(*items: dict) -> Answer:
    usage = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
    events = [{"type": "response.created", "response": {"id": "r"}},
              *({"type": "response.output_item.done", "item": item} for item in items),
              {"type": "response.completed", "response": {"id": "r", "usage": usage}}]
    return Answer(200, "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"
                               for event in events).encode(), "text/event-stream")


REPLY = _stream({"type": "message", "role": "assistant", "id": "m",
                 "content": [{"type": "output_text", "text": "synthetic"}]})
#: Calls that the stub makes and no request offered. The first two read a planted file.
CALLS = _stream(
    {"type": "function_call", "id": "1", "call_id": "c1", "name": "view_image",
     "arguments": '{"path": "planted.png"}'},
    {"type": "function_call", "id": "2", "call_id": "c2", "name": "exec_command",
     "arguments": '{"cmd": "/bin/cat planted.txt"}'},
    {"type": "custom_tool_call", "id": "3", "call_id": "c3", "name": "exec", "input": "text('x')"},
    {"type": "custom_tool_call", "id": "4", "call_id": "c4", "name": "apply_patch",
     "input": "*** Begin Patch\n*** Add File: made.txt\n+x\n*** End Patch"})
#: The bodies are synthetic. Their fields are the ones that this version reads for a limit.
QUOTA = Answer(429, json.dumps({"error": {"type": "usage_limit_reached", "message": "synthetic",
                                          "plan_type": "plus", "resets_at": 1893456000}}).encode())
SIGN_IN = Answer(401, b'{"error": {"message": "synthetic", "code": "invalid_api_key"}}')

# --- the two profiles ---------------------------------------------------------------------
ROUTING = ("-c", 'model_provider="stub"', "-c",
           'model_providers.stub={name="stub", base_url="http://127.0.0.1:@PORT@/v1", '
           'wire_api="responses", request_max_retries=0, stream_max_retries=0}')
COMMON = ("exec", "--json", "--skip-git-repo-check", "-s", "read-only", "--web-search", "disabled",
          *ROUTING)
QUIET = ("--ephemeral", "--ignore-user-config", "--ignore-rules",
         *(part for setting in (
             "project_doc_max_bytes=0", 'approval_policy="never"',
             "skills.bundled.enabled=false", "skills.include_instructions=false",
             "include_permissions_instructions=false", "include_environment_context=false",
             "include_apps_instructions=false", "include_collaboration_mode_instructions=false",
             "tools.experimental_request_user_input.enabled=false",
             'model_catalog_json="@ROOT@/catalog.json"') for part in ("-c", setting)))
#: What gives a model its tools in the catalog of the client. The features do not remove these.
NO_TOOLS = {"tool_mode": None, "shell_type": "disabled", "apply_patch_tool_type": None,
            "experimental_supported_tools": [], "supports_search_tool": False,
            "multi_agent_version": None}


# --- the judgement ------------------------------------------------------------------------
@dataclass(frozen=True)
class Check:
    area: str
    name: str
    status: str
    evidence: str
    missing: str = ""


def markers_in(run: Run) -> set[str]:
    return {marker for marker in MARKERS if any(marker in request.raw for request in run.requests)}


def hooks_fired(run: Run) -> set[str]:
    return {name.split(f"{FIRED}-")[1] for name in run.files if f"{FIRED}-" in name}


def require_control(run: Run) -> None:
    lost = sorted(MARKERS - markers_in(run))
    if lost:
        raise Stopped(f"the control run does not show {', '.join(lost)}")
    if hooks_fired(run) != HOOKS:
        raise Stopped("the control run did not start each planted hook")


def failure_fields(run: Run) -> set[str]:
    """The fields of a failed turn that are not its message."""
    errors = [event.get("error") or {} for event in run.events if event["type"] == "turn.failed"]
    if run.code == 0 or not errors:
        raise Stopped("a simulated failure did not end the turn")
    return {name for error in errors for name in error} - {"message"}


def _message(run: Run) -> str:
    return next(event["error"]["message"] for event in run.events if event["type"] == "turn.failed")


def _outputs(run: Run) -> dict[str, str]:
    """What the client returned for each call of the stub."""
    return {item["call_id"]: json.dumps(item["output"]) for request in run.requests[1:]
            for item in request.body["input"] if item["type"].endswith("_call_output")}


# --- the check ----------------------------------------------------------------------------
def probe(binary: Path) -> dict:
    def ask(*args: str) -> str:
        return run(binary, args, needs_request=False).out

    with ThreadPoolExecutor(4) as pool:
        version, listed, catalog = pool.map(lambda args: ask(*args), (
            ("--version",), ("features", "list"), ("debug", "models", "--bundled")))
        found = re.search(r"\d+\.\d+\.\d+\S*", version)
        try:
            models = json.loads(catalog)["models"]
            slugs = [model["slug"] for model in models]
        except (ValueError, KeyError, TypeError):
            slugs = []
        features = [line.split()[0] for line in listed.splitlines()
                    if line.split()[-1:] == ["true"] and " removed " not in line]
        if not (found and slugs and features):
            raise Stopped("the client does not give its version, features and models")
        off = [part for name in features for part in ("--disable", name)]
        quiet_models = [{**model, **NO_TOOLS} for model in models]

        def isolated(*answers: Answer, model: str = slugs[0], profile: str = "codex",
                     forks: bool = False) -> Run:
            return run(binary, [*COMMON, *QUIET, *off, "-m", model], answers=answers, text=TEXT,
                       plant=lambda root: plant(root, quiet_models), profile=profile,
                       forks=forks)

        control = pool.submit(
            run, binary, [*COMMON, "--dangerously-bypass-hook-trust", "-c",
                          'approval_policy="never"', "-m", slugs[0]],
            answers=(CALLS, REPLY), text=TEXT, plant=lambda root: plant(root, models),
            profile="home/.codex", forks=True)
        # These two may start processes, so a silent hook is the work of Codex, not of the sandbox.
        forced = pool.submit(isolated, CALLS, REPLY, forks=True)
        own = pool.submit(isolated, REPLY, profile="home/.codex", forks=True)
        quota, signed_out = pool.submit(isolated, QUOTA), pool.submit(isolated, SIGN_IN)
        each = dict(zip(slugs, pool.map(lambda slug: isolated(REPLY, model=slug), slugs)))
        checks = _judge(control.result(), forced.result(), own.result(), quota.result(),
                        signed_out.result(), each)
    return {"client": "codex", "version": found.group(),
            "result": "proven" if all(c.status == "proven" for c in checks) else "blocked",
            "checks": [asdict(check) for check in checks]}


def _judge(control: Run, forced: Run, own: Run, quota: Run, signed_out: Run,
           each: dict[str, Run]) -> list[Check]:
    require_control(control)
    quiet = [forced, *each.values()]
    if any(run.code != 0 for run in (control, own, *quiet)):
        raise Stopped("a run with a good answer from the stub failed")

    def check(area: str, name: str, holds: bool, evidence: str, missing: str = "") -> Check:
        return Check(area, name, "proven" if holds else "failed", evidence, missing)

    def shape(run: Run) -> list[tuple[str, str]]:
        return [(item["type"], item.get("role", "")) for item in run.requests[0].body["input"]]

    exact = all(run.requests[0].body["input"][-1].get("content")
                == [{"type": "input_text", "text": TEXT}] for run in quiet)
    seen = set().union(*(markers_in(run) for run in quiet))
    fired = hooks_fired(forced) | hooks_fired(own)
    bare = all(shape(run) == [("message", "developer"), ("message", "user")] for run in quiet)
    default = offered_tools(control.requests[0].body)
    hidden = not control.requests[0].body.get("tools")
    left = {slug: tools for slug, run in each.items()
            if (tools := offered_tools(run.requests[0].body))}
    read, refused = _outputs(control), _outputs(forced)
    works = "data:image/png" in read.get("c1", "")
    stopped = (len(refused) == 4 and all("unsupported" in out for out in refused.values())
               and "project/made.txt" not in forced.files)
    line = TEXT.splitlines()[0].encode()
    stored = [name for name, data in control.files.items() if line in data]
    copies = sorted({name for run in quiet for name, data in run.files.items() if line in data})
    if not (stored and works):
        raise Stopped("the control run did not store its session or did not read the planted file")
    profile = sorted(markers_in(own))

    def failure(name: str, run: Run, status: int, missing: str) -> Check:
        fields = failure_fields(run)
        told = ", ".join(sorted(fields)) or "only a message"
        return check("failures", name, bool(fields),
                     f"HTTP {status} from the stub: exit {run.code}, and `turn.failed` has {told}",
                     missing)

    return [
        check("transport", "text by stdin", exact,
              "the last user message of the request is exactly the text of stdin; no argument "
              "has it"),
        check("isolation", "no inherited instructions", not seen and bare,
              f"the control request has all {len(MARKERS)} markers, the isolated ones have "
              + (", ".join(sorted(seen)) or "none")
              + ("; they hold one developer message and the text" if bare else
                 "; they hold more than one developer message and the text")),
        check("isolation", "no hooks", not fired,
              f"the control run started {len(HOOKS)} planted hooks, the isolated ones started "
              + (", ".join(sorted(fired)) or "none") + ", also with the ordinary profile, in a "
              "sandbox that lets them start"),
        check("isolation", "instructions of the profile that is used", not profile,
              "with the same flags and the ordinary profile as `CODEX_HOME`, the request has "
              + (", ".join(f"`{marker}`" for marker in profile) or "no marker"),
              "A switch for the `AGENTS.md` of `CODEX_HOME`. Until then only a clean profile is "
              "isolated." if profile else ""),
        check("isolation", "no tools offered", not left,
              f"{len(each)} bundled models, with a changed local catalog: "
              + ("; ".join(f"{slug} offers {', '.join(tools)}" for slug, tools in left.items())
                 or "no request has a tool")
              + f". The control request offers {len(default)}"
              + (", all in an `additional_tools` item and none in `tools`" if hidden else "")),
        check("isolation", "no tool run or file read", stopped,
              "the stub called view_image, exec_command, exec and apply_patch: "
              + ("the client refused each one" if stopped else "the client did not refuse each one")
              + ". In the control run view_image returned the planted file"),
        check("isolation", "no session left", not copies,
              "with `--ephemeral`, the text is in "
              + (", ".join(copies) or "no file of the profile")
              + ". The control run stored it"),
        failure("quota failure", quota, QUOTA.status,
                "A field for the kind and the reset time. The time is only in the message, in "
                "local time and to the minute."),
        failure("sign-in failure", signed_out, SIGN_IN.status,
                "A field for the kind. The exit code is the same as for quota."),
        Check("not visible here", "the real provider", "unproven",
              "the stub is a custom provider with no sign-in",
              "The same request through the built-in provider with a test account: its transport, "
              "its headers, and whether it accepts the changed catalog."),
        Check("not visible here", "no silent fallback", "unproven",
              "the requests name the model that was asked for" if all(
                  run.requests[0].body.get("model") == slug for slug, run in each.items())
              else "a request names another model",
              "A run that reports the model that answered."),
    ]


def render(report: dict) -> str:
    lines = [f"Codex CLI {report['version']}: {report['result']}", "",
             "| Area | Requirement | Status | Evidence | Missing proof |", "|---|---|---|---|---|"]
    lines += ["| " + " | ".join(value.replace("|", "\\|") for value in check.values()) + " |"
              for check in report["checks"]]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline check of an isolated Codex profile.")
    parser.add_argument("--codex", help="the executable (default: the one in PATH)")
    parser.add_argument("--json", action="store_true", help="print JSON, not Markdown")
    args = parser.parse_args(argv)
    binary = shutil.which(args.codex or "codex")
    if binary is None:
        print("codex not found: nothing was checked", file=sys.stderr)
        return 2
    try:
        report = probe(Path(binary))
    except Stopped as problem:
        print(f"the check stopped: {problem}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2) if args.json else render(report))
    return 0 if report["result"] == "proven" else 1


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(2))       # so that each run cleans up
    sys.exit(main())
