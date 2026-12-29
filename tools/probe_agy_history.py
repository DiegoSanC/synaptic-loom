#!/usr/bin/env python3
"""Offline diagnostic: can Loom read the saved history of the Antigravity CLI (``agy``)?

    python tools/probe_agy_history.py [--binary PATH] [--json]

It continues ``tools/qualify_agy.py`` and uses its sandbox, empty profile and review rules. It
asks the local ACP server to load one synthetic session id, with no sign-in and no prompt, and
records only error codes and known messages. Exit 1: blocked. 2: the check could not run.
There is no exit 0: this tool finds what proof is missing and cannot supply it.
"""
from __future__ import annotations

import argparse
import json
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import qualify_agy as base

Claim = base.Claim

SYNTHETIC_ID = "00000000-0000-4000-8000-000000000000"
#: Every message the probe sends, in order. ``session/list`` comes last, so an update that
#: arrives late, after the answer to ``session/load``, is still counted.
CALLS = {
    "load-offered": base._ACP[0],
    "unknown-method": ("loom/unknown", {}),
    "load-without-id": ("session/load", {}),
    "load-synthetic-id": ("session/load", {"sessionId": SYNTHETIC_ID, "cwd": "/",
                                           "mcpServers": []}),
    "list": ("session/list", {}),
}
_KNOWN_MESSAGES = ("Authentication required", "Missing sessionId", "Method not found")

_NO_TOOLS = r"(?m)^ +--(no-tools|tools|allowed-?tools|disable-tools)\b.*"
_REPLAY = r"(session/load|_chunk`)"
_TIME = r"(timestamp|created_?at)"

CLAIMS = (
    Claim("history", "replay", "partial",
          "A replay of a synthetic session. The server checks the sign-in before it looks for "
          "the session, so an empty profile cannot show one replayed message.",
          quotes=(("probe", "load-offered: yes"),
                  ("probe", "load-synthetic-id: -32000 Authentication required"),
                  ("probe", "replayed-updates: 0;"),
                  ("changelog", "replying to `session/load` before finishing history replay"))),
    Claim("history", "replay-schema", "missing",
          "A vendor schema of the replay or of the transcript records, for a named version. The "
          "guide names the files and does not define their records. No command exports them.",
          quotes=(("guide/skills/run-workflow/SKILL.md",
                   "read the conversation's `transcript.jsonl` / `transcript_full.jsonl`"),),
          absent=(("help", r"(?m)^ +(schema|export)\b.*"),
                  ("help/conversations", r"(?m)^ +(show|read|export)\b.*"))),
    Claim("history", "message-id", "partial",
          "A statement that a replay repeats the same messageId, also for user messages and "
          "after a rewind, a fork and a compaction. The vendor names only agent chunks.",
          quotes=(("changelog", "attaching step-keyed `messageId` values to "
                                "`agent_message_chunk` and `agent_thought_chunk` updates"),)),
    Claim("history", "message-time", "missing",
          "A time with a zone on each replayed message. No local text documents one.",
          absent=(("changelog", rf"(?im)^.*({_REPLAY}.*{_TIME}|{_TIME}.*{_REPLAY}).*$"),)),
    Claim("not-history", "stream-json", "not-history",
          "Nothing to prove for R1. The input format carries new prompts, and the output format "
          "carries the events of the current run. Neither one reads a saved session.",
          quotes=(("help", "stream-json reads one NDJSON message per line from stdin and runs a "
                           "turn for each"),
                  ("changelog", "so consumers receive progress incrementally"),
                  ("changelog", "Fixed a bug in headless print mode resumption "
                                "(`--conversation`/`-c` `-p ...`) where the CLI would dump the "
                                "entire historical conversation transcript instead of only "
                                "printing the newly generated response"))),
    Claim("not-history", "resume-and-fork", "not-history",
          "Nothing to prove for R1. Both calls open a session and do not replay it.",
          quotes=(("changelog", "`session/resume` restoring a session without replaying its "
                                "history"),
                  ("changelog", "immediately ready for prompts without replaying inherited "
                                "history"))),
    Claim("isolation", "customizations", "partial",
          "A definition of the default customizations, and a planted rule, hook and plugin that "
          "do not load when the option is false. The help has one line and only for ACP.",
          quotes=(("help/acp", "Include default customizations (default true)"),),
          absent=(("help", r"(?m)^ +--include-default-customizations\b.*"),)),
    Claim("isolation", "plugins", "partial",
          "An option for one run that stops all plugins. This control belongs to an "
          "administrator, and it keeps the built-in plugins.",
          quotes=(("changelog", "`pluginControls.pluginsDisabled` in managed admin settings"),
                  ("changelog", "to keep built-in plugins enabled while still blocking installed, "
                                "workspace, and marketplace plugins"))),
    Claim("isolation", "tools", "missing",
          "An option that removes every tool, and a run where the model fails to read a planted "
          "secret.",
          absent=(("help", _NO_TOOLS), ("help/acp", _NO_TOOLS))),
)


def assess(evidence: dict) -> dict:
    """The report for this evidence. It runs nothing and reads no file."""
    reviewed = (evidence["version"], evidence["sha256"]) == (base.REVIEWED_VERSION,
                                                             base.REVIEWED_SHA256)
    sources = evidence["sources"] | {
        "probe": "".join(f"{k}: {v};\n" for k, v in evidence["observed"].items())}
    return {"client": "agy", "version": evidence["version"], "sha256": evidence["sha256"],
            "reviewed": reviewed, "history": "blocked", "capture": "disabled",
            "observed": evidence["observed"],
            "rows": [{"about": c.gate, **base._check(c, sources, reviewed)} for c in CLAIMS]}


def collect(binary: Path) -> dict:
    """The local texts from ``qualify_agy``, and the answers of the ACP server to CALLS."""
    evidence = base.collect(binary)     # it also refuses to run without the sandbox
    if not re.fullmatch(r"\d+(\.\d+)+", evidence["version"]):
        raise base.CannotCheck("the client gave no version number")
    root = Path(tempfile.mkdtemp(prefix="loom-qualify-")).resolve()
    try:
        for name in ("home", "cwd", "tmp"):
            (root / name).mkdir()
        evidence["observed"] = _observe(binary.resolve(), root)
    finally:
        shutil.rmtree(root, ignore_errors=True)
    if root.exists():
        raise base.CannotCheck("the temporary profile could not be removed")
    return evidence


def _observe(binary: Path, root: Path) -> dict[str, str]:
    process = base._start(binary, root, ("acp", "--disable-telemetry"), loopback=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL)
    lines: queue.Queue[str] = queue.Queue()
    threading.Thread(target=lambda: [lines.put(x) for x in process.stdout], daemon=True).start()
    seen, updates = {}, 0
    try:
        for number, (name, (method, params)) in enumerate(CALLS.items(), 1):
            process.stdin.write(json.dumps(
                {"jsonrpc": "2.0", "id": number, "method": method, "params": params}) + "\n")
            process.stdin.flush()
            answer, before = _answer(lines, number, method)
            seen[name] = _outcome(answer)
            updates += before
            if name == "load-offered":
                offered = _get(answer, "result", "agentCapabilities", "loadSession") is True
                seen[name] = "yes" if offered else "no"
        process.stdin.close()
    except BrokenPipeError:
        raise base.CannotCheck("the ACP server ended early") from None
    finally:
        base._kill(process)
    del seen["list"]
    return seen | {"replayed-updates": str(updates)}


def _answer(lines: queue.Queue[str], number: int, method: str) -> tuple[dict, int]:
    """The answer to one call, and how many session updates came before it."""
    updates, deadline = 0, time.monotonic() + base.TIMEOUT
    while True:
        try:
            message = json.loads(lines.get(timeout=max(0, deadline - time.monotonic())))
        except queue.Empty:
            raise base.CannotCheck(f"no answer to ACP {method}") from None
        except ValueError:
            continue
        if not isinstance(message, dict):
            continue
        if message.get("method") == "session/update":
            updates += 1
        elif message.get("id") == number:
            return message, updates


def _outcome(answer: dict) -> str:
    """A code and a known message. Any other text of the client stays out of the report."""
    if "error" not in answer:
        return "result"
    code, text = _get(answer, "error", "code"), str(_get(answer, "error", "message"))
    known = next((m for m in _KNOWN_MESSAGES if text.startswith(m)), "other text")
    return f"{code if isinstance(code, int) else 'no code'} {known}"


def _get(value: object, *keys: str) -> object:
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return value


def markdown(report: dict) -> str:
    lines = [f"# agy {report['version']} history: BLOCKED", "",
             f"Build: sha256 `{report['sha256']}`. Reviewed build: "
             + ("yes." if report["reviewed"] else "no."), "",
             "| Probe | Answer |", "|---|---|",
             *(f"| `{name}` | {answer} |" for name, answer in report["observed"].items()), "",
             "| About | Question | Status | Local evidence | Missing proof |",
             "|---|---|---|---|---|"]
    for row in report["rows"]:
        quotes = "<br>".join(f"{q['source']}: “{q['quote']}”" for q in row["evidence"])
        cells = (row["about"], f"`{row['need']}`", row["status"], quotes or "none",
                 row["missing"])
        lines.append("| " + " | ".join(base._flat(c).replace("|", "\\|") for c in cells) + " |")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline history diagnostic of agy")
    parser.add_argument("--binary", type=Path, default=shutil.which("agy") or "agy")
    parser.add_argument("--json", action="store_true")
    options = parser.parse_args(argv)
    try:
        report = assess(collect(Path(options.binary)))
    except base.CannotCheck as error:
        print(f"probe_agy_history: {error}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, ensure_ascii=False) if options.json else markdown(report))
    return 1


if __name__ == "__main__":
    sys.exit(main())
