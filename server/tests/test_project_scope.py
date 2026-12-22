"""D25 — every function that queries project data applies the scope it is given.

One database, two projects, written from literals below. Each function is called with
`only({1})`, `only({2})`, `only(())` and `EVERYTHING`, and what it answers for a project
outside the scope is compared with what it answers for an id that was never used.
"""
import zlib

import pytest

from server import access, db, extracts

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
