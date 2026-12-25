"""Search on PostgreSQL: the counterpart of the FTS5 indexes of ``search`` and ``items``.

An inverted index in ordinary tables, so it needs no extension and no privilege beyond
creating a table. For each of the two indexed columns (``entries.content_md``,
``entry_items.text_md``) there is

- ``<name>_docs``: one row per indexed text, with its number of tokens;
- ``<name>_terms``: one row per term and text, with every position of the term.

``pg_search_text`` cuts a text into terms, ``pg_search_query`` reads an expression and
decides what matches; this module stores, fetches and ranks. A text is indexed by the
transaction that inserts it (:func:`index_entry`, :func:`index_item`), so the two commit or
roll back together. **Nothing here commits**, and the caller has already checked that the
project (or the item ids) is in the request's scope.

A search term reaches PostgreSQL only as a bound value. The parts of a statement built here
are names and fragments from this file's own constants. A fault of the database is raised as
psycopg raised it: only the parser, which runs before any statement, calls a query malformed.
"""
from __future__ import annotations

import hashlib
import math
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import groupby
from operator import itemgetter

import psycopg
from psycopg.rows import dict_row, tuple_row

from server import pg_search_query, pg_search_text

# What the stored terms depend on. When it differs from what a row was indexed with, the
# index is rebuilt: raise the number with any change to `pg_search_text.terms` or
# `_stored`. The Unicode version is Python's, and says what counts as a letter.
_TOKENIZER = f"2/{unicodedata.unidata_version}"

# A btree key has to fit in 2704 bytes. A longer term is stored as its beginning and a
# digest: no two of them are confused, and a prefix up to this length still finds it. It is
# not below `search.MAX_QUERY_LEN`, so no accepted query has a longer prefix.
_MAX_TERM_CHARS = 512
# Sorts after every character of a term.
_LAST_CHAR = "\U0010ffff"

# What the backfill holds at a time (or one text, when it is larger), and how many items
# an item search answers at a time.
_BACKFILL_TEXTS, _BACKFILL_BYTES = 200, 1 << 20
_ITEM_BATCH = 1000
# Rows of the index read at a time. libpq before 17 can only read them one by one.
_STREAM_ROWS = 1000 if psycopg.capabilities.has_stream_chunked() else 1
# Any fixed number does; it makes two processes that start together take turns.
_ENSURE_LOCK = 0x6C6F6F6D

# bm25() as FTS5 computes it.
_K1, _B = 1.2, 0.75
_MIN_IDF = 1e-6


@dataclass(frozen=True)
class _Index:
    """One indexed column. Every field is SQL text, so these are the only two there are."""
    name: str
    source: str
    column: str

    @property
    def docs(self) -> str:
        return f"{self.name}_docs"

    @property
    def terms(self) -> str:
        return f"{self.name}_terms"


_ENTRIES = _Index("entry_search", "entries", "content_md")
_ITEMS = _Index("item_search", "entry_items", "text_md")


# --------------------------------------------------------------------------- #
# Schema and writes                                                            #
# --------------------------------------------------------------------------- #
def ensure(conn: psycopg.Connection) -> None:
    """Create the search tables and index every text that is not indexed yet, inside the
    caller's transaction (``READ COMMITTED``: it has to see what a start before it did).
    Idempotent, and a complete index is only read. In a read-only transaction this succeeds
    when there is nothing to build, and raises ``ReadOnlySqlTransaction`` when there is.

    A text without its index row is found whatever left it that way (a database from before
    the index, a restore without these tables). An index that lost a table or a row, or that
    another tokenizer built, is emptied and built again: what it holds is derived.
    """
    with conn.cursor(row_factory=tuple_row) as cur:
        # A repair needs the tables for itself. So a start that can repair takes the lock
        # before it reads them, and one that cannot never waits for the lock: whoever waits
        # for the lock holds no table that its owner needs.
        cur.execute("SHOW transaction_read_only")
        read_only = cur.fetchone()[0] == "on"
        if not read_only:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (_ENSURE_LOCK,))
        for index in (_ENTRIES, _ITEMS):
            if _is_complete(cur, index):
                continue
            if read_only:
                raise psycopg.errors.ReadOnlySqlTransaction("the search index is not complete")
            _create(cur, index)
            if not _is_sound(cur, index):
                cur.execute(f"TRUNCATE {index.docs}, {index.terms}")
            _backfill(cur, index)


def _is_complete(cur: psycopg.Cursor, index: _Index) -> bool:
    cur.execute("SELECT to_regclass(%s) IS NOT NULL AND to_regclass(%s) IS NOT NULL",
                (index.docs, index.terms))
    if not cur.fetchone()[0]:
        return False
    cur.execute(f"SELECT NOT EXISTS (SELECT 1 FROM {index.source} s WHERE NOT EXISTS ("
                f"SELECT 1 FROM {index.docs} d WHERE d.doc_id = s.id))")
    return cur.fetchone()[0] and _is_sound(cur, index)


def _is_sound(cur: psycopg.Cursor, index: _Index) -> bool:
    """Does each text in the index have all its rows, from this tokenizer?

    Every token of a text is one position of one of its terms, so a row lost from either
    table leaves a text whose positions do not add up to its tokens. This reads the whole
    index: about 10 ms for each 1,000 entries of 600 words.
    """
    cur.execute(
        f"SELECT NOT EXISTS (SELECT 1 FROM {index.docs} d FULL JOIN ("
        "SELECT doc_id, sum(cardinality(positions)) AS positions "
        f"FROM {index.terms} GROUP BY doc_id) t USING (doc_id) "
        "WHERE d.tokens IS DISTINCT FROM coalesce(t.positions, 0) OR d.tokenizer <> %s)",
        (_TOKENIZER,))
    return cur.fetchone()[0]


def _create(cur: psycopg.Cursor, index: _Index) -> None:
    cur.execute(
        f"CREATE TABLE IF NOT EXISTS {index.docs} ("
        f"doc_id bigint PRIMARY KEY REFERENCES {index.source}(id), "
        "tokens integer NOT NULL, tokenizer text NOT NULL)")
    # COLLATE "C" compares bytes, which is what makes a prefix a range of the key.
    cur.execute(
        f"CREATE TABLE IF NOT EXISTS {index.terms} ("
        'term text COLLATE "C" NOT NULL, doc_id bigint NOT NULL, '
        "positions integer[] NOT NULL, PRIMARY KEY (term, doc_id))")


def _backfill(cur: psycopg.Cursor, index: _Index) -> None:
    cur.execute(f"SELECT s.id, octet_length(s.{index.column}) FROM {index.source} s "
                f"WHERE NOT EXISTS (SELECT 1 FROM {index.docs} d WHERE d.doc_id = s.id) "
                "ORDER BY s.id")
    batch, size = [], 0
    for doc_id, length in cur.fetchall():
        if batch and (len(batch) == _BACKFILL_TEXTS or size + length > _BACKFILL_BYTES):
            _index_stored(cur, index, batch)
            batch, size = [], 0
        batch.append(doc_id)
        size += length
    if batch:
        _index_stored(cur, index, batch)


def _index_stored(cur: psycopg.Cursor, index: _Index, doc_ids: list[int]) -> None:
    cur.execute(f"SELECT id, {index.column} FROM {index.source} WHERE id = ANY(%s)",
                (doc_ids,))
    _write(cur, index, cur.fetchall())


def index_entry(conn: psycopg.Connection, entry_id: int, content_md: str) -> None:
    """Index a new entry, in the transaction that inserted it."""
    with conn.cursor() as cur:
        _write(cur, _ENTRIES, [(entry_id, content_md)])


def index_item(conn: psycopg.Connection, item_id: int, text_md: str) -> None:
    """Index a new item, in the transaction that inserted it."""
    with conn.cursor() as cur:
        _write(cur, _ITEMS, [(item_id, text_md)])


def _write(cur: psycopg.Cursor, index: _Index, texts: list[tuple[int, str]]) -> None:
    docs = []
    with cur.copy(f"COPY {index.terms} (term, doc_id, positions) FROM STDIN") as copy:
        for doc_id, text in texts:
            positions: dict[str, list[int]] = {}
            terms = pg_search_text.terms(text)
            for at, term in enumerate(terms):
                positions.setdefault(_stored(term), []).append(at)
            for term, at in positions.items():
                copy.write_row((term, doc_id, at))
            docs.append((doc_id, len(terms), _TOKENIZER))
    cur.executemany(
        f"INSERT INTO {index.docs} (doc_id, tokens, tokenizer) VALUES (%s, %s, %s)", docs)


def _stored(term: str) -> str:
    if len(term) <= _MAX_TERM_CHARS:
        return term
    # The space keeps it apart from any whole term: no term has one.
    return f"{term[:_MAX_TERM_CHARS]} {hashlib.sha256(term.encode()).hexdigest()}"


# --------------------------------------------------------------------------- #
# Reads                                                                        #
# --------------------------------------------------------------------------- #
def entries(conn: psycopg.Connection, project_id: int, expression: str, *,
            item_type: str | None, since: str | None, limit: int) -> tuple[list[dict], bool]:
    """``(rows, has_more)``: the entries of the project that match, best first, as
    ``search.search_entries`` returns them. ``rank`` is bm25: negative, lowest first.

    The word statistics behind ``rank`` are those of the whole project, whatever the
    filters; the filters apply before the page is cut. Raises ``search.InvalidQuery``.
    """
    query = pg_search_query.parse(expression, _ENTRIES.column)
    passes, params = _filters(item_type, since)
    with conn.cursor(row_factory=tuple_row, binary=True) as cur:
        cur.execute(
            f"SELECT e.id, d.tokens, e.created_at, {passes} "
            f"FROM entries e JOIN {_ENTRIES.docs} d ON d.doc_id = e.id "
            "WHERE e.project_id = %s", (*params, project_id))
        docs = {row[0]: row[1:] for row in cur}
        holding = [0] * len(query.phrases)          # how many texts hold each phrase
        counts: dict[int, list[int]] = {}           # {match: how often each phrase hits}
        for doc, starts in _search(cur, _ENTRIES, query,
                                   "doc_id IN (SELECT id FROM entries WHERE project_id = %s)",
                                   project_id):
            if doc not in docs:
                continue
            for phrase, found in enumerate(starts):
                holding[phrase] += bool(found)
            if docs[doc][2] and (hits := query.hits(starts)):
                counts[doc] = [0] * len(starts)
                for hit in hits:
                    counts[doc][hit.phrase] += 1
        ranks = _bm25(counts, holding, {doc: tokens for doc, (tokens, _, _) in docs.items()})
        order = sorted(ranks, key=lambda doc: (docs[doc][1], doc), reverse=True)  # newest ...
        order.sort(key=ranks.__getitem__)                               # ... among equal ranks
        page = order[:limit]
        rows = _page(conn, page)
        for doc, starts in _search(cur, _ENTRIES, query, "doc_id = ANY(%s)", page):
            if doc in rows:
                rows[doc]["snippet"] = pg_search_text.snippet(rows[doc]["content_md"],
                                                              query.hits(starts))
                rows[doc]["rank"] = ranks[doc]
    return [rows[doc] for doc in page if doc in rows], len(order) > limit


def _page(conn: psycopg.Connection, page: list[int]) -> dict[int, dict]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT e.id, u.name AS author, e.session_id, e.created_at, e.covered_from, "
            "e.covered_to, e.content_md FROM entries e LEFT JOIN users u ON u.id = e.user_id "
            "WHERE e.id = ANY(%s)", (page,))
        return {row["id"]: row for row in cur}


def _filters(item_type: str | None, since: str | None) -> tuple[str, list]:
    """The optional filters as one boolean expression over ``entries e``."""
    clauses, params = ["TRUE"], []
    if item_type is not None:
        clauses.append("EXISTS (SELECT 1 FROM entry_item_types t "
                       "WHERE t.entry_id = e.id AND t.item_type = %s)")
        params.append(item_type)
    if since:
        # Times are text of one form, compared as SQLite compares them: byte by byte.
        clauses.append('e.created_at COLLATE "C" > %s')
        params.append(since)
    return " AND ".join(clauses), params


def items(conn: psycopg.Connection, item_ids: list[int], expression: str) -> dict[int, str]:
    """``{item id: snippet}`` for the items among ``item_ids`` that match. Raises
    ``search.InvalidQuery``."""
    query = pg_search_query.parse(expression, _ITEMS.column)
    snippets: dict[int, str] = {}
    with conn.cursor(row_factory=tuple_row, binary=True) as cur:
        for first in range(0, len(item_ids), _ITEM_BATCH):
            batch = list(item_ids[first:first + _ITEM_BATCH])
            found = {item: hits for item, starts in
                     _search(cur, _ITEMS, query, "doc_id = ANY(%s)", batch)
                     if (hits := query.hits(starts))}
            cur.execute("SELECT id, text_md FROM entry_items WHERE id = ANY(%s)", (list(found),))
            snippets.update((item, pg_search_text.snippet(text, found[item]))
                            for item, text in cur)
    return snippets


def _search(cur: psycopg.Cursor, index: _Index, query: pg_search_query.Query, in_scope: str,
            scope_param) -> Iterator[tuple[int, list[list[int]]]]:
    """``(id, where each phrase of the query starts)`` for every text ``in_scope`` (SQL with
    ``scope_param`` its one parameter) that holds a term of the query.

    PostgreSQL finds and sorts the rows, and they are read as they are used: what this holds
    is one text's positions and one chunk of rows, however much matches.
    """
    whole = {_stored(term.text): term for term in query.terms if not term.prefix}
    prefixes = {term.text: term for term in query.terms if term.prefix}
    lengths = sorted({len(prefix) for prefix in prefixes})
    if not whole and not prefixes:
        return
    wanted = " OR ".join(["term = ANY(%s)", *["term >= %s AND term < %s"] * len(prefixes)])
    ranges = [bound for prefix in prefixes for bound in (prefix, prefix + _LAST_CHAR)]
    rows = cur.stream(
        f"SELECT doc_id, term, positions FROM {index.terms} WHERE {in_scope} AND ({wanted}) "
        "ORDER BY doc_id", (scope_param, list(whole), *ranges), size=_STREAM_ROWS)
    for doc, its_rows in groupby(rows, key=itemgetter(0)):
        positions: dict[pg_search_query.Term, list[int]] = {}
        for _, stored, at in its_rows:
            if stored in whole:
                positions[whole[stored]] = at
            for length in lengths:
                prefix = prefixes.get(stored[:length]) if length <= len(stored) else None
                if prefix is not None:
                    positions.setdefault(prefix, []).extend(at)
        for prefix in prefixes.values():
            positions.get(prefix, []).sort()
        yield doc, query.starts(positions)


def _bm25(counts: dict[int, list[int]], holding: list[int],
          tokens: dict[int, int]) -> dict[int, float]:
    """``{match: rank}``. A phrase in more than half of the texts says next to nothing."""
    if not counts:
        return {}
    average = sum(tokens.values()) / len(tokens)
    idf = [max(math.log((len(tokens) - n + 0.5) / (n + 0.5)), _MIN_IDF) for n in holding]
    ranks = {}
    for doc, its_counts in counts.items():
        length = _K1 * (1 - _B + _B * tokens[doc] / average)
        ranks[doc] = -sum(idf[phrase] * count * (_K1 + 1) / (count + length)
                          for phrase, count in enumerate(its_counts) if count)
    return ranks
