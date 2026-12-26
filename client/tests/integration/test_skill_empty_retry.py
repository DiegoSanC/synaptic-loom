"""The `/loom` skill's one retry after an empty topic search (DESIGN.md §12.3, RT.1.6).

The retry is an instruction to the agent, not code: what can be checked is that the skill
states its trigger, its limits and its exclusions, that each note it quotes is one the real
CLI prints, and that the CLI itself never searches twice.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from werkzeug.wrappers import Response

from loom import cli

SKILL = Path(__file__).resolve().parents[3] / "client" / "skills" / "loom" / "SKILL.md"
HEADING = "**One retry, only after an empty topic search.**"


@pytest.fixture(scope="module")
def section():
    """The retry's own paragraphs, on one line (the file wraps its text)."""
    text = SKILL.read_text(encoding="utf-8")
    assert text.count(HEADING) == 1
    body = text[text.index(HEADING):]
    return " ".join(body[:body.index("\n\nPresent the relevant decisions")].split())


def test_the_trigger_is_a_successful_topic_search_with_no_hits(section):
    assert "`--grep`" in section
    assert "exits 0" in section and "nothing on stderr" in section
    assert "`(no entries match this search)`" in section
    assert "ONE more time" in section
    assert "synonym" in section and "acronym" in section


def test_only_the_terms_change(section):
    assert "Change only the `--grep` terms" in section
    for kept in ("same project", "`--type`", "`--limit`", "`--source skill`"):
        assert kept in section, kept
    assert "Never widen the search to another project or ask for more access" in section
    assert "secret" in section and "personal data" in section


def test_it_names_every_result_that_is_not_retried(section):
    excluded = section[section.index("Do not make this retry after"):]
    for case in ("a command that failed", "configuration", "partial", "digest", "hidden"):
        assert case in excluded, case


def test_a_second_empty_answer_ends_the_search(section):
    assert "If the second search is empty too, stop" in section


def test_the_section_names_no_agent_and_no_agent_variable(section):
    assert not re.search(r"claude|codex|\bagy\b|\$\w+|\$\{", section, re.IGNORECASE)


# --- The notes the skill quotes are the ones the CLI prints ---------------------------------
ITEM = "- [decision] **Keep logs for 7 days** — disk was small."


def _entry(eid, content, **extra):
    return {"id": eid, "author": "ana", "session_id": f"s-{eid}",
            "created_at": "2026-05-01T10:00:00Z", "content_md": content, "status": "current",
            "links_in": [], "links_out": [], **extra}


@pytest.fixture
def search(env, monkeypatch, capsys):
    """`search(entries, items)`: stdout of one `--grep`, and the terms the server was asked."""
    def run(entries, items=(), digest=None):
        env.config("claude")
        monkeypatch.setenv("LOOM_HOME", str(env.home))
        monkeypatch.chdir(env.repo)
        project = {"id": 5, "canonical_remote": "github.com/org/b", "name": "b"}
        asked = []

        def reply(body):
            return Response(json.dumps(body), content_type="application/json")

        def listing(request):
            if "q" in request.args:
                asked.append(request.args["q"])
                return reply({"entries": entries, "has_more": False})
            return reply({"entries": [digest] if digest else [], "has_more": False})

        env.httpserver.expect_request("/api/projects").respond_with_handler(
            lambda r: reply({"project": project} if r.args.get("remote")
                            else {"projects": [project]}))
        env.httpserver.expect_request("/api/projects/5/entries").respond_with_handler(listing)
        env.httpserver.expect_request("/api/projects/5/items").respond_with_handler(
            lambda r: reply({"items": list(items)}))
        assert cli.main(["log", "--grep", "2FA", "--source", "skill", "--limit", "30"]) == 0
        captured = capsys.readouterr()
        assert captured.err == ""
        return captured.out, asked
    return run


def test_an_empty_search_prints_the_trigger_and_the_cli_does_not_retry(search, section):
    out, asked = search([])
    assert "(no entries match this search)" in out
    assert asked == ["2FA"]


@pytest.mark.parametrize("case", ["digest", "hidden", "partial"])
def test_the_excluded_results_do_not_print_the_trigger(case, search):
    item = {"entry_id": 4, "ordinal": 1, "text_md": ITEM, "status": "current",
            "links_in": [], "links_out": []}
    content = f"## Decisions\n{ITEM}\n"
    pages = {
        "digest": lambda: search([], digest=_entry(90, "---\ntype: digest\n---\nThe state.\n")),
        "hidden": lambda: search([_entry(4, content)], [{**item, "match": False}]),
        "partial": lambda: search([_entry(4, content, match_mode="any_term")],
                                  [{**item, "match": True, "match_mode": "any_term"}]),
    }
    out, _ = pages[case]()
    assert "(no entries match this search)" not in out
    expected = {"digest": "(no entries beyond the digest above)",
                "hidden": "--whole-entries prints them whole",
                "partial": "(no entry holds every word of this search"}
    assert expected[case] in out
