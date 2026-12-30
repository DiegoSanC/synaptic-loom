"""A filtered `loom log` says a hit was replaced BEFORE it prints the old wording (RT.3.4).

Two boundaries, both through `cli.main`: the judged corpus of ``test/retrieval_eval/``
against the real routes in process, for the questions whose answer changed over time, and
literal pages from a stub server for the shapes that corpus does not have. Every expected
output is a literal.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from unittest import mock

import pytest
from werkzeug.wrappers import Response

from loom import cli

HARNESS = Path(__file__).resolve().parents[3] / "test" / "retrieval_eval" / "run_eval.py"
FRAMING = cli.REFERENCE_FRAMING + "\n\n"
RULE = "─" * 72 + "\n"


# --------------------------------------------------------------------------- #
# The judged corpus, real server and client                                    #
# --------------------------------------------------------------------------- #
def _load_harness():
    # `test/` is not a package. The name differs from the ones the other suites register.
    spec = importlib.util.spec_from_file_location("retrieval_run_eval_replaced", HARNESS)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module     # its dataclasses resolve their module through it
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def printed(tmp_path_factory):
    """`printed(terms)`: what the skill's search prints once three decisions of the corpus
    are linked to what replaced them. Entries are posted in order, so eNN has id NN."""
    from server import db

    bench = _load_harness()
    with bench._server(tmp_path_factory.mktemp("replaced_first")) as (client, auth):
        for n, entry in enumerate(bench.load_corpus(bench.CORPUS.read_text("utf-8")), 1):
            assert (entry.key, bench._post(client, auth, entry)) == (f"e{n:02d}", n)
        with mock.patch.object(db, "iso_now", return_value="2026-11-02T09:00:00Z"):
            for new, old in (("24.1", "8.2"), ("28.1", "22.1"), ("30.2", "20.2")):
                resp = client.post("/api/item-links", headers=auth,
                                   json={"from": new, "to": old, "kind": "supersedes"})
                assert resp.status_code == 201, resp.text
        yield lambda terms: bench.loom_log(client, terms)


def _in_order(text: str, *phrases: str) -> None:
    """Each phrase is in ``text`` exactly once, and they come in this order."""
    assert [text.count(p) for p in phrases] == [1] * len(phrases), text
    at = [text.index(p) for p in phrases]
    assert at == sorted(at), text


def test_a_replaced_item_beside_a_current_one_is_announced_before_its_snippet(printed):
    out = printed("exchange rates cached")      # t3

    _in_order(out,
              '"Redis for the exchange-rate cache instead of an in-process…"  ·  2 of 2 items\n',
              "\n8.1  - [decision] **Redis for the exchange-rate cache",
              "\n8.2 → replaced by 24.1 on 2026-11-02 (link 1)\n",
              "for one hour",
              '"Exchange rates are now cached for 15 minutes"  ·  1 of 1 items\n',
              "\n24.1  - [fact] **Exchange rates are now cached for 15 minutes**")


def test_a_title_that_quotes_a_replaced_item_comes_after_the_notice(printed):
    out = printed("backups kept days")          # t6

    _in_order(out,
              "\n22.1 → replaced by 28.1 on 2026-11-02 (link 2)\n",
              '"Nightly `pg_dump` backups to object storage, kept for 30 da…"  ·  1 of 2 items\n',
              "\n  match: - [decision] **Nightly `pg_dump`",
              '"Backups are now kept for 90 days instead of 30"  ·  1 of 4 items\n',
              "\n28.1  - [decision] **Backups are now kept for 90 days")


def test_a_title_that_still_holds_is_not_marked_by_a_replaced_sibling(printed):
    out = printed("billing run job customer")   # t9

    _in_order(out,
              '"Dramatiq with Redis for background jobs instead of Celery"  ·  1 of 2 items\n',
              "\n20.2 → replaced by 30.2 on 2026-11-02 (link 3)\n",
              "is one **job** per **customer**",
              "\n30.2  - [decision] **The month-end billing run is now one job per batch of 50")


def test_an_older_decision_nothing_replaced_prints_as_it_always_has(printed):
    out = printed("integration tests docker")   # d1

    assert "→" not in out and cli.SUPERSEDED_PREFIX not in out
    _in_order(out,
              '"Move the integration tests to the new Docker base image"  ·  1 of 4 items\n\nmatch: ',
              "\n29.1  - [task] **Move the integration tests",
              '"GitHub Actions instead of a self-hosted Jenkins"  ·  1 of 3 items\n\nmatch: ',
              "\n5.3  - [fact] **The integration tests need a running Docker daemon**")


# --------------------------------------------------------------------------- #
# Literal pages                                                                #
# --------------------------------------------------------------------------- #
OLD = "- [decision] **Keep logs for 7 days** — disk was small."
SIBLING = "- [method] **Rotate logs at midnight** — quiet hour."
THIRD = "- [fact] **Logs live on the data volume** — see compose."
HEADER = "[2026-05-01T10:00:00Z] ana  ·  session s-4\n"
NOTICE = "4.1 → replaced by 9.1 on 2026-06-01 (link 3)\n"


def _entry(content=None, *, status="current", links_in=(), **hit):
    if content is None:
        content = ("---\ntype: decision-log-entry\ntitle: \"Keep logs for 7 days\"\n"
                   f"status: current\n---\n## Decisions\n{OLD}\n{SIBLING}\n{THIRD}\n")
    return {"id": 4, "author": "ana", "session_id": "s-4",
            "created_at": "2026-05-01T10:00:00Z", "content_md": content, "status": status,
            "links_in": list(links_in), "links_out": [], **hit}


def _item(n, text, *, match=True, **extra):
    return {"entry_id": 4, "ordinal": n, "text_md": text, "match": match,
            "status": "current", "links_in": [], "links_out": [], **extra}


def _linked(kind="supersedes", status="superseded"):
    return {"status": status, "links_in": [
        {"id": 3, "from": "9.1", "kind": kind, "created_at": "2026-06-01T08:00:00Z",
         "revoked_at": None}]}


ENTRY_LINK = {"from_entry": 9, "kind": "supersedes", "created_at": "2026-06-01T08:00:00Z"}


@pytest.fixture
def log(env, monkeypatch, capsys):
    """`log(entries, items, *args)`: the exact stdout of `loom log <args>` on that page.
    ``items=None`` is a server that has no items route."""
    def run(entries, items, *args, digest=None):
        env.config("claude")
        monkeypatch.setenv("LOOM_HOME", str(env.home))
        monkeypatch.chdir(env.repo)
        project = {"id": 5, "canonical_remote": "github.com/org/b", "name": "b"}

        def listing(request):
            searched = "q" in request.args or "type" in request.args
            page = entries if searched or digest is None else [digest]
            return _json({"entries": page, "has_more": False})

        env.httpserver.expect_request("/api/projects").respond_with_handler(
            lambda r: _json({"project": project} if r.args.get("remote")
                            else {"projects": [project]}))
        env.httpserver.expect_request("/api/projects/5/entries").respond_with_handler(listing)
        env.httpserver.expect_request("/api/projects/5/items").respond_with_handler(
            lambda r: _json({"detail": "Not Found"}, 404) if items is None
            else _json({"items": items}))
        assert cli.main(["log", *args]) == 0
        return capsys.readouterr().out
    return run


def _json(body, status=200):
    return Response(json.dumps(body), status=status, content_type="application/json")


def test_the_replaced_title_item_is_one_group_and_its_siblings_follow(log):
    out = log([_entry()], [_item(1, OLD, snippet="Keep **logs** for 7 days", **_linked()),
                           _item(2, SIBLING, snippet="Rotate **logs**"),
                           _item(3, THIRD, match=False)], "--grep", "logs", "--no-digest")

    assert out == (FRAMING + RULE + HEADER + NOTICE
                   + '"Keep logs for 7 days"  ·  2 of 3 items\n'
                   "  match: Keep **logs** for 7 days\n\n"
                   "match: Rotate **logs**\n"
                   f"4.2  {SIBLING}\n\n")


def test_a_replaced_title_is_announced_even_when_only_a_sibling_matched(log):
    out = log([_entry()], [_item(1, OLD, match=False, **_linked()),
                           _item(2, SIBLING, snippet="**Rotate** logs")],
              "--grep", "rotate", "--no-digest")

    assert out == (FRAMING + RULE + HEADER + NOTICE
                   + '"Keep logs for 7 days"  ·  1 of 2 items\n\n'
                   f"match: **Rotate** logs\n4.2  {SIBLING}\n\n")


def test_type_puts_the_notice_before_the_title_too(log):
    out = log([_entry()], [_item(1, OLD, **_linked()), _item(2, SIBLING, match=False)],
              "--type", "decision", "--no-digest")

    assert out == FRAMING + RULE + HEADER + NOTICE + '"Keep logs for 7 days"  ·  1 of 2 items\n\n'


def test_a_duplicate_item_keeps_its_note_and_its_title_is_not_called_replaced(log):
    out = log([_entry()], [_item(1, OLD, snippet="7 **days**",
                                 **_linked("duplicates", "duplicate"))],
              "--grep", "days", "--no-digest")

    assert out == (FRAMING + RULE + HEADER + '"Keep logs for 7 days"  ·  1 of 1 items\n\n'
                   "4.1 → duplicate of 9.1 (link 3)\n  match: 7 **days**\n\n")


def test_a_replaced_status_no_link_explains_invents_no_notice(log):
    out = log([_entry()], [_item(1, OLD, snippet="7 **days**", status="superseded")],
              "--grep", "days", "--no-digest")

    assert out == (FRAMING + RULE + HEADER + '"Keep logs for 7 days"  ·  1 of 1 items\n\n'
                   f"match: 7 **days**\n4.1  {OLD}\n\n")


@pytest.mark.parametrize("items", [[], None], ids=["un-itemized", "no items route"])
def test_a_superseded_entry_says_so_before_the_words_that_matched(items, log):
    page = [_entry(status="superseded", links_in=[ENTRY_LINK], snippet="7 **days**")]

    assert log(page, items, "--grep", "days", "--no-digest") == (
        FRAMING + RULE + HEADER + "superseded by #9 on 2026-06-01\n  match: 7 **days**\n\n")


def test_all_prints_the_history_of_a_replaced_item_as_it_always_has(log):
    out = log([_entry()], [_item(1, OLD, snippet="Keep **logs**", **_linked()),
                           _item(2, SIBLING, snippet="Rotate **logs**")],
              "--grep", "logs", "--all", "--no-digest")

    assert out == (FRAMING + RULE + HEADER + '"Keep logs for 7 days"  ·  2 of 2 items\n\n'
                   f"match: Keep **logs**\n4.1  {OLD}\nmatch: Rotate **logs**\n4.2  {SIBLING}\n\n")


def test_all_prints_a_superseded_entry_as_it_always_has(log):
    entry = _entry(status="superseded", links_in=[ENTRY_LINK], snippet="7 **days**")

    assert log([entry], [_item(1, OLD, snippet="7 **days**")],
               "--grep", "days", "--all", "--no-digest") == (
        FRAMING + RULE + HEADER + '"Keep logs for 7 days"  ·  1 of 1 items\n\n'
        f"match: 7 **days**\n4.1  {OLD}\n\n")


def test_all_prints_an_un_itemized_superseded_entry_as_it_always_has(log):
    entry = _entry(status="superseded", links_in=[ENTRY_LINK], snippet="7 **days**")

    assert log([entry], [], "--grep", "days", "--all", "--no-digest") == (
        FRAMING + RULE + "match: 7 **days**\n" + HEADER + "\n"
        + entry["content_md"].replace("status: current", "status: superseded (by #9)") + "\n")


def test_a_collapsed_itemized_entry_prints_its_notice_first_and_no_old_title(log):
    page = [_entry(status="superseded", links_in=[ENTRY_LINK], snippet="7 **days**")]
    items = [_item(1, OLD, snippet="7 **days**", **_linked()), _item(2, SIBLING, match=False)]

    assert log(page, items, "--grep", "days", "--no-digest") == (
        FRAMING + RULE + HEADER + "superseded by #9 on 2026-06-01\n  match: 7 **days**\n\n")


def test_an_entry_whose_every_item_was_replaced_announces_each_before_its_old_words(log):
    out = log([_entry()], [_item(1, OLD, snippet="Keep **logs**", **_linked()),
                           _item(2, SIBLING, snippet="Rotate **logs**", **_linked())],
              "--grep", "logs", "--no-digest")

    assert out == (FRAMING + RULE + HEADER + NOTICE + '"Keep logs for 7 days"  ·  2 of 2 items\n'
                   "  match: Keep **logs**\n\n"
                   "4.2 → replaced by 9.1 on 2026-06-01 (link 3)\n  match: Rotate **logs**\n\n")


def test_whole_entries_stays_the_previous_rendering(log):
    page = [_entry(status="superseded", links_in=[ENTRY_LINK], snippet="7 **days**")]

    assert log(page, [], "--grep", "days", "--whole-entries", "--no-digest") == (
        FRAMING + RULE + "match: 7 **days**\n" + HEADER + "superseded by #9 on 2026-06-01\n\n")
