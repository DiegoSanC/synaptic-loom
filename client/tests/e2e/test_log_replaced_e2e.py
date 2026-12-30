"""A replaced decision and a missed search, read across the REAL boundary (RT.1.5, RT.3.4).

A live ``uvicorn server.app:app`` on a temp ``LOOM_DB``, entries and one item link posted
through the real HTTP API, and the real ``loom`` CLI as a subprocess. The rendering is pinned
byte for byte in ``test_cli_log_replaced_first.py`` and ``test_cli_log_recovery_hint.py``;
this pins that what the real server serves reaches it. Every expected value is a literal.
"""
from __future__ import annotations

import json

import pytest
import requests

from test_log_items_e2e import PROJECT, _post
from test_phase2_e2e import Server, _adduser, _free_port, _loom, _register_project

pytestmark = pytest.mark.e2e

OLD = "- [decision] **Keep exports for 30 days** — storage was tight."
KEPT = "- [method] **Exports are written by the nightly worker** — one writer."
NEW = "- [decision] **Keep exports for 90 days** — the auditors asked for a quarter."


def _entry(title: str, *items: str) -> tuple[str, list[dict]]:
    content = (f"---\ntype: decision-log-entry\ntitle: \"{title}\"\nstatus: current\n---\n"
               "## Decisions\n" + "\n".join(items) + "\n")
    return content, [{"item_type": text[3:text.index("]")], "labelled": True, "text_md": text}
                     for text in items]


@pytest.fixture
def grep(tmp_path):
    db = tmp_path / "server" / "loom.db"
    db.parent.mkdir(parents=True)
    srv = Server(db, _free_port())
    try:
        token = _adduser(db, "reader")
        _register_project(srv.url, token)
        for n, entry in enumerate((_entry("Keep exports for 30 days", OLD, KEPT),
                                   _entry("Keep exports for 90 days", NEW)), 1):
            assert _post(srv.url, token, f"s-{n}", entry[0], items=entry[1],
                         item_types=sorted({i["item_type"] for i in entry[1]})) == n
        link = requests.post(f"{srv.url}/api/item-links", timeout=10,
                             headers={"Authorization": f"Bearer {token}"},
                             json={"from": "2.1", "to": "1.1", "kind": "supersedes"})
        assert link.status_code == 201, link.text
        home = tmp_path / "loom_home"
        home.mkdir()
        (home / "config.json").write_text(json.dumps(
            {"server_url": srv.url, "token": token}), encoding="utf-8")

        def run(*args: str) -> str:
            cp = _loom(["log", PROJECT, "--grep", *args], home)
            assert (cp.returncode, cp.stderr) == (0, "")
            return cp.stdout
        yield run
    finally:
        srv.terminate()


def _at(out: str, *phrases: str) -> list[int]:
    assert [out.count(p) for p in phrases] == [1] * len(phrases), out
    return [out.index(p) for p in phrases]


def test_the_notice_precedes_the_retired_title_and_snippet_and_all_keeps_the_text(grep):
    out = grep("exports days")
    order = _at(out, "\n1.1 → replaced by 2.1 on ", '"Keep exports for 30 days"  ·  1 of 2 items\n',
                "\n  match: ", "for 30 **days**")
    assert order == sorted(order)
    assert f"1.1  {OLD}" not in out and f"\n2.1  {NEW}\n" in out
    assert "(to narrow it" not in out, "exact hits: nothing to recover from"

    history = grep("exports days", "--all")
    order = _at(history, '"Keep exports for 30 days"  ·  1 of 2 items\n\nmatch: ', f"\n1.1  {OLD}\n")
    assert order == sorted(order) and "→" not in history


def test_a_current_sibling_of_a_replaced_item_still_answers(grep):
    assert f"\n1.2  {KEPT}\n" in grep("nightly worker")


def test_a_missed_search_ends_with_one_next_step(grep):
    assert grep("kubernetes").endswith(
        "(no entries match this search)\n"
        "(try again with fewer words, or with other words for the same thing)\n")
    partial = grep("auditors kubernetes")
    order = _at(partial, "(no entry holds every word of this search; ",
                "(to narrow it, search again with words from a hit below, or with fewer words)\n",
                f"\n2.1  {NEW}\n")
    assert order == sorted(order)
