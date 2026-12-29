"""Offline qualification of Codex (changes/2026-12-29-portable-client.md, R1 and R2).

The threads are synthetic. Their shape is the one that ``codex app-server
generate-json-schema`` exports in version 0.180.0 (``v2/ThreadReadResponse.json``); no session
of a person was read. A pass here proves the normalizer and the checker, not Codex: R1 and R2
stay blocked, see docs/qualification/codex.md.
"""
from __future__ import annotations

import copy
import importlib.util
import json
import os
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from loom import portable_codex
from loom.portable import Record, Turn
from loom.transcript_adapter import AdapterError
from test_portable import NINE, ROOT, World

CWD = "/work/a"
THREAD = {
    "id": "01a2c247-0000-7000-8000-000000000001",
    "sessionId": "01a2c247-0000-7000-8000-000000000001",
    "forkedFromId": None, "parentThreadId": None, "threadSource": None,
    "cliVersion": "0.180.0", "cwd": CWD, "createdAt": 1798550000, "updatedAt": 1798550500,
    "ephemeral": False, "historyMode": "paginated", "modelProvider": "openai",
    "preview": "Which queue?", "projectId": None, "source": "cli",
    "status": {"type": "notLoaded"}, "turns": [],
}
TURNS = [
    {"id": "turn-a", "status": "completed", "itemsView": "full", "error": None,
     "startedAt": 1798550000, "completedAt": 1798550060, "durationMs": 60000,
     "items": [
         {"type": "userMessage", "id": "i1", "content": [
             {"type": "text", "text": "Which queue?", "text_elements": []},
             {"type": "localImage", "path": "/work/a/x.png"},
             {"type": "text", "text": "Keep it small."}]},
         {"type": "reasoning", "id": "i2", "summary": ["not a message"], "content": []},
         {"type": "commandExecution", "id": "i3", "command": "ls", "commandActions": [],
          "cwd": CWD, "status": "completed"},
         {"type": "agentMessage", "id": "i4", "text": "Use SQLite.", "phase": "final_answer"}]},
    {"id": "turn-b", "status": "completed", "itemsView": "full",
     "startedAt": 1798550100, "completedAt": 1798550160,
     "items": [
         {"type": "contextCompaction", "id": "i1"},
         {"type": "userMessage", "id": "i2", "content": [{"type": "text", "text": "Go."}]},
         {"type": "agentMessage", "id": "i3", "text": "Done."}]},
]
AT_A = datetime(2026, 12, 29, 13, 13, 20, tzinfo=timezone.utc)
AT_B = datetime(2026, 12, 29, 13, 15, 0, tzinfo=timezone.utc)
FINISHED = [
    Turn("turn-a/i1", "user", "Which queue?\nKeep it small.", AT_A),
    Turn("turn-a/i4", "assistant", "Use SQLite.", AT_A),
    Turn("turn-b/i2", "user", "Go.", AT_B),
    Turn("turn-b/i3", "assistant", "Done.", AT_B),
]


def history(**last) -> list[dict]:
    """The two turns, with changes to the last one. A value of ``...`` removes the key."""
    turns = copy.deepcopy(TURNS)
    turns[-1].update(last)
    turns[-1] = {key: value for key, value in turns[-1].items() if value is not ...}
    return turns


def only_turns(records) -> list[Turn]:
    return [record for record in records if isinstance(record, Turn)]


# --- R1: the normalizer -------------------------------------------------------------------
def test_messages_become_turns_and_the_rest_become_records():
    records = portable_codex.records(THREAD, TURNS)
    assert only_turns(records) == FINISHED
    assert [record.kind for record in records if isinstance(record, Record)] == [
        "reasoning", "commandExecution", "contextCompaction"]


def test_a_message_with_no_text_is_not_a_turn():
    turns = history(items=[{"type": "userMessage", "id": "i1",
                            "content": [{"type": "localImage", "path": "/work/a/x.png"}]}])
    assert portable_codex.records(THREAD, turns)[-1] == Record("userMessage")


@pytest.mark.parametrize("last", [
    {"status": "inProgress", "completedAt": None},
    {"status": "inProgress", "completedAt": None, "startedAt": None, "items": []},
    # A turn that another process still runs could be reported in this way: hold it.
    {"status": "interrupted", "completedAt": None},
    {"status": "failed", "completedAt": ...},
])
def test_an_open_turn_is_held_with_all_that_follows(last):
    turns = history(**last) + [{**TURNS[0], "id": "turn-c"}]
    records = only_turns(portable_codex.records(THREAD, turns))
    assert [turn for turn in records if turn.completed] == FINISHED[:2]
    assert len(records) == 3 and not records[-1].completed and records[-1].text == ""


@pytest.mark.parametrize("status", ["interrupted", "failed"])
def test_a_stopped_turn_with_an_end_time_is_finished(status):
    assert only_turns(portable_codex.records(THREAD, history(status=status))) == FINISHED


SECRET = "private words"


@pytest.mark.parametrize("last", [
    {"id": ...}, {"id": ""}, {"id": 7}, {"id": "\ud800"},
    {"startedAt": ...}, {"startedAt": None}, {"startedAt": True}, {"startedAt": "1798550100"},
    {"startedAt": 10 ** 30}, {"startedAt": 1798549999},     # the last one: before turn-a
    {"status": ...}, {"status": SECRET}, {"items": ...}, {"items": [SECRET]},
    {"itemsView": "summary"}, {"itemsView": "notLoaded", "items": []},
    {"items": [{"type": SECRET, "id": "i1"}]},
    {"items": [{"type": "agentMessage", "id": "i1"}]},
    {"items": [{"type": "agentMessage", "text": SECRET}]},
    {"items": [{"type": "agentMessage", "id": "i1", "text": "\ud800"}]},
    {"items": [{"type": "userMessage", "id": "i1", "content": SECRET}]},
    {"items": [{"type": "userMessage", "id": "i1", "content": [{"type": SECRET}]}]},
    {"items": [{"type": "userMessage", "id": "i1", "content": [{"type": "text"}]}]},
])
def test_an_incomplete_record_is_an_error_with_no_session_text(last):
    with pytest.raises(AdapterError) as error:
        portable_codex.records(THREAD, history(**last))
    assert SECRET not in str(error.value)
    str(error.value).encode("utf-8")


def test_a_repeated_turn_is_an_error():
    with pytest.raises(AdapterError):
        portable_codex.records(THREAD, TURNS + [TURNS[-1]])


@pytest.mark.parametrize("origin", ["forkedFromId", "parentThreadId"])
def test_a_thread_that_can_hold_copied_turns_is_refused(origin):
    """The schema marks the thread and not the turns, so the copies cannot be left out."""
    with pytest.raises(AdapterError):
        portable_codex.records({**THREAD, origin: "another-thread"}, TURNS)


def test_a_session_keeps_the_thread_id_directory_and_last_change():
    session = portable_codex.session({**THREAD, "sessionId": "shared-by-a-tree"}, account="m")
    assert (session.id, session.roots, session.account) == (THREAD["id"], (CWD,), "m")
    assert session.idle_since == datetime(2026, 12, 29, 13, 21, 40, tzinfo=timezone.utc)
    assert not session.summarizer


def test_every_directory_that_the_thread_names_is_a_root():
    environments = [{"environmentId": "local", "cwd": CWD,
                     "runtimeWorkspaceRoots": [CWD, "/work/b"]}]
    session = portable_codex.session({**THREAD, "environments": environments}, account="m")
    assert session.roots == (CWD, "/work/b")


def test_the_session_of_the_summarizer_is_recognized():
    thread = {**THREAD, "threadSource": "loom-summarizer"}
    assert portable_codex.session(thread, account="m").summarizer


@pytest.mark.parametrize("change", [
    {"id": None}, {"cwd": None}, {"cwd": "relative"}, {"updatedAt": None},
    {"environments": [{"environmentId": "local"}]}, {"threadSource": 3},
])
def test_an_incomplete_thread_is_an_error(change):
    with pytest.raises(AdapterError):
        portable_codex.session({**THREAD, **change}, account="m")


def test_the_engine_accepts_the_turns_and_waits_at_the_open_one(tmp_path):
    """The core with this format and a synthetic executor. It registers nothing."""
    world = World(tmp_path / "home")
    source = world.add()
    open_turn = {"id": "turn-c", "status": "inProgress", "items": []}
    session = portable_codex.session(THREAD, account="acct")
    source.reader.put(portable_codex.records(THREAD, TURNS + [open_turn]), id=session.id,
                      roots=(ROOT,), idle_since=NINE)
    world.engine.run_once()
    assert len(source.executor.inputs) == 1 and "Use SQLite." in source.executor.inputs[0]
    assert "not a message" not in source.executor.inputs[0]
    assert [post["covered_to"] for post in world.server.posts] == [
        f"codex:p1:{THREAD['id']}:turn:turn-b%2Fi3"]


# --- the checker, with a synthetic executable ---------------------------------------------
REPO = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location("qualify_codex", REPO / "tools/qualify_codex.py")
qualify_codex = importlib.util.module_from_spec(_spec)
sys.modules["qualify_codex"] = qualify_codex
_spec.loader.exec_module(qualify_codex)

FAKE = """#!/bin/sh
D='@DIR@'
echo "$*" >> "$D/calls"
env > "$D/env"; pwd > "$D/pwd"
case "$1 $2" in
  "--version ") cat "$D/version" ;;
  "exec --help") cat "$D/exec_help" ;;
  "features list") cat "$D/features" ;;
  "login status") echo "Not logged in"; exit 1 ;;
  "app-server generate-json-schema") mkdir -p "$4" && cp -R "$D/schema/." "$4" ;;
  "debug prompt-input")
    case "$*" in *project_doc_max_bytes=0*) cat "$D/prompt_restricted" ;;
                 *) cat "$D/prompt_default" ;; esac ;;
  "app-server --stdio")
    read -r line; echo '{"method":"noise","params":{}}'
    printf '{"id":1,"result":{"codexHome":"%s"}}\\n' "$CODEX_HOME"
    read -r line; read -r line; echo '{"id":2,"result":{"account":null}}'
    read -r line; echo '{"id":3,"result":{"data":[]}}'; read -r line ;;
  *) echo "$*" >> "$D/unexpected"; exit 64 ;;
esac
"""
EXEC_HELP = """instructions are read from stdin
--cd --skip-git-repo-check --ephemeral --thread-source --ignore-user-config --ignore-rules
--web-search --sandbox --json"""
TOOL = {"type": "function", "name": "exec", "description": "x\n### `apply_patch`\ny"}


def prompt(*texts, tools=()):
    record = {"type": "additional_tools", "role": "developer",
              "tools": [{"type": "namespace", "name": "functions", "tools": list(tools)}]}
    return [record] + [{"type": "message", "role": "user",
                        "content": [{"type": "input_text", "text": text}]} for text in texts]


def schema() -> dict[str, dict]:
    """The part of the 0.180.0 export that the checker reads."""
    maybe = {"type": ["integer", "null"]}
    text = {"type": "string"}
    kinds = ("userMessage", "agentMessage") + portable_codex._OTHER_ITEMS
    return {
        "ClientRequest.json": {"oneOf": [
            {"properties": {"method": {"enum": [method]}}}
            for method in ("thread/list", "thread/read", "thread/turns/list", "account/read")]},
        "ServerNotification.json": {"oneOf": [
            {"properties": {"method": {"enum": ["model/rerouted"]}}}]},
        "v2/ThreadReadResponse.json": {"definitions": {
            "Thread": {"required": ["id", "cwd", "updatedAt", "cliVersion"], "properties": {
                "id": text, "cwd": text, "updatedAt": {"type": "integer"}, "cliVersion": text,
                "forkedFromId": {"type": ["string", "null"]}, "threadSource": text,
                "parentThreadId": {"type": ["string", "null"]}}},
            "Turn": {"required": ["id", "items", "status"], "properties": {
                "id": text, "items": {"type": "array"}, "status": {}, "startedAt": maybe,
                "completedAt": maybe, "itemsView": {}}},
            "TurnStatus": {"enum": ["completed", "interrupted", "failed", "inProgress"]},
            "ThreadItem": {"oneOf": [
                {"properties": {"type": {"enum": [kind]}}} for kind in kinds]},
            "CodexErrorInfo": {"anyOf": [{"enum": ["usageLimitExceeded", "unauthorized"]}]}}},
        "v2/GetAccountResponse.json": {
            "properties": {"userId": {"type": ["string", "null"]}}, "required": []},
        "v2/GetAccountRateLimitsResponse.json": {"definitions": {"RateLimitWindow": {
            "properties": {"resetsAt": maybe}, "required": []}}},
    }


@pytest.fixture
def codex(tmp_path):
    """An installed client with the best answers that this check can get."""
    files = tmp_path / "answers"
    files.mkdir()
    binary = tmp_path / "bin" / "codex"
    binary.parent.mkdir()
    binary.write_text(FAKE.replace("@DIR@", str(files)), encoding="utf-8")
    binary.chmod(0o755)

    class Codex:
        path = binary

        def answer(self, name, value):
            target = files / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(value if isinstance(value, str) else json.dumps(value),
                              encoding="utf-8")

        def said(self, name):
            return (files / name).read_text(encoding="utf-8")

        def called(self, name):
            return (files / name).exists()

        def report(self):
            root = tmp_path / "box"
            root.mkdir()
            return qualify_codex.qualify(qualify_codex.Box(binary, root, guard=()))

    fake = Codex()
    fake.answer("version", "codex-cli 0.180.0\n")
    fake.answer("exec_help", EXEC_HELP)
    fake.answer("features", "shell_tool  stable  true\nincremental_tools  stable  true\n"
                            "old  removed  true\nunused  under development  false\n")
    fake.answer("prompt_default", prompt("nothing"))
    fake.answer("prompt_restricted", prompt("nothing"))
    for name, value in schema().items():
        fake.answer(f"schema/{name}", value)
    return fake


def check(report, name) -> dict:
    return next(check for check in report["checks"] if check["name"] == name)


def test_the_best_answers_of_a_client_do_not_certify_it(codex):
    report = codex.report()
    assert report["version"] == "0.180.0"
    assert report["gates"] == {"R1": "blocked", "R2": "blocked"}
    assert "failed" not in {check["status"] for check in report["checks"]}
    for gate in ("R1", "R2"):
        open_checks = [c for c in report["checks"]
                       if c["gate"] == gate and c["status"] != "proven"]
        assert open_checks and all(c["missing"] for c in open_checks)
    assert not codex.called("unexpected")


def test_transport_isolation_and_failures_are_reported_apart(codex):
    areas = {(c["gate"], c["area"]) for c in codex.report()["checks"]}
    assert areas == {("R1", "reader"), ("R2", "transport"), ("R2", "isolation"),
                     ("R2", "failures")}


def test_tools_that_stay_visible_fail_the_check(codex):
    codex.answer("prompt_restricted", prompt("nothing", tools=[TOOL]))
    tools = check(codex.report(), "no tools")
    assert tools["status"] == "failed"
    assert "functions.exec" in tools["evidence"] and "apply_patch" in tools["evidence"]


def test_a_prompt_that_does_not_list_the_tools_proves_nothing(codex):
    """In 0.180.0, ``--disable incremental_tools`` removes the list and not the tools."""
    codex.answer("prompt_restricted", prompt("nothing")[1:])
    assert check(codex.report(), "no tools")["status"] == "unproven"
    restricted = [call for call in codex.said("calls").splitlines() if "max_bytes=0" in call]
    assert restricted and all("--disable shell_tool" in call for call in restricted)
    assert not any("incremental_tools" in call or "--disable old" in call for call in restricted)


@pytest.mark.parametrize("planted", ["PROJECT", "USER"])
def test_instructions_that_reach_the_prompt_fail_the_check(codex, planted):
    canary = qualify_codex.CANARIES[planted]
    codex.answer("prompt_restricted", prompt(f"follow {canary}"))
    result = check(codex.report(), "no inherited instructions")
    assert result["status"] == "failed" and planted.lower() in result["evidence"]


def test_a_field_that_the_schema_lost_fails_the_check(codex):
    changed = schema()["v2/ThreadReadResponse.json"]
    del changed["definitions"]["Turn"]["properties"]["startedAt"]
    codex.answer("schema/v2/ThreadReadResponse.json", changed)
    result = check(codex.report(), "time")
    assert result["status"] == "failed" and "Turn.startedAt" in result["evidence"]


def test_an_item_type_that_the_normalizer_does_not_know_fails_the_check(codex):
    changed = schema()["v2/ThreadReadResponse.json"]
    changed["definitions"]["ThreadItem"]["oneOf"].append(
        {"properties": {"type": {"enum": ["newItem"]}}})
    codex.answer("schema/v2/ThreadReadResponse.json", changed)
    result = check(codex.report(), "schema")
    assert result["status"] == "failed" and "newItem" in result["evidence"]


def test_another_version_is_not_covered(codex):
    codex.answer("version", "codex-cli 0.181.0\n")
    report = codex.report()
    assert report["version"] == "0.181.0"
    assert check(report, "version")["status"] == "failed"


def test_a_missing_answer_is_unproven_and_not_a_crash(codex):
    codex.answer("prompt_restricted", "not json")
    codex.answer("schema/v2/ThreadReadResponse.json", "not json")
    report = codex.report()
    assert check(report, "no tools")["status"] == "unproven"
    assert check(report, "turn id")["status"] == "failed"


def test_the_client_gets_an_empty_profile_and_no_inherited_variable(codex, monkeypatch, tmp_path):
    monkeypatch.setenv("OPENAI_API_KEY", "inherited-secret")
    monkeypatch.setenv("CODEX_HOME", "/somewhere/real")
    codex.report()
    env = dict(line.split("=", 1) for line in codex.said("env").splitlines() if "=" in line)
    box = os.path.realpath(tmp_path / "box")
    assert "inherited-secret" not in codex.said("env")
    assert env["HOME"].startswith(box) and env["CODEX_HOME"].startswith(box)
    assert codex.said("pwd").strip().startswith(box)


def test_no_isolation_means_that_the_client_does_not_start(codex, monkeypatch, capsys):
    monkeypatch.setattr(qualify_codex.sys, "platform", "linux")
    assert qualify_codex.main(["--codex", str(codex.path)]) == 2
    assert not codex.called("calls")
    assert "isolation" in capsys.readouterr().err


def test_what_the_help_does_not_say_is_unproven(codex):
    """The sandbox modes speak of commands and writes. None of them promises no reads."""
    report = codex.report()
    assert check(report, "no file reads")["status"] == "unproven"
    assert check(report, "no network for the model")["status"] == "declared"
    assert check(report, "no hooks, rules or plugins")["status"] == "unproven"
    codex.answer("features", "hooks  stable  true\nplugins  stable  true\n")


def test_hooks_and_plugins_need_their_own_switches(codex):
    codex.answer("features", "hooks  stable  true\nplugins  stable  true\n")
    assert check(codex.report(), "no hooks, rules or plugins")["status"] == "declared"


def test_a_client_that_can_change_the_model_is_reported(codex):
    assert "model/rerouted" in check(codex.report(), "no silent fallback")["evidence"]


def test_an_absent_client_cannot_be_checked(tmp_path, capsys):
    assert qualify_codex.main(["--codex", str(tmp_path / "none")]) == 2
    assert "not found" in capsys.readouterr().err


def test_unsupported_platform_cannot_start_the_client(codex, monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "linux")
    assert qualify_codex.main(["--codex", str(codex.path)]) == 2
    assert "no isolation" in capsys.readouterr().err
    assert not codex.called("calls")


# The regression suite requires zero skips. Exercise the real sandbox on its platform.
if sys.platform == "darwin":
    def test_the_command_reports_a_blocked_client(codex, capsys):
        assert qualify_codex.main(["--codex", str(codex.path)]) == 1
        printed = capsys.readouterr().out
        assert "| R1 | blocked |" in printed and "| R2 | blocked |" in printed
        assert str(Path.home()) not in printed
        assert qualify_codex.main(["--codex", str(codex.path), "--json"]) == 1
        assert json.loads(capsys.readouterr().out)["gates"]["R1"] == "blocked"


    def test_the_guard_denies_the_network_and_the_home_of_the_person(tmp_path):
        guard = qualify_codex.macos_guard(Path("/bin/ls"), tmp_path)
        assert qualify_codex.guard_problem(guard) is None
        assert qualify_codex.guard_problem(()) is not None
        assert "com.apple.SecurityServer" in guard[2]      # the keychain


# Only an explicit qualification run requires an installed binary. A missing
# binary or an unsupported platform must then fail the request.
if os.environ.get("LOOM_QUALIFY_CODEX") == "1":
    def fits(value, schema, root) -> bool:
        """The part of JSON Schema draft 7 that the export uses. Formats are not checked."""
        if schema is True:
            return True
        if "$ref" in schema:
            return fits(value, root["definitions"][schema["$ref"].rsplit("/", 1)[1]], root)
        names = {dict: "object", list: "array", str: "string", bool: "boolean", int: "integer",
                 type(None): "null"}
        kinds = schema.get("type", names[type(value)])
        if names[type(value)] not in ([kinds] if isinstance(kinds, str) else kinds):
            return False
        if "enum" in schema and value not in schema["enum"]:
            return False
        if not all(fits(value, part, root) for part in schema.get("allOf", [])):
            return False
        if "anyOf" in schema and not any(fits(value, part, root) for part in schema["anyOf"]):
            return False
        if "oneOf" in schema and sum(fits(value, part, root) for part in schema["oneOf"]) != 1:
            return False
        if isinstance(value, list):
            return all(fits(item, schema.get("items", True), root) for item in value)
        if isinstance(value, dict):
            fields = schema.get("properties", {})
            return (all(name in value for name in schema.get("required", []))
                    and all(fits(value[name], fields[name], root) for name in value if name in fields)
                    and (schema.get("additionalProperties") is not False or set(value) <= set(fields)))
        return True


    def test_the_synthetic_threads_fit_the_schema_of_the_installed_client(tmp_path):
        assert sys.platform == "darwin" and shutil.which("codex")
        binary = Path(shutil.which("codex"))
        guard = qualify_codex.macos_guard(binary, tmp_path)
        assert qualify_codex.guard_problem(guard) is None
        box = qualify_codex.Box(binary, tmp_path, guard)
        assert box.run("app-server", "generate-json-schema", "--out", str(box.root / "s"))[0] == 0
        root = json.loads((box.root / "s/v2/ThreadReadResponse.json").read_text(encoding="utf-8"))
        for turns in (TURNS, history(status="inProgress", completedAt=None, startedAt=None),
                      history(status="interrupted", completedAt=None), history(startedAt=...),
                      history(itemsView="notLoaded", items=[])):
            assert fits({"thread": {**THREAD, "turns": turns}}, root, root)
        for turns in (history(id=...), history(status="other"), history(items=[{"type": "x"}])):
            assert not fits({"thread": {**THREAD, "turns": turns}}, root, root)


    def test_the_installed_client_gives_the_recorded_report(capsys):
        """The document holds the output of the tool, so a new version makes this test fail."""
        assert qualify_codex.main([]) == 1
        printed = capsys.readouterr().out.strip()
        document = (REPO / "docs/qualification/codex.md").read_text(encoding="utf-8")
        recorded = re.search(r"<!-- report -->\n(.*?)\n<!-- /report -->", document, re.S)
        assert recorded and recorded.group(1).strip() == printed
