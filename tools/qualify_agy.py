#!/usr/bin/env python3
"""Offline qualification of the installed Antigravity CLI (``agy``) as a capture client.

    python tools/qualify_agy.py [--binary PATH] [--json]

Gates R1 (reader) and R2 (executor) of ``changes/2026-12-29-portable-client.md``. Exit 0:
both passed. 1: blocked. 2: the check could not run, which says nothing about the client.

Two separate steps. :func:`collect` asks the client what it says about itself, in an empty
profile, with no network, credentials or model. :func:`assess` compares that with
:data:`CLAIMS`, the human review of ONE build. A claim holds only while its quotations are
there and what it calls absent is absent, and it never carries over to another build. Text
from a vendor is at most ``partial``: only a proof makes a gate pass, and there is none here.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pwd
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

SANDBOX = Path("/usr/bin/sandbox-exec")
TIMEOUT = 20.0      # seconds, for each command and each protocol answer

REVIEWED_VERSION = "1.6.5"
REVIEWED_SHA256 = "23261008e761db731c5537785fbd0352fa2b90bef97f63668d7b37a6f9d63b3b"

#: Everything the client is ever asked. None of it signs in or calls a model.
COMMANDS = {
    "help": ("--help",),
    "help/acp": ("acp", "--help"),
    "help/conversations": ("conversations", "--help"),
    "help/login": ("login", "--help"),
    "help/usage": ("usage", "--help"),
    "login-status": ("login", "--status"),
    "changelog": ("changelog",),
}
_ACP = (
    ("initialize", {"protocolVersion": 1, "clientCapabilities": {
        "fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}}),
    ("session/list", {}),
)
#: Guides that the client itself writes in a new profile when its local server starts.
_GUIDES = ".gemini/antigravity-cli/builtin"


class CannotCheck(Exception):
    """The check could not run. It is not evidence for or against the client."""


# --- the review ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Claim:
    """``quotes``: (source, exact words). ``absent``: (source, pattern that must not match).
    ``status``: ``partial`` (the vendor documents a part), ``against`` (the vendor documents
    the opposite), ``missing`` (nothing usable). ``proven`` needs a test that is not here."""

    gate: str
    need: str
    status: str
    missing: str
    quotes: tuple[tuple[str, str], ...] = ()
    absent: tuple[tuple[str, str], ...] = ()


_HOOKS = "guide/skills/agy-customizations/docs/hooks.md"
_RULES = "guide/skills/agy-customizations/docs/rules.md"
_PLUGINS = "guide/skills/agy-customizations/docs/plugins.md"
_SETTINGS = "guide/skills/migrate-agent-settings/SKILL.md"
_WORKFLOW = "guide/skills/run-workflow/SKILL.md"
_CONVERSATIONS = "guide/skills/conversations/SKILL.md"
_BOARD = "guide/plugins/swarm/sidecars/swarm_board/README.md"

CLAIMS = (
    Claim("R1", "recorded-session", "missing",
          "A vendor schema of the records in transcript.jsonl, or of a session/load replay, and "
          "a synthetic session recorded with it. The guides name the file and do not define its "
          "records. The one documented step record exists only inside a model turn.",
          quotes=((_WORKFLOW, "`trajectory()` only returns steps before the `run_workflow` call "
                              "started"),
                  (_CONVERSATIONS, "Reads a single conversation's metadata, user annotations, "
                                   "and current run state."),
                  ("acp/session-list", "Authentication required")),
          absent=(("help", r"(?m)^ +(schema|export)\b.*"),
                  ("help/conversations", r"(?m)^ +(show|read|export)\b.*"))),
    Claim("R1", "location", "partial",
          "A vendor statement that this path holds every CLI session and stays stable. It comes "
          "from the README of a built-in plugin.",
          quotes=((_BOARD, "`<appData>/brain/<memberConv>/.system_generated/logs/"
                           "transcript.jsonl`"),
                  (_HOOKS, "The `transcriptPath` and `artifactDirectoryPath` are "
                           "product-specific."))),
    Claim("R1", "format-version", "missing",
          "A version mark in the records, or a rule that ties the format to the CLI version.",
          absent=((_HOOKS, r"(?i).*(schema|format|transcript)[ _]?version.*"),
                  (_WORKFLOW, r"(?i).*(schema|format|transcript)[ _]?version.*"))),
    Claim("R1", "turn-id", "partial",
          "An id for each turn that stays the same after a rewind, a fork and a compaction. A "
          "step index is a position, and messageId exists only in the signed-in ACP stream.",
          quotes=((_WORKFLOW, "`index` (`int`): 0-based step index."),
                  ("changelog", "attaching step-keyed `messageId` values to "
                                "`agent_message_chunk`"))),
    Claim("R1", "time", "missing",
          "A time with a zone for each turn. Only the whole conversation has documented times.",
          quotes=((_CONVERSATIONS, "`updateTime` (`string`): RFC 3339 timestamp of the last "
                                   "update."),),
          absent=((_WORKFLOW, r"(?i).*`(time|timestamp|created_?at|create_?time)`.*"),)),
    Claim("R1", "project-directory", "partial",
          "The project directories in the saved session. They are documented only as the input "
          "of a live hook.",
          quotes=((_HOOKS, '"workspacePaths": ["/path/to/workspace"]'),)),
    Claim("R1", "open-turns", "partial",
          "A mark on each saved turn that says it is complete. The documented states are for the "
          "whole conversation in a running server, or for a live hook. The vendor reports cut "
          "records that it repairs later.",
          quotes=((_CONVERSATIONS, "`runState` (`string`): `\"RUN_STATE_IDLE\"`"),
                  ("changelog", "pre-existing partial tails heal automatically"))),
    Claim("R1", "compaction", "partial",
          "The record that a compaction adds, and proof that the earlier turns stay as they "
          "were. A second command rewrites saved conversations.",
          quotes=(("changelog", "Added the `/compact` command to compact the conversation on "
                                "demand"),
                  ("help/conversations", "Shrink idle conversations, keeping the originals as "
                                         "backups"))),
    Claim("R1", "copied-turns", "partial",
          "A mark on the turns that a fork copies, and the id of the session they come from.",
          quotes=(("changelog", "letting clients branch an existing conversation into a new "
                                "active session"),)),
    Claim("R1", "account-change", "missing",
          "A local, opaque mark of the signed-in account. The status command tells only whether "
          "someone is signed in.",
          quotes=(("help/login", "Check current authentication status and exit (0 if signed in, "
                                 "1 otherwise)"),)),

    Claim("R2", "stdin-text", "partial",
          "The shape of one input message, and a run that shows the text arrives only by "
          "standard input. With the prompt in a flag, the client does not read standard input.",
          quotes=(("help", "stream-json reads one NDJSON message per line from stdin and runs a "
                           "turn for each"),
                  ("changelog", "no longer reading stdin when a prompt is provided via a flag"))),
    Claim("R2", "no-tools", "missing",
          "An option that removes every tool, and a run where the model fails to read a planted "
          "secret. A custom agent has a tool list, but no guide says that an empty list means "
          "no tools.",
          quotes=((_SETTINGS, "an omitted `tools` gets only a small read-only default set"),),
          absent=(("help", r"(?m)^ +--(no-tools|tools|allowed-?tools|disable-tools)\b.*"),
                  ("help/acp", r"(?m)^ +--(no-tools|tools|allowed-?tools|disable-tools)\b.*"))),
    Claim("R2", "no-file-access", "missing",
          "An option that stops file reads, and a run that proves it. The sandbox option "
          "documents only terminal limits.",
          quotes=(("help", "Run in a sandbox with terminal restrictions enabled"),),
          absent=(("help", r"(?m)^ +--(no-file|no-read|deny-read)\S*.*"),)),
    Claim("R2", "no-network", "missing",
          "An option that stops network use by the model, separate from the connection to the "
          "provider, and a run that proves it.",
          absent=(("help", r"(?m)^ +--(no-network|no-web|offline)\S*.*"),)),
    Claim("R2", "no-hooks", "missing",
          "One option that stops all hooks of a run, and a planted hook that does not start. "
          "Hooks are disabled one at a time, in the file that defines them.",
          quotes=((_HOOKS, 'Set `"enabled": false` at the hook level'),),
          absent=(("help", r"(?m)^ +--(no-hooks|disable-hooks|safe-mode|bare)\b.*"),)),
    Claim("R2", "no-plugins", "missing",
          "One option that stops all plugins of a run, and a planted plugin that does not load.",
          quotes=((_PLUGINS, "Most discovered plugins are **enabled by default**"),
                  ("help", "Disable slash command and skill expansion in print mode")),
          absent=(("help", r"(?m)^ +--(no-plugins|disable-plugins|safe-mode|bare)\b.*"),)),
    Claim("R2", "no-project-instructions", "partial",
          "A run in the neutral directory that shows no rule file reached the model. No option "
          "disables rules.",
          quotes=((_RULES, "The system walks up from the current working directory to the "
                           "repository root and loads these files."),),
          absent=(("help", r"(?m)^ +--(no-rules|disable-rules|safe-mode|bare)\b.*"),)),
    Claim("R2", "neutral-directory", "partial",
          "A summarizer run from an empty directory outside a repository. This check starts the "
          "client in one, but runs no model.",
          quotes=((_RULES, "They apply to the directory they reside in and all its "
                           "subdirectories."),)),
    Claim("R2", "separate-profiles", "against",
          "Two profiles that hold two accounts at the same time. On macOS the sign-in is in a "
          "Keychain entry shared with other Antigravity apps, so another HOME does not prove "
          "another account.",
          quotes=(("changelog", "concurrent OAuth token refreshes on macOS across `agy`, `agy "
                                "acp`, and the Antigravity desktop app signing out other "
                                "sessions"),
                  ("changelog", "the shared Keychain entry"),
                  ("help/acp", "Path where Gemini files are stored (default .gemini)")),
          absent=(("help", r"(?m)^ +--(gemini-dir|profile|app-data-dir)\b.*"),)),
    Claim("R2", "own-session", "partial",
          "A mark in the saved session that identifies a Loom run. The client hides headless "
          "runs from some lists and still saves them.",
          quotes=(("changelog", "Unresumed headless runs are now also always excluded from "
                                "`@conversation:` completions, `session/list` in `agy acp`"),)),
    Claim("R2", "sign-in-failure", "partial",
          "The exit code and text of a print run with no sign-in, or with an expired one. Only "
          "the status command and the ACP server were checked here.",
          quotes=(("login-status", "exit=1"),
                  ("login-status", "not signed in"),
                  ("acp/session-list", '"code":-32000'))),
    Claim("R2", "quota-failure", "partial",
          "The exact AGY_ERROR line for quota, with its field names and reset time. The vendor "
          "documents one exit code for all model failures.",
          quotes=(("changelog", "the CLI now prints a structured `AGY_ERROR: {...}` JSON line on "
                                "stderr"),
                  ("changelog", "exits with code `3` instead of `1`"))),
    Claim("R2", "no-silent-fallback", "partial",
          "A run that shows the model that answered is the model that was asked for, also after "
          "a capacity error.",
          quotes=(("changelog", "Fixed print mode silently downgrading to the default model when "
                                "--model cannot be resolved by hard-failing"),
                  ("changelog", "by falling back to an available default model"))),
)


def gate_status(statuses: Iterable[str]) -> str:
    statuses = list(statuses)
    return "passed" if statuses and all(s == "proven" for s in statuses) else "blocked"


def assess(evidence: dict) -> dict:
    """The report for this evidence. It runs nothing and reads no file."""
    reviewed = (evidence["version"], evidence["sha256"]) == (REVIEWED_VERSION, REVIEWED_SHA256)
    gates = {}
    for gate in ("R1", "R2"):
        found = [_check(c, evidence["sources"], reviewed) for c in CLAIMS if c.gate == gate]
        gates[gate] = {"status": gate_status(n["status"] for n in found), "needs": found}
    return {"client": "agy", "version": evidence["version"], "sha256": evidence["sha256"],
            "reviewed": reviewed, "gates": gates,
            "qualified": reviewed and all(g["status"] == "passed" for g in gates.values())}


def _check(claim: Claim, sources: dict[str, str], reviewed: bool) -> dict:
    def unverified(why: str) -> dict:
        return {"need": claim.need, "status": "unverified", "evidence": [], "missing": why}

    if not reviewed:
        return unverified("A person must review this build. " + claim.missing)
    for source, words in claim.quotes:
        if _flat(words) not in _flat(sources.get(source, "")):
            return unverified(f"The reviewed words are no longer in {source}. Review it again.")
    for source, pattern in claim.absent:
        if source not in sources:
            return unverified(f"{source} was not found. Review it again.")
        if new := re.search(pattern, sources[source]):
            return unverified(f"New in {source}: {_flat(new[0])}. Review it again.")
    return {"need": claim.need, "status": claim.status, "missing": claim.missing,
            "evidence": [{"source": s, "quote": q} for s, q in claim.quotes]}


def _flat(text: str) -> str:
    return " ".join(text.split())


def markdown(report: dict) -> str:
    lines = [f"# {report['client']} {report['version']}: "
             + ("QUALIFIED" if report["qualified"] else "NOT QUALIFIED"), "",
             f"Build: sha256 `{report['sha256']}`. Reviewed build: "
             + ("yes." if report["reviewed"] else "no."), ""]
    for gate, title in (("R1", "Reader"), ("R2", "Executor")):
        lines += [f"## {gate} {title}: {report['gates'][gate]['status']}", "",
                  "| Requirement | Status | Local evidence | Missing proof |", "|---|---|---|---|"]
        for need in report["gates"][gate]["needs"]:
            quotes = "<br>".join(f"{q['source']}: “{q['quote']}”" for q in need["evidence"])
            cells = (f"`{need['need']}`", need["status"], quotes or "none", need["missing"])
            lines.append("| " + " | ".join(_flat(c).replace("|", "\\|") for c in cells) + " |")
        lines.append("")
    return "\n".join(lines)


# --- the evidence -------------------------------------------------------------------------
def collect(binary: Path) -> dict:
    """What this build says about itself, from an empty profile that is removed at the end."""
    if not SANDBOX.exists():
        raise CannotCheck("no isolation without macOS sandbox-exec, so the client was not run")
    try:
        binary = binary.resolve(strict=True)
        with binary.open("rb") as file:
            digest = hashlib.file_digest(file, "sha256").hexdigest()
    except OSError as error:
        raise CannotCheck(f"cannot read the client: {error.strerror}") from error
    root = Path(tempfile.mkdtemp(prefix="loom-qualify-")).resolve()
    try:
        for name in ("home", "cwd", "tmp"):
            (root / name).mkdir()
        version = _run(binary, root, ("--version",)).removeprefix("exit=0\n").strip()
        sources = {name: _run(binary, root, args) for name, args in COMMANDS.items()}
        sources |= _ask_acp(binary, root)
        guides = root / "home" / _GUIDES
        for guide in sorted(guides.rglob("*.md")):
            sources[f"guide/{guide.relative_to(guides)}"] = guide.read_text(errors="replace")
    finally:
        shutil.rmtree(root, ignore_errors=True)
    return {"version": version, "sha256": digest, "sources": sources}


def _profile(binary: Path, root: Path, loopback: bool) -> str:
    """The sandbox. Only the ACP server gets loopback: it does not start without its own port.
    With no access to configd, the client cannot find a system proxy on loopback."""
    q = json.dumps
    home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    return "\n".join([
        "(version 1)", "(allow default)", "(deny network*)",
        *(['(allow network* (local ip "localhost:*"))',
           '(allow network-outbound (remote ip "localhost:*"))'] if loopback else []),
        '(deny mach-lookup (global-name "com.apple.SecurityServer")'
        ' (global-name "com.apple.securityd.xpc")'
        ' (global-name "com.apple.SystemConfiguration.configd"))',
        f"(deny file-read-data (subpath {q(str(home))}))",
        f"(allow file-read-data (literal {q(str(binary))}) (subpath {q(str(root))}))",
        "(deny file-write*)",
        f'(allow file-write* (subpath {q(str(root))}) (subpath "/dev"))'])


def _start(binary: Path, root: Path, args: tuple[str, ...], *, loopback: bool = False,
           **streams) -> subprocess.Popen:
    # Nothing is inherited: no key, proxy, agent socket or client setting.
    env = {"HOME": str(root / "home"), "TMPDIR": str(root / "tmp"), "PATH": "/usr/bin:/bin",
           "TERM": "dumb", "AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
    return subprocess.Popen(
        [str(SANDBOX), "-p", _profile(binary, root, loopback), str(binary), *args],
        cwd=root / "cwd", env=env, text=True, errors="replace", start_new_session=True, **streams)


def _kill(process: subprocess.Popen) -> None:
    """Ends the process group that :func:`_start` made, and nothing else."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass    # already gone
    process.wait()


def _run(binary: Path, root: Path, args: tuple[str, ...]) -> str:
    process = _start(binary, root, args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                     stderr=subprocess.STDOUT)
    try:
        output, _ = process.communicate(timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        raise CannotCheck(f"no answer to `{' '.join(args)}`") from None
    finally:
        _kill(process)
    return f"exit={process.returncode}\n{output}"


def _ask_acp(binary: Path, root: Path) -> dict[str, str]:
    """The local protocol server, only as far as it goes with no sign-in."""
    process = _start(binary, root, ("acp", "--disable-telemetry"), loopback=True,
                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    lines: queue.Queue[str] = queue.Queue()
    threading.Thread(target=lambda: [lines.put(x) for x in process.stdout], daemon=True).start()
    answers = {}
    try:
        for number, (method, params) in enumerate(_ACP, 1):
            process.stdin.write(json.dumps(
                {"jsonrpc": "2.0", "id": number, "method": method, "params": params}) + "\n")
            process.stdin.flush()
            answers[f"acp/{method.replace('/', '-')}"] = _answer(lines, number, method)
        process.stdin.close()
    except BrokenPipeError:
        raise CannotCheck("the ACP server ended early") from None
    finally:
        _kill(process)
    return answers


def _answer(lines: queue.Queue[str], number: int, method: str) -> str:
    while True:
        try:
            line = lines.get(timeout=TIMEOUT)
        except queue.Empty:
            raise CannotCheck(f"no answer to ACP {method}") from None
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if isinstance(message, dict) and message.get("id") == number:
            return line


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline qualification of the Antigravity CLI")
    parser.add_argument("--binary", type=Path, default=shutil.which("agy") or "agy")
    parser.add_argument("--json", action="store_true")
    options = parser.parse_args(argv)
    try:
        report = assess(collect(Path(options.binary)))
    except CannotCheck as error:
        print(f"qualify_agy: {error}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, ensure_ascii=False) if options.json else markdown(report))
    return 0 if report["qualified"] else 1


if __name__ == "__main__":
    sys.exit(main())
