"""One next step under a `loom log --grep` that found nothing, or only partial matches (RT.1.4).

Literal pages from a stub server, read through `cli.main`. The hint belongs to the budgeted
rendering: `--no-digest`, `--whole-entries` and `--all` keep the output
they had.
"""
from __future__ import annotations

import json

import pytest
from werkzeug.wrappers import Response

from loom import cli

FRAMING = cli.REFERENCE_FRAMING + "\n\n"
RULE = "─" * 72 + "\n"
HEADER = "[2026-05-01T10:00:00Z] ana  ·  session s-4\n"
EMPTY = "(try again with fewer words, or with other words for the same thing)\n"
PARTIAL = "(to narrow it, search again with words from a hit below, or with fewer words)\n"
PAGE_NOTE = "(no entry holds every word of this search; these hold some of them, best first)\n"
ONE = "- [decision] **Keep logs for 7 days** — disk was small."
TWO = "- [method] **Rotate at midnight** — quiet hour."
CONTENT = f"## Decisions\n{ONE}\n{TWO}\n"
TITLE = '"Keep logs for 7 days"  ·  '


def _entry(eid=4, content=CONTENT, **hit):
    return {"id": eid, "author": "ana", "session_id": f"s-{eid}",
            "created_at": "2026-05-01T10:00:00Z", "content_md": content, "status": "current",
            "links_in": [], "links_out": [], **hit}


def _item(n, text, *, eid=4, match=True, **extra):
    return {"entry_id": eid, "ordinal": n, "text_md": text, "match": match,
            "status": "current", "links_in": [], "links_out": [], **extra}


def _digest(body="The state."):
    return _entry(90, f"---\ntype: digest\n---\n{body}\n")


LOOSE = {"match_mode": "any_term"}


@pytest.fixture
def log(env, monkeypatch, capsys):
    """`log(entries, items, *args)`: the exact stdout of `loom log <args>` on that page."""
    def run(entries, items, *args, digest=None, has_more=False, budget=8000):
        env.httpserver.clear()          # a test may read several pages
        env.config("claude")
        config = {**env.config_json(), "log": {"char_budget": budget}}
        (env.home / "config.json").write_text(json.dumps(config), encoding="utf-8")
        monkeypatch.setenv("LOOM_HOME", str(env.home))
        monkeypatch.chdir(env.repo)
        project = {"id": 5, "canonical_remote": "github.com/org/b", "name": "b"}

        def reply(body):
            return Response(json.dumps(body), content_type="application/json")

        def listing(request):
            searched = "q" in request.args or "type" in request.args
            page = entries if searched or digest is None else [digest]
            return reply({"entries": page, "has_more": has_more and searched})

        env.httpserver.expect_request("/api/projects").respond_with_handler(
            lambda r: reply({"project": project} if r.args.get("remote")
                            else {"projects": [project]}))
        env.httpserver.expect_request("/api/projects/5/entries").respond_with_handler(listing)
        env.httpserver.expect_request("/api/projects/5/items").respond_with_handler(
            lambda r: reply({"items": items}))
        assert cli.main(["log", *args]) == 0
        out = capsys.readouterr().out
        assert len(out) <= budget or "--no-digest" in args
        return out
    return run


def test_a_search_that_found_nothing_says_what_to_try(log):
    assert log([], [], "--grep", "retention policy") == (
        FRAMING + "(no entries match this search)\n" + EMPTY)


def test_a_search_with_nothing_beyond_the_digest_says_what_to_try(log):
    out = log([], [], "--grep", "retention", digest=_digest())

    assert out.endswith("The state.\n\n(no entries beyond the digest above)\n" + EMPTY)


def test_a_partial_page_opens_with_its_note_and_then_the_next_step(log):
    out = log([_entry(**LOOSE)], [_item(1, ONE, snippet="Keep **logs**", **LOOSE),
                                  _item(2, TWO, match=False)], "--grep", "logs retention")

    assert out == (FRAMING + PAGE_NOTE + PARTIAL + "\n" + RULE + HEADER + TITLE
                   + "1 of 2 items, each holding some of the words\n\n"
                   f"match: Keep **logs**\n4.1  {ONE}\n\n")


def test_items_that_each_hold_some_words_get_the_next_step_without_the_page_note(log):
    out = log([_entry()], [_item(1, ONE, **LOOSE), _item(2, TWO, **LOOSE)],
              "--grep", "logs midnight")

    assert out == (FRAMING + PARTIAL + "\n" + RULE + HEADER + TITLE
                   + "2 of 2 items, each holding some of the words\n\n"
                   f"4.1  {ONE}\n4.2  {TWO}\n\n")


@pytest.mark.parametrize("args", [("--grep", "logs"), ("--type", "decision")])
def test_an_answer_with_an_exact_hit_prints_no_hint(args, log):
    exact = _entry(4), [_item(1, ONE), _item(2, TWO, match=False)]
    partial = _entry(3), [_item(1, ONE, eid=3, **LOOSE)]

    out = log([exact[0], partial[0]], exact[1] + partial[1], *args)

    assert "4.1  " in out and "3.1  " in out
    assert PARTIAL not in out and EMPTY not in out


def test_an_empty_view_that_is_not_an_empty_search_keeps_its_own_note(log):
    assert log([], [], "--type", "task") == FRAMING + "(no entries match this search)\n"
    assert log([], []) == FRAMING + "(this project has no logbook entries yet)\n"
    assert log([_entry()], [_item(1, ONE, match=False)], "--grep", "ana") == (
        FRAMING + cli.NO_ITEM_MATCH_NOTE + "\n")
    assert log([], [], "--grep", "logs", has_more=True) == FRAMING + cli.SHORT_PAGE_NOTE + "\n"


@pytest.mark.parametrize("flag", ["--no-digest", "--whole-entries", "--all"])
def test_the_older_renderings_print_no_hint(flag, log):
    assert log([], [], "--grep", "retention", flag) == FRAMING + "(no entries match this search)\n"
    assert PARTIAL not in log([_entry(**LOOSE)], [], "--grep", "logs retention", flag)


def test_the_hint_gives_way_when_only_the_answer_fits_the_budget(log):
    """Every digest length is tried, so the boundary is crossed whatever the wording costs:
    first note and hint, then the note alone, and never the hint without its note."""
    seen = []
    for n in range(200, 700, 10):
        out = log([], [], "--grep", "retention", digest=_digest("q" * n), budget=1000)
        shown = ("(no entries beyond" in out, EMPTY in out)
        if not seen or seen[-1] != shown:
            seen.append(shown)

    assert seen == [(True, True), (True, False), (False, False)]


def test_the_hint_never_costs_the_reader_the_only_hit(log):
    seen = []
    for n in range(100, 700, 10):
        text = f"- [fact] **Logs** — {'x' * n}"
        out = log([_entry(content=text, **LOOSE)], [_item(1, text, **LOOSE)],
                  "--grep", "logs retention", budget=1000)
        shown = ("4.1  " in out, PARTIAL in out)
        if not seen or seen[-1] != shown:
            seen.append(shown)

    assert seen == [(True, True), (True, False), (False, False)]
