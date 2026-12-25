"""How text is stored on PostgreSQL (`pg_text`), on a real PostgreSQL 17.

The stored form is read back with a connection of the plain driver, which knows nothing of
the format, and compared with literals. Order, equality and ranges are compared with SQLite
and with Python, which hold the characters themselves.
"""
import itertools
import random
import sqlite3

import psycopg
import pytest
from psycopg import sql

from server import pg_text, storage
from server.tests.pg_support import postgres

ALPHABET = ("\x00", "\x01", "\x02", "a", "é", "\U0010ffff")
STRINGS = ["".join(some) for size in range(5) for some in itertools.product(ALPHABET, repeat=size)]
# Each text and the characters PostgreSQL holds for it.
STORED = [
    ("", ""),
    ("plain, ¿qué? \U0001f9f5 \\x00 \\", "plain, ¿qué? \U0001f9f5 \\x00 \\"),
    ("\x00", "\x01\x01"),
    ("\x01", "\x01\x02"),
    ("\x02", "\x02"),
    ("a\x00b\x01c\x02", "a\x01\x01b\x01\x02c\x02"),
    # What the stored form of another text looks like is a text like any other.
    ("\x01\x01", "\x01\x02\x01\x02"),
    ("\x01\x02", "\x01\x02\x02"),
    ("\x00\x02", "\x01\x01\x02"),
]


@pytest.fixture(scope="module")
def url():
    with postgres() as found:
        yield found


@pytest.fixture
def plain(url):
    """The driver as it comes, and an empty table ``t``."""
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("DROP TABLE IF EXISTS t")
        conn.execute('CREATE TABLE t (id bigint PRIMARY KEY, v text COLLATE "C" NOT NULL)')
        yield conn


@pytest.fixture
def conn(plain, url):
    """A connection as the server opens it, allowed to write without the writer lock."""
    opened = storage.open_postgres(storage.PostgreSQL(url)).raw
    opened.execute("SET default_transaction_read_only = off")
    yield opened
    opened.close()


@pytest.fixture
def filled(conn):
    with conn.cursor() as cur:
        cur.executemany("INSERT INTO t VALUES (%s, %s)", list(enumerate(STRINGS)))
    return conn


@pytest.mark.parametrize("text, stored", STORED, ids=[ascii(text) for text, _ in STORED])
def test_a_text_is_stored_in_its_one_form_and_comes_back(conn, plain, text, stored):
    for number, placeholder in enumerate(("%s", "%t", "%b")):
        conn.execute(f"INSERT INTO t VALUES (%s, {placeholder})", (number, text))
    assert plain.execute("SELECT v FROM t").fetchall() == [(stored,)] * 3
    assert conn.execute("SELECT v FROM t").fetchall() == [(text,)] * 3


def test_the_forms_of_different_texts_differ():
    assert len({pg_text.encode(text) for text in STRINGS}) == len(STRINGS) == 1555


@pytest.mark.parametrize("binary", [False, True], ids=["text", "binary"])
def test_every_mix_comes_back_in_both_formats_of_the_driver(filled, binary):
    with filled.cursor(binary=binary) as cur:
        assert cur.execute("SELECT v FROM t ORDER BY id").fetchall() == [(s,) for s in STRINGS]
        cur.execute("SELECT v::varchar, v::bpchar FROM t WHERE id = %s",
                    (STRINGS.index("a\x00\x01\x02"),))
        assert cur.fetchall() == [("a\x00\x01\x02",) * 2]
        read = list(cur.stream("SELECT v FROM t ORDER BY id"))
        assert read == [(s,) for s in STRINGS]


def test_what_is_read_and_written_again_keeps_its_form(conn, plain):
    """No step encodes twice, however often a text goes round."""
    conn.execute("INSERT INTO t VALUES (1, %s)", ("a\x00\x01",))
    for _ in range(3):
        (text,), = conn.execute("SELECT v FROM t").fetchall()
        conn.execute("UPDATE t SET v = %s", (text,))
    assert plain.execute("SELECT v FROM t").fetchall() == [("a\x01\x01\x01\x02",)]


def test_order_equality_and_ranges_are_those_of_sqlite(filled):
    lite = sqlite3.connect(":memory:")
    lite.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT NOT NULL)")
    lite.executemany("INSERT INTO t VALUES (?, ?)", list(enumerate(STRINGS)))

    def both(query, *params):
        found = filled.execute(query.replace("?", "%s"), params).fetchall()
        assert found == lite.execute(query, params).fetchall()
        return found

    assert [STRINGS[n] for n, in both("SELECT id FROM t ORDER BY v")] == sorted(STRINGS)
    both("SELECT count(DISTINCT v), min(v), max(v) FROM t")
    for text in random.Random(1).sample(STRINGS, 60):
        assert len(both("SELECT id FROM t WHERE v = ?", text)) == 1
        both("SELECT count(*) FROM t WHERE v < ?", text)
        both("SELECT count(*) FROM t WHERE v > ?", text)
        both("SELECT id FROM t WHERE v >= ? AND v < ? ORDER BY id", text, text + "\U0010ffff")
        found = filled.execute("SELECT id FROM t WHERE starts_with(v, %s) ORDER BY id", (text,))
        assert [n for n, in found] == [n for n, s in enumerate(STRINGS) if s.startswith(text)]
    lite.close()


@pytest.mark.parametrize("binary", [False, True], ids=["text", "binary"])
def test_arrays(filled, binary):
    odd = ["a\x00b", "", "\x01", 'q"\\,{}\x00', " \x00 ", "NULL", None, "\x01\x02"]
    with filled.cursor(binary=binary) as cur:
        for placeholder in ("%s", "%b"):
            for value in (odd, [odd, odd]):
                cur.execute(f"SELECT {placeholder}::text[]", (value,))
                assert cur.fetchone()[0] == value
        cur.execute("SELECT v FROM t WHERE v = ANY(%s) ORDER BY v",
                    (["\x00", "\x01", "\x00\x01", "absent\x00"],))
        assert cur.fetchall() == [("\x00",), ("\x00\x01",), ("\x01",)]
        assert cur.execute("SELECT array_agg(v ORDER BY id) FROM t").fetchone()[0] == STRINGS


@pytest.mark.parametrize("typed", [False, True], ids=["untyped", "typed"])
@pytest.mark.parametrize("layout", ["", "(FORMAT BINARY)"], ids=["text", "binary"])
def test_copy_by_rows(conn, plain, layout, typed):
    with conn.cursor() as cur:
        with cur.copy(f"COPY t (v, id) FROM STDIN {layout}") as copy:
            if typed or layout:                 # a binary COPY needs to know the integer's size
                copy.set_types(["text", "int8"])
            for number, text in enumerate(STRINGS):
                copy.write_row((text, number))
    assert conn.execute("SELECT v FROM t ORDER BY id").fetchall() == [(s,) for s in STRINGS]
    (stored,), = plain.execute("SELECT v FROM t WHERE id = %s",
                               (STRINGS.index("a\x00\x01"),)).fetchall()
    assert stored == "a\x01\x01\x01\x02"
    with conn.cursor() as cur, cur.copy(
            f"COPY (SELECT v FROM t ORDER BY id) TO STDOUT {layout}") as copy:
        if typed:
            copy.set_types(["text"])
        read = [value for value, in copy.rows()]
    if layout and not typed:
        # The driver gives bytes here, not text: the stored ones, and nobody can take them
        # for a text that was read.
        assert all(isinstance(value, bytes) for value in read)
        assert [pg_text.decode(value.decode()) for value in read] == STRINGS
    else:
        assert read == STRINGS


def test_the_other_cursors_and_literals(conn, plain):
    conn.execute(sql.SQL("INSERT INTO t VALUES (1, {})").format(sql.Literal("a\x00'b")))
    psycopg.ClientCursor(conn).execute("INSERT INTO t VALUES (2, %s)", ("c\x01\x00",))
    with conn.transaction(), conn.cursor(name="server_side") as cur:
        assert cur.execute("SELECT v FROM t ORDER BY id").fetchall() == [
            ("a\x00'b",), ("c\x01\x00",)]
    assert plain.execute("SELECT v FROM t ORDER BY id").fetchall() == [
        ("a\x01\x01'b",), ("c\x01\x02\x01\x01",)]


@pytest.mark.parametrize("binary", [False, True], ids=["text", "binary"])
def test_bytes_and_numbers_are_not_text(conn, binary):
    raw = bytes(range(256)) + b"\x01\x01\x01\x02"
    with conn.cursor(binary=binary) as cur:
        for value in (raw, bytearray(raw), memoryview(raw)):
            stored = cur.execute("SELECT %s::bytea, length(%s::bytea)", (value, value)).fetchone()
            assert (bytes(stored[0]), stored[1]) == (raw, 260)
        assert cur.execute("SELECT %s::bigint, %s::bool, %s::text", (7, True, None)
                           ).fetchone() == (7, True, None)


@pytest.mark.parametrize("stored", ["a\x01", "a\x01b", "\x01\x03", "\x01\x01\x01"])
@pytest.mark.parametrize("binary", [False, True], ids=["text", "binary"])
def test_stored_text_that_is_not_in_the_format_is_an_error_without_the_text(
        conn, plain, stored, binary):
    plain.execute("INSERT INTO t VALUES (1, %s)", ("private" + stored,))
    with conn.cursor(binary=binary) as cur, pytest.raises(storage.Error) as refused:
        cur.execute("SELECT v FROM t").fetchall()
    assert "private" not in str(refused.value) + repr(refused.value)
    assert refused.value.__cause__ is None and refused.value.__suppress_context__


def test_only_the_servers_connections_use_the_format(conn, plain):
    """The driver's own settings, which another library in the process may use, are kept."""
    assert plain.execute("SELECT %s::text", ("\x01",)).fetchone() == ("\x01",)
    with pytest.raises(psycopg.DataError):
        plain.execute("SELECT %s::text", ("\x00",))


def test_a_text_that_is_not_unicode_fails_as_on_sqlite(conn):
    for run in (lambda: conn.execute("SELECT %s::text", ("\ud800",)),
                lambda: sqlite3.connect(":memory:").execute("SELECT ?", ("\ud800",))):
        with pytest.raises(UnicodeEncodeError):
            run()
