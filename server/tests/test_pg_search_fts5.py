"""The PostgreSQL search answers as FTS5 does: the SQLite this process runs on is the oracle.

``test_pg_search.py`` states the expected answers by hand; this file widens that to every
word shape and expression below, on both sides of the boundary. Snippets are compared too.
Scores are not: a backend may rank in its own way, as long as the best comes first.
"""
from __future__ import annotations

import sqlite3

import psycopg
import pytest

from server import pg_search, pg_search_text, search
from server.tests.pg_support import postgres
from server.tests.test_pg_search import MALFORMED, TABLES

SUFFIXES = """ational tional enci anci izer logi bli alli entli eli ousli ization ation ator
alism iveness fulness ousness aliti iviti biliti icate ative alize iciti ical ful ness al ance
ence er ic able ible ant ement ment ent sion tion ion ou ism ate iti ous ive ize ed ing eed s
es ies sses y e ll ying yed""".split()
STEMS = """a b by ab tr tro trou hop hopp fail fil controll rat rel sens abil oper add caress
pon agr plaster motor happ sk feu formal electr revival depend ø ñu中 y yy""".split()


def _fts(texts):
    conn = sqlite3.connect(":memory:")
    conn.execute(f"CREATE VIRTUAL TABLE f USING fts5(content_md, tokenize='{search.TOKENIZER}')")
    conn.executemany("INSERT INTO f(rowid, content_md) VALUES (?, ?)", enumerate(texts, 1))
    return conn


def _fts_terms(texts) -> list[list[str]]:
    conn = _fts(texts)
    conn.execute("CREATE VIRTUAL TABLE v USING fts5vocab(f, 'instance')")
    found = [[] for _ in texts]
    for doc, term in conn.execute("SELECT doc, term FROM v ORDER BY doc, offset"):
        found[doc - 1].append(term)
    conn.close()
    return found


def test_words_are_stemmed_as_fts5_stems_them():
    words = [stem + one + two for stem in STEMS for one in SUFFIXES for two in ("", *SUFFIXES)]
    words += ["a" * n + "s" for n in (62, 63, 64, 65)]
    assert [pg_search_text.terms(word) for word in words] == _fts_terms(words)


def test_every_character_up_to_cyrillic_is_cut_and_folded_as_fts5_does():
    # Known difference: a character added after Unicode 6.1, the version of FTS5's tables.
    # Here it is a letter or a sign by its real category.
    newer = {0x37F}
    texts = [f"q{chr(code)}q {chr(code)}" for code in range(1, 0x528) if code not in newer]
    assert [pg_search_text.terms(text) for text in texts] == _fts_terms(texts)


DOCS = [
    "The migration of server/pg_search.py runs in v1.2.3. Retries are bounded.\n\n- [fact] "
    "**Migrations run once** at startup: the server waits for the lock, then retries twice.",
    "alpha beta gamma. Alpha gamma beta: alpha-beta_gamma alpha",
    "Café, naïve and Straße in Zürich — résumé of the session",
    "to be or not to be", "beta", "alpha " * 40 + "beta. Gamma follows alpha beta at the end",
    "one two three four five six seven eight nine ten eleven twelve thirteen alpha. Then "
    "comes beta with one more run of gamma, the retry and migrating servers near the end",
    "running the runner ran near a lock\n\nnear NEAR AND OR", "—", "10.0.0.1 --flag=x",
]
EXPRESSIONS = [
    "alpha", "alpha beta", '"alpha beta"', "alpha + beta + gamma", "alpha OR beta",
    "migrat* lock", '"the ser" *', "a*", "^alpha", "^alpha + beta", "^the*", "NEAR(alpha beta)",
    "NEAR(alpha beta, 0)", "NEAR(alpha gamma beta, 1)", 'NEAR("alpha beta" gamma, 3)',
    "NEAR(one gamma, 20)", "NEAR(alpha* be*, 2)", "alpha AND beta AND gamma",
    "(alpha OR retry) AND (gamma OR lock)", "alpha NOT running", "retry NOT café",
    "content_md: alpha gamma", "{content_md} : (alpha OR near)", "- content_md: alpha",
    "alpha OR - content_md: beta", '"—" alpha', '"—" AND alpha', '"—" OR alpha', '"—"',
    "NEAR AND near", "strasse OR straße", "zurich resume", '"10.0.0.1"', '"server/pg_search.py"',
    '"v1.2.3" OR "to be"', "the", "alpha alpha", "alp* + beta", 'alpha + "—" *', "a\0b",
    "near OR alpha beta OR run",
]


@pytest.fixture(scope="module")
def indexed():
    with postgres() as url, psycopg.connect(url) as conn:
        conn.execute(TABLES)
        for n, text in enumerate(DOCS, 1):
            conn.execute(
                "INSERT INTO entries (id, project_id, user_id, session_id, content_md, "
                "content_hash, created_at) VALUES (%s, 1, 1, 's', %s, %s, 'x')", (n, text, n))
        pg_search.ensure(conn)
        conn.commit()
        yield conn


@pytest.mark.parametrize("expression", EXPRESSIONS)
def test_an_expression_answers_as_on_fts5(indexed, expression):
    fts = _fts(DOCS)
    expected = dict(fts.execute(
        "SELECT rowid, snippet(f, 0, '**', '**', '…', 12) FROM f WHERE f MATCH ?",
        (expression,)))
    fts.close()
    rows, _ = pg_search.entries(indexed, 1, expression, item_type=None, since=None, limit=100)
    assert {row["id"]: row["snippet"] for row in rows} == expected
    ranks = [row["rank"] for row in rows]
    assert ranks == sorted(ranks) and all(rank < 0 for rank in ranks)


# FTS5 answers `*reads` with a counter of its own, which is no search: the one exception.
@pytest.mark.parametrize("expression", [q for q in MALFORMED if q != "*reads"])
def test_what_is_malformed_here_is_malformed_on_fts5(expression):
    with pytest.raises(sqlite3.OperationalError) as refused:
        _fts(DOCS).execute("SELECT rowid FROM f WHERE f MATCH ?", (expression,)).fetchall()
    assert refused.value.sqlite_errorcode == sqlite3.SQLITE_ERROR
