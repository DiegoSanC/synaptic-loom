"""How Loom's text is stored in PostgreSQL, whose text types cannot hold U+0000.

======================  ====================
in Python               in PostgreSQL
======================  ====================
U+0000                  U+0001 U+0001
U+0001                  U+0001 U+0002
any other character     the same character
======================  ====================

Every text has one stored form, and no two share it. The stored forms sort, compare and
start with one another exactly as the texts do, by code point (``COLLATE "C"``), so a
comparison, a range or a prefix in SQL needs nothing special. What counts or cuts characters
in SQL (``length``, ``substr``, ``LIKE '_'``) works on the stored form: do that in Python.

:data:`ADAPTERS` holds the driver's own adapters with this form added, and a connection
opened with them (``storage.open_postgres``) converts wherever the driver converts a ``str``:
parameters, results, arrays, ``COPY`` by rows, literals. No other code may convert, or a text
would be stored twice converted. Two things do not pass through an adapter, so the server
uses neither for text: blocks of ``COPY`` data written or read as they are, and a binary
``COPY … TO`` without ``set_types``, which gives bytes.

``bytea`` is not text and is stored as it is. So are the names of the catalog.
"""
from __future__ import annotations

import re

import psycopg
from psycopg.adapt import AdaptersMap
from psycopg.types import string

from server import storage

# The version of the form above, which ``loom_schema.text_format`` states. Text in another
# form reads back wrong without any error, so a change of the form needs a new number.
FORMAT = 1

_STORED = {"\x00": "\x01\x01", "\x01": "\x01\x02"}
_TEXT = {pair: char for char, pair in _STORED.items()}
_CHAR = re.compile("[\x00\x01]")
_PAIR = re.compile("\x01.?", re.DOTALL)


class NotInFormat(storage.Error):
    """Stored text that these adapters did not write."""


def encode(text: str) -> str:
    """The stored form of ``text``."""
    if "\x00" not in text and "\x01" not in text:
        return text                          # nearly every text, and much faster
    return _CHAR.sub(lambda found: _STORED[found[0]], text)


def decode(stored: str) -> str:
    """The text whose stored form is ``stored``."""
    if "\x01" not in stored:
        return stored
    try:
        return _PAIR.sub(lambda found: _TEXT[found[0]], stored)
    except KeyError:
        # The error of the lookup holds a piece of the text.
        raise NotInFormat("PostgreSQL holds a text that is not in Loom's text format") from None


def _dumper(base: type) -> type:
    return type(f"Loom{base.__name__}", (base,),
                {"dump": lambda self, text: base.dump(self, encode(text))})


def _loader(base: type) -> type:
    return type(f"Loom{base.__name__}", (base,),
                {"load": lambda self, data: decode(base.load(self, data))})


def _adapters() -> AdaptersMap:
    adapters = AdaptersMap(psycopg.adapters)
    # In the driver's own order: the last one registered is the default.
    for base in (string.StrBinaryDumperVarchar, string.StrBinaryDumper,
                 string.StrDumperVarchar, string.StrDumper, string.StrDumperUnknown):
        adapters.register_dumper(str, _dumper(base))
    text, binary = _loader(string.TextLoader), _loader(string.TextBinaryLoader)
    for name in ("text", "varchar", "bpchar"):
        adapters.register_loader(name, text)
        adapters.register_loader(name, binary)
    # Oid 0: what the driver gives as a string because it does not know the type.
    adapters.register_loader(0, text)
    return adapters


ADAPTERS = _adapters()
