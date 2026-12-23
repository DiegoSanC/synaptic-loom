"""D25 — every function that queries project data applies the scope it is given.

One database, two projects, written from literals below. Each function is called with
`only({1})`, `only({2})`, `only(())` and `EVERYTHING`, and what it answers for a project
outside the scope is compared with what it answers for an id that was never used.
"""
import zlib

import pytest

from server import access, app, db, extracts, feedback, items, search, ui_queries

ALPHA, BETA = access.only({1}), access.only({2})
NOTHING, EVERYTHING = access.only(()), access.EVERYTHING
UNUSED = 999    # no project, entry or link of the corpus has this id

CORPUS = """
INSERT INTO users (id, name, email, token_hash, created_at) VALUES
  (1, 'dev1', 'dev1@example.test', 'h1', '2026-01-01T00:00:00Z'),
  (2, 'dev2', 'dev2@example.test', 'h2', '2026-01-01T00:00:00Z');
INSERT INTO projects (id, canonical_remote, name, created_by, created_at) VALUES
  (1, 'github.com/acme/alpha', 'alpha', 1, '2026-01-01T00:00:00Z'),
  (2, 'github.com/acme/beta', 'beta', 2, '2026-01-02T00:00:00Z');
INSERT INTO entries (id, project_id, user_id, session_id, content_md, content_hash,
                     created_at) VALUES
  (1, 1, 1, 's1', 'webhook retries in alpha', 'c1', '2026-02-01T00:00:00Z'),
  (2, 1, 1, 's2', 'webhook deadline in alpha', 'c2', '2026-02-02T00:00:00Z'),
  (3, 2, 2, 's3', 'webhook retries in beta', 'c3', '2026-02-03T00:00:00Z'),
  (4, 2, 2, 's4', 'webhook deadline in beta', 'c4', '2026-02-04T00:00:00Z');
INSERT INTO entry_item_types (entry_id, item_type) VALUES
  (1, 'decision'), (2, 'fact'), (3, 'decision'), (4, 'fact');
INSERT INTO entry_items (id, entry_id, ordinal, item_type, labelled, text_md) VALUES
  (11, 1, 1, 'decision', 1, 'webhook retries in alpha'),
  (21, 2, 1, 'fact', 1, 'webhook deadline in alpha'),
  (31, 3, 1, 'decision', 1, 'webhook retries in beta'),
  (41, 4, 1, 'fact', 1, 'webhook deadline in beta');
INSERT INTO item_links (id, from_item, to_item, kind, created_by, created_at) VALUES
  (1, 21, 11, 'supersedes', 1, '2026-03-01T00:00:00Z'),
  (2, 41, 31, 'supersedes', 2, '2026-03-01T00:00:00Z');
INSERT INTO recall_events (user_id, project_id, source, query, result_count, created_at)
VALUES
  (1, 1, 'skill', 'webhook', 2, '2026-03-02T00:00:00Z'),
  (2, 2, 'skill', 'webhook', 2, '2026-03-02T00:00:00Z'),
  (2, 2, 'cli', NULL, 2, '2026-03-02T00:00:00Z');
INSERT INTO recall_feedback (user_id, project_id, item_id, verdict, note, feedback_hash,
                             created_at) VALUES
  (1, 1, 11, 'useful', 'n', 'f1', '2026-03-03T00:00:00Z'),
  (1, 2, 31, 'useful', 'n', 'f2', '2026-03-03T00:00:00Z'),
  (2, 2, 31, 'useful', 'n', 'f3', '2026-03-03T00:00:00Z'),
  (2, 2, 41, 'stale', 'n', 'f4', '2026-03-03T00:00:00Z');
"""


@pytest.fixture
def corpus(env):
    """The path of a server database that holds `CORPUS` and one extract per project."""
    conn = db.connect(env)
    try:
        conn.executescript(CORPUS)
        conn.executemany(
            "INSERT INTO entry_extracts (entry_id, body, chars, created_at) "
            "VALUES (?, ?, ?, '2026-02-01T00:00:00Z')",
            [(1, zlib.compress(b"said in alpha"), 13), (3, zlib.compress(b"said in beta"), 12)])
        conn.commit()
    finally:
        conn.close()
    return env


@pytest.fixture
def conn(corpus):
    connection = db.connect(corpus)
    yield connection
    connection.close()


# --------------------------------------------------------------------------- #
# extracts.fetch                                                               #
# --------------------------------------------------------------------------- #
IN_ALPHA = {"entry_id": 1, "extract": "said in alpha", "chars": 13}
IN_BETA = {"entry_id": 3, "extract": "said in beta", "chars": 12}


@pytest.mark.parametrize("scope, alpha, beta", [
    (ALPHA, IN_ALPHA, None), (BETA, None, IN_BETA), (NOTHING, None, None),
    (EVERYTHING, IN_ALPHA, IN_BETA),
])
def test_extract_fetch_reads_only_the_projects_in_scope(conn, scope, alpha, beta):
    assert extracts.fetch(conn, scope, 1) == alpha
    assert extracts.fetch(conn, scope, 3) == beta
    assert extracts.fetch(conn, scope, UNUSED) is None


# --------------------------------------------------------------------------- #
# items.find_item, items.create_link                                           #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("scope, alpha, beta", [
    (ALPHA, (11, 1), None), (BETA, None, (31, 2)), (NOTHING, None, None),
    (EVERYTHING, (11, 1), (31, 2)),
])
def test_find_item_finds_only_the_projects_in_scope(conn, scope, alpha, beta):
    assert items.find_item(conn, scope, "1.1") == alpha
    assert items.find_item(conn, scope, "3.1") == beta
    assert items.find_item(conn, scope, f"{UNUSED}.1") is None


def _refusal(call, *ids) -> tuple[int, str, str]:
    """What `call` was refused with, the ids it was given replaced by `<id>`."""
    with pytest.raises(items.LinkRefused) as refused:
        call()
    detail = refused.value.detail
    for given in ids:
        detail = detail.replace(str(given), "<id>")
    return refused.value.status, refused.value.code, detail


def _link_items(conn, scope, from_id, to_id) -> int:
    return items.create_link(conn, scope, from_id=from_id, to_id=to_id, kind="duplicates",
                             rationale=None, user_id=1, created_at="2026-04-01T00:00:00Z")


def test_an_item_link_joins_only_items_in_scope(conn):
    conn.execute("DELETE FROM item_links")
    conn.commit()
    unknown = (404, "item_not_found", "No item <id>: the entry does not exist or has no items")
    # Both ends outside the scope, one end outside it, and an id that was never used.
    for scope, from_id, to_id, hidden in [
            (ALPHA, "4.1", "3.1", "4.1"), (ALPHA, "4.1", "1.1", "4.1"),
            (BETA, "3.1", "1.1", "1.1"), (NOTHING, "2.1", "1.1", "2.1"),
            (ALPHA, f"{UNUSED}.1", "1.1", f"{UNUSED}.1")]:
        assert _refusal(lambda: _link_items(conn, scope, from_id, to_id), hidden) == unknown
    assert conn.execute("SELECT count(*) FROM item_links").fetchone()[0] == 0

    _link_items(conn, ALPHA, "2.1", "1.1")
    _link_items(conn, EVERYTHING, "4.1", "3.1")
    assert [tuple(row) for row in conn.execute(
        "SELECT from_item, to_item FROM item_links ORDER BY id")] == [(21, 11), (41, 31)]
    # Two projects in scope are still two projects.
    assert _refusal(lambda: _link_items(conn, EVERYTHING, "3.1", "1.1")) == (
        422, "validation_error", "A link must join two items of the SAME project")


# --------------------------------------------------------------------------- #
# items.revoke_link                                                            #
# --------------------------------------------------------------------------- #
def _revoke(conn, scope, link_id) -> dict:
    return items.revoke_link(conn, scope, link_id, user_id=1, reason="wrong",
                             revoked_at="2026-04-02T00:00:00Z")


def _revoked(conn) -> list[int]:
    return [row[0] for row in conn.execute(
        "SELECT id FROM item_links WHERE revoked_at IS NOT NULL ORDER BY id")]


@pytest.mark.parametrize("scope, reachable", [
    (ALPHA, [1]), (BETA, [2]), (NOTHING, []), (EVERYTHING, [1, 2]),
])
def test_revoke_link_takes_back_only_links_in_scope(conn, scope, reachable):
    unknown = (404, "link_not_found", "No item link <id>")
    assert _refusal(lambda: _revoke(conn, scope, UNUSED), UNUSED) == unknown
    for link_id in (1, 2):
        if link_id in reachable:
            assert _revoke(conn, scope, link_id)["id"] == link_id
        else:
            assert _refusal(lambda: _revoke(conn, scope, link_id), link_id) == unknown
    assert _revoked(conn) == reachable


def test_a_link_outside_the_scope_does_not_say_that_it_is_already_revoked(conn):
    _revoke(conn, EVERYTHING, 2)
    assert _refusal(lambda: _revoke(conn, BETA, 2), 2)[:2] == (409, "already_revoked")
    assert _refusal(lambda: _revoke(conn, ALPHA, 2), 2) == _refusal(
        lambda: _revoke(conn, ALPHA, UNUSED), UNUSED)


# --------------------------------------------------------------------------- #
# items.items_for_entries                                                      #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("scope, alpha, beta", [
    (ALPHA, [(1, True), (2, False)], []), (BETA, [], [(3, True), (4, False)]),
    (NOTHING, [], []), (EVERYTHING, [(1, True), (2, False)], [(3, True), (4, False)]),
])
@pytest.mark.parametrize("filters", [
    {"item_type": "decision"}, {"q": "retries"}, {"q": "retries unheard", "any_term": True},
])
def test_items_for_entries_reads_only_the_projects_in_scope(conn, scope, alpha, beta, filters):
    def served(project_id):
        return [(item["entry_id"], item["match"]) for item in items.items_for_entries(
            conn, scope, project_id, [1, 2, 3, 4, UNUSED], **filters)]

    assert served(1) == alpha
    assert served(2) == beta
    assert served(UNUSED) == []


# --------------------------------------------------------------------------- #
# feedback.stats                                                               #
# --------------------------------------------------------------------------- #
TOP_ALPHA = {"item": "1.1", "project": "alpha", "item_type": "decision", "useful": 1}
TOP_BETA = {"item": "3.1", "project": "beta", "item_type": "decision", "useful": 2}


@pytest.mark.parametrize("scope, recalls, verdicts, top", [
    (ALPHA, (1, 0), (1, 0, 0), [TOP_ALPHA]),
    (BETA, (1, 1), (2, 0, 1), [TOP_BETA]),
    (NOTHING, (0, 0), (0, 0, 0), []),
    (access.only({UNUSED}), (0, 0), (0, 0, 0), []),
    (EVERYTHING, (2, 1), (3, 0, 1), [TOP_BETA, TOP_ALPHA]),
])
def test_stats_counts_only_the_projects_in_scope(conn, scope, recalls, verdicts, top):
    assert feedback.stats(conn, scope, None) == {
        "since": None,
        "recalls": dict(zip(("skill", "cli"), recalls)),
        "feedback": dict(zip(("useful", "not_applicable", "stale"), verdicts)),
        "top_useful": top,
    }


def test_the_most_useful_items_are_chosen_among_those_in_scope(conn):
    """Ten items of beta that two people found useful fill the whole list; the one of
    alpha that one person did is still the first of alpha's."""
    for n in range(2, 12):
        conn.execute("INSERT INTO entry_items (id, entry_id, ordinal, item_type, labelled, "
                     "text_md) VALUES (?, 3, ?, 'fact', 1, 'x')", (300 + n, n))
        for user in (1, 2):
            conn.execute(
                "INSERT INTO recall_feedback (user_id, project_id, item_id, verdict, note, "
                "feedback_hash, created_at) VALUES (?, 2, ?, 'useful', 'n', ?, "
                "'2026-03-04T00:00:00Z')", (user, 300 + n, f"g{n}-{user}"))
    conn.commit()
    everywhere = feedback.stats(conn, EVERYTHING, None)["top_useful"]
    assert len(everywhere) == 10 and TOP_ALPHA not in everywhere
    assert feedback.stats(conn, ALPHA, None)["top_useful"] == [TOP_ALPHA]


# --------------------------------------------------------------------------- #
# search.search_entries, search.list_entries                                   #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("scope, alpha, beta", [
    (ALPHA, [2, 1], []), (BETA, [], [4, 3]), (NOTHING, [], []), (EVERYTHING, [2, 1], [4, 3]),
])
@pytest.mark.parametrize("read", [
    lambda conn, scope, project_id, **page: search.search_entries(
        conn, scope, project_id, "webhook", **page),
    lambda conn, scope, project_id, **page: search.search_entries(
        conn, scope, project_id, "webhook unheard", any_term=True, **page),
    search.list_entries,
], ids=["ranked", "ranked-any-term", "unranked"])
def test_entries_are_read_only_from_the_projects_in_scope(conn, read, scope, alpha, beta):
    def served(project_id, **page):
        rows, has_more = read(conn, scope, project_id, **page)
        return [row["id"] for row in rows], has_more

    assert served(1) == (alpha, False)
    assert served(2) == (beta, False)
    assert served(UNUSED) == ([], False)
    # The page and its `has_more` are decided among the rows in scope.
    assert served(1, limit=1) == (alpha[:1], bool(alpha))
    assert served(2, limit=1) == (beta[:1], bool(beta))
    assert served(2, item_type="decision") == ([3] if beta else [], False)
    assert served(2, since="2026-02-03T00:00:00Z") == ([4] if beta else [], False)


def test_a_malformed_search_is_refused_the_same_whatever_the_scope(conn):
    for scope, project_id in [(EVERYTHING, 1), (ALPHA, 2), (ALPHA, UNUSED)]:
        with pytest.raises(search.InvalidQuery):
            search.search_entries(conn, scope, project_id, '"unbalanced')


@pytest.mark.parametrize("not_a_scope", [None, True, set(), frozenset({1}), "1", object()],
                         ids=["None", "True", "set", "frozenset", "str", "object"])
@pytest.mark.parametrize("q", ["webhook", "webhook unheard"])
@pytest.mark.parametrize("any_term", [False, True])
def test_a_search_refuses_what_is_not_a_scope_whatever_it_looks_for(conn, any_term, q,
                                                                    not_a_scope):
    """One word has no any-term reading, so that search finds nothing without a query; the
    scope it was given is still checked."""
    with pytest.raises(AttributeError):
        search.search_entries(conn, not_a_scope, 1, q, any_term=any_term)


def test_the_unranked_listing_refuses_an_unknown_label(conn):
    with pytest.raises(ValueError):
        search.list_entries(conn, EVERYTHING, 1, item_type="banana")


# --------------------------------------------------------------------------- #
# Projects: the listing, the lookups, the registration conflict                #
# --------------------------------------------------------------------------- #
ONE_PROJECT = [
    (ALPHA, [1], []), (BETA, [], [2]), (NOTHING, [], []), (EVERYTHING, [1], [2]),
]


def _ids(row) -> list[int]:
    return [] if row is None else [row["id"]]


@pytest.mark.parametrize("scope, alpha, beta", ONE_PROJECT)
def test_the_listing_holds_only_the_projects_in_scope(conn, scope, alpha, beta):
    assert [row["name"] for row in app._list_projects(conn, scope)] == [
        name for name, found in (("alpha", alpha), ("beta", beta)) if found]


@pytest.mark.parametrize("scope, alpha, beta", ONE_PROJECT)
def test_a_remote_is_looked_up_only_among_the_projects_in_scope(conn, scope, alpha, beta):
    """The one lookup of `GET /api/projects?remote=`, of the registration conflict and of
    `POST /api/entries`."""
    assert _ids(app._project_by_remote(conn, scope, "github.com/acme/alpha")) == alpha
    assert _ids(app._project_by_remote(conn, scope, "github.com/acme/beta")) == beta
    assert app._project_by_remote(conn, scope, "github.com/acme/never") is None


@pytest.mark.parametrize("scope, alpha, beta", ONE_PROJECT)
def test_a_path_is_looked_up_only_among_the_projects_in_scope(conn, scope, alpha, beta):
    conn.executemany(
        "INSERT INTO project_paths (project_id, user_id, path, hostname, created_at) "
        "VALUES (?, 1, ?, 'laptop', '2026-01-03T00:00:00Z')", [(1, "/src/a"), (2, "/src/b")])
    assert _ids(app._project_by_path(conn, scope, 1, "laptop", "/src/a")) == alpha
    assert _ids(app._project_by_path(conn, scope, 1, "laptop", "/src/b")) == beta
    assert app._project_by_path(conn, scope, 1, "laptop", "/src/never") is None
    assert app._project_by_path(conn, scope, 2, "laptop", "/src/a") is None


@pytest.mark.parametrize("scope, alpha, beta", ONE_PROJECT)
def test_a_project_outside_the_scope_does_not_exist(conn, scope, alpha, beta):
    assert app._project_exists(conn, scope, 1) is bool(alpha)
    assert app._project_exists(conn, scope, 2) is bool(beta)
    assert app._project_exists(conn, scope, UNUSED) is False


# --------------------------------------------------------------------------- #
# The read models of the web UI                                                #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("scope, alpha, beta", ONE_PROJECT)
def test_a_page_finds_its_project_only_in_scope(conn, scope, alpha, beta):
    assert _ids(ui_queries.project(conn, scope, 1)) == alpha
    assert _ids(ui_queries.project(conn, scope, 2)) == beta
    assert ui_queries.project(conn, scope, UNUSED) is None


# The name, then how many entries, current items, replaced items and signals.
ROW_ALPHA, ROW_BETA = ("alpha", 2, 1, 1, 0), ("beta", 2, 1, 1, 1)


@pytest.mark.parametrize("scope, rows", [
    (ALPHA, [ROW_ALPHA]), (BETA, [ROW_BETA]), (NOTHING, []),
    (access.only({UNUSED}), []), (EVERYTHING, [ROW_BETA, ROW_ALPHA]),
])
def test_the_overview_lists_only_the_projects_in_scope(conn, scope, rows):
    assert [tuple(row[key] for key in ("name", "entries", "current", "replaced", "signals"))
            for row in ui_queries.overview(conn, scope)] == rows


@pytest.mark.parametrize("scope, ever, lately", [
    (ALPHA, (1, 0, 1, 0), (0, 0, 0, 0)), (BETA, (1, 2, 3, 1), (0, 1, 1, 0)),
    (NOTHING, (0, 0, 0, 0), (0, 0, 0, 0)), (EVERYTHING, (2, 2, 4, 1), (0, 1, 1, 0)),
])
def test_the_totals_of_a_page_count_only_the_projects_in_scope(conn, scope, ever, lately):
    """The corpus is older than 30 days; one recall and one feedback of beta are of now."""
    conn.executescript("""
        INSERT INTO recall_events (user_id, project_id, source, query, result_count, created_at)
        VALUES (2, 2, 'cli', NULL, 2, strftime('%Y-%m-%dT%H:%M:%SZ', 'now'));
        INSERT INTO recall_feedback (user_id, project_id, item_id, verdict, note,
                                     feedback_hash, created_at)
        VALUES (2, 2, 41, 'useful', 'n', 'f5', strftime('%Y-%m-%dT%H:%M:%SZ', 'now'));""")

    def totals(stats):
        return (stats["recalls"]["skill"], stats["recalls"]["cli"],
                stats["feedback"]["useful"], stats["feedback"]["stale"])

    assert totals(ui_queries.usage(conn, scope, "all")) == ever
    assert totals(ui_queries.usage(conn, scope, "30d")) == lately
    assert totals(ui_queries.usage(conn, scope, "7d")) == lately
    assert totals(ui_queries.pulse(conn, scope)) == lately


NO_FILTER = {"item_type": None, "author": None, "q": None, "show_replaced": False}


@pytest.mark.parametrize("scope, alpha, beta", ONE_PROJECT)
@pytest.mark.parametrize("filters", [
    {}, {"item_type": "fact"}, {"q": "deadline"}, {"show_replaced": True},
], ids=["none", "type", "q", "show_replaced"])
def test_the_current_items_are_only_of_a_project_in_scope(conn, scope, alpha, beta, filters):
    def view(project_id):
        return ui_queries.current_view(conn, scope, project_id, **{**NO_FILTER, **filters})

    replaced = "show_replaced" in filters
    for project_id, found, author, shown in [
            (1, alpha, "dev1", ["1.1", "2.1"] if replaced else ["2.1"]),
            (2, beta, "dev2", ["3.1", "4.1"] if replaced else ["4.1"])]:
        served = view(project_id)
        if found:
            assert [item["id"] for group in served["groups"] for item in group["items"]] == shown
            assert served["authors"] == [author]
        else:
            assert served == view(UNUSED) == {
                "groups": [], "digest": None, "unitemized": [], "authors": []}


@pytest.mark.parametrize("scope, alpha, beta", ONE_PROJECT)
def test_the_timeline_is_only_of_a_project_in_scope(conn, scope, alpha, beta, monkeypatch):
    monkeypatch.setattr(ui_queries, "TIMELINE_PAGE", 1)

    def view(project_id, **filters):
        return ui_queries.timeline(conn, scope, project_id,
                                   **{"author": None, "since": None, "before": None, **filters})

    for project_id, found, newest, author in [(1, alpha, 2, "dev1"), (2, beta, 4, "dev2")]:
        served = view(project_id)
        if found:
            assert [entry["id"] for entry in served["entries"]] == [newest]
            assert (served["older"], served["authors"]) == (newest, [author])
            assert [entry["id"] for entry in view(project_id, before=newest)["entries"]] == [
                newest - 1]
        else:
            assert served == view(UNUSED) == {"entries": [], "older": None, "authors": []}


@pytest.mark.parametrize("scope, alpha, beta", ONE_PROJECT)
def test_the_curation_tab_is_only_of_a_project_in_scope(conn, scope, alpha, beta):
    for project_id, found, signals, links in [(1, alpha, [], [1]), (2, beta, ["4.1"], [2])]:
        served = ui_queries.curation(conn, scope, project_id)
        if found:
            assert [item["id"] for item in served["signals"]] == signals
            assert [link["id"] for link in served["history"]] == links
        else:
            assert served == ui_queries.curation(conn, scope, UNUSED) == {
                "signals": [], "uncurated": [], "history": []}


@pytest.mark.parametrize("scope, alpha, beta", ONE_PROJECT)
def test_an_entry_or_an_item_is_shown_only_in_scope(conn, scope, alpha, beta):
    for entry_id, found, name, verdicts in [(1, alpha, "alpha", ["useful"]),
                                            (3, beta, "beta", ["useful", "useful"])]:
        entry = ui_queries.entry_detail(conn, scope, entry_id)
        item = ui_queries.item_detail(conn, scope, entry_id, 1)
        if found:
            assert (entry["id"], entry["project"]["name"]) == (entry_id, name)
            assert (item["id"], item["project"]["name"]) == (f"{entry_id}.1", name)
            assert [row["verdict"] for row in item["feedback"]] == verdicts
        else:
            assert entry is None and item is None
    assert ui_queries.entry_detail(conn, scope, UNUSED) is None
    assert ui_queries.item_detail(conn, scope, UNUSED, 1) is None


# --------------------------------------------------------------------------- #
# Entries: the ends of a link, and the action a new one needs                  #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("scope, across", [
    (ALPHA, {1: 1}), (BETA, {3: 2}), (NOTHING, {}), (EVERYTHING, {1: 1, 3: 2}),
])
def test_the_ends_of_a_link_are_looked_up_only_in_scope(conn, scope, across):
    assert app._projects_of_entries(conn, scope, 3, 1) == across
    assert app._projects_of_entries(conn, scope, UNUSED, UNUSED + 1) == {}


@pytest.mark.parametrize("content_md, action", [
    ("---\ntype: digest\n---\n\n# State\n", "curate"),
    ("---\ntype: session\n---\n\n# Work\n", "write"),
    ("type: digest", "write"), ("", "write"),
])
def test_a_digest_is_curation_and_any_other_entry_a_write(content_md, action):
    assert app._entry_action(content_md) == action
