"""The words of a text, as SQLite's ``porter unicode61 remove_diacritics 2`` cuts them.

The PostgreSQL search index holds these terms, and a query is cut the same way, so both
backends answer a query with the same entries (``search.TOKENIZER`` is the SQLite side).
PostgreSQL's own text search is not used for this: its parser reads a path, a version or a
hyphenated word as one token of its own kind, and a ``tsvector`` drops positions past
16383, past 256 per word, and every word over 2 KB.

A token is a run of letters, digits, private-use and unassigned characters; everything else
separates, ``_`` included. Case and the accents of Latin letters fold, then English words are
stemmed. Characters newer than Unicode 6.1, the version of FTS5's tables, can differ from it.
"""
from __future__ import annotations

import re
import sys
import unicodedata
from bisect import bisect_left, bisect_right
from functools import lru_cache

from server import search

# The combining marks unicode61 keeps inside a token (and folds to nothing).
_MARKS = frozenset(
    chr(code) for code in (*range(0x300, 0x305), *range(0x306, 0x30D), 0x30F, 0x311, 0x31B,
                           *range(0x323, 0x329), 0x32D, 0x32E, 0x330, 0x331))


def _char_class(chars) -> str:
    """The inside of a regex ``[...]`` that matches exactly ``chars`` (in code point order)."""
    runs: list[list[int]] = []
    for code in map(ord, chars):
        if runs and code == runs[-1][1] + 1:
            runs[-1][1] = code
        else:
            runs.append([code, code])
    return "".join(f"\\U{first:08x}-\\U{last:08x}" for first, last in runs)


def _is_token_char(char: str) -> bool:
    category = unicodedata.category(char)
    # `Cn`, not assigned yet: FTS5 reads those as letters, and most become letters.
    return category[0] in "LN" or category in ("Co", "Cn")


_TOKEN_CLASS = _char_class(filter(_is_token_char, map(chr, range(sys.maxunicode + 1))))
_TOKEN_RE = re.compile(f"[{_TOKEN_CLASS}][{_TOKEN_CLASS}{_char_class(sorted(_MARKS))}]*")


def _unaccented(char: str) -> str:
    """``char`` without its accents, one after the other. As in FTS5's table, an accent only
    comes off when the letter below it was in Unicode first: `ǡ` stays, `ǟ` is an `a`."""
    while True:
        parts = unicodedata.decomposition(char).split()
        if len(parts) != 2 or parts[0].startswith("<") or int(parts[0], 16) > ord(char):
            return char
        char = chr(int(parts[0], 16))


@lru_cache(maxsize=1 << 12)
def _fold(char: str) -> str:
    """Lower case, and no accent on a Latin letter."""
    if char in _MARKS:
        return ""
    # One letter for one: `ß` stays, instead of the "ss" of a full case folding.
    folded = next((form for form in (char.casefold(), char.lower()) if len(form) == 1), char)
    base = _unaccented(folded)
    return base.lower() if base.isascii() else folded


def spans(text: str) -> list[tuple[int, int]]:
    """Where each token of ``text`` starts and ends."""
    return [match.span() for match in _TOKEN_RE.finditer(text)]


def terms(text: str) -> list[str]:
    """The term of each token of ``text``, in order: position ``n`` is the ``n``-th token."""
    # Only words of a usual length are remembered: a text can hold a word of any size.
    return [_usual_term(token) if len(token) <= _MAX_STEMMED else _term(token)
            for token in _TOKEN_RE.findall(text)]


def _term(token: str) -> str:
    folded = token.lower() if token.isascii() else "".join(map(_fold, token))
    if folded.isascii():
        return _stem(folded)
    if len(folded) > _MAX_STEMMED:
        return folded
    # FTS5 stems the UTF-8 bytes, so a non-ASCII letter counts as several consonants.
    return _stem(folded.encode().decode("latin-1")).encode("latin-1").decode(errors="replace")


_usual_term = lru_cache(maxsize=1 << 14)(_term)


# --------------------------------------------------------------------------- #
# The Porter stemmer, as FTS5 implements it                                    #
# --------------------------------------------------------------------------- #
# A step takes the first suffix that fits, and only then asks whether the stem before it is
# long enough: `(suffix, replacement)`, a longer suffix before one it ends with.
_STEP_2 = (("ational", "ate"), ("tional", "tion"), ("enci", "ence"), ("anci", "ance"),
           ("izer", "ize"), ("logi", "log"), ("bli", "ble"), ("alli", "al"),
           ("entli", "ent"), ("eli", "e"), ("ousli", "ous"), ("ization", "ize"),
           ("ation", "ate"), ("ator", "ate"), ("alism", "al"), ("iveness", "ive"),
           ("fulness", "ful"), ("ousness", "ous"), ("aliti", "al"), ("iviti", "ive"),
           ("biliti", "ble"))
_STEP_3 = (("icate", "ic"), ("ative", ""), ("alize", "al"), ("iciti", "ic"), ("ical", "ic"),
           ("ful", ""), ("ness", ""))
_STEP_4 = tuple((suffix, "") for suffix in (
    "al", "ance", "ence", "er", "ic", "able", "ible", "ant", "ement", "ment", "ent", "ion",
    "ou", "ism", "ate", "iti", "ous", "ive", "ize"))
_MAX_STEMMED = 64    # bytes; FTS5 leaves a longer token as it is


def _shape(stem: str) -> str:
    """``stem`` as ``c``/``v`` letters; a ``y`` after a consonant is a vowel."""
    shape = ""
    for char in stem:
        vowel = char in "aeiou" or (char == "y" and shape[-1:] == "c")
        shape += "v" if vowel else "c"
    return shape


def _measure(stem: str) -> int:
    """How many times a vowel run is followed by a consonant (Porter's *m*)."""
    return _shape(stem).count("vc")


def _has_vowel(stem: str) -> bool:
    return any(char in "aeiou" or (char == "y" and at > 0) for at, char in enumerate(stem))


def _ends_cvc(stem: str) -> bool:
    return stem[-1:] not in ("w", "x", "y") and _shape(stem)[-3:] == "cvc"


def _replace_suffix(word: str, suffixes, more_than: int) -> str:
    for suffix, replacement in suffixes:
        if word.endswith(suffix) and len(word) > len(suffix):
            stem = word[:-len(suffix)]
            if _measure(stem) > more_than and (suffix != "ion" or stem[-1] in "st"):
                return stem + replacement
            return word
    return word


def _stem(word: str) -> str:
    if not 3 <= len(word) <= _MAX_STEMMED:
        return word
    word = _strip_plural(word)
    word = _strip_ed_ing(word)
    if word[-1] == "y" and _has_vowel(word[:-1]):
        word = word[:-1] + "i"
    word = _replace_suffix(word, _STEP_2, 0)
    word = _replace_suffix(word, _STEP_3, 0)
    word = _replace_suffix(word, _STEP_4, 1)
    if word[-1] == "e":
        measure = _measure(word[:-1])
        if measure > 1 or (measure == 1 and not _ends_cvc(word[:-1])):
            word = word[:-1]
    if word.endswith("ll") and _measure(word[:-1]) > 1:
        word = word[:-1]
    return word


def _strip_plural(word: str) -> str:
    if word.endswith("es"):
        long_ending = (len(word) > 4 and word.endswith("sses")) or (
            len(word) > 3 and word.endswith("ies"))
        return word[:-2] if long_ending else word[:-1]
    if word[-1] == "s" and word[-2] != "s":
        return word[:-1]
    return word


def _strip_ed_ing(word: str) -> str:
    if word.endswith("eed") and len(word) > 3:
        return word[:-1] if _measure(word[:-3]) > 0 else word
    for suffix in ("ed", "ing"):
        stem = word[:-len(suffix)]
        if word.endswith(suffix) and _has_vowel(stem):
            break
    else:
        return word
    if len(stem) > 2 and stem.endswith(("at", "bl", "iz")):
        return stem + "e"
    if stem[-1] == stem[-2:-1] and stem[-1] not in "aeioulsz":
        return stem[:-1]
    if _measure(stem) == 1 and _ends_cvc(stem):
        return stem + "e"
    return stem


# --------------------------------------------------------------------------- #
# snippet()                                                                    #
# --------------------------------------------------------------------------- #
def snippet(text: str, hits: list[tuple[int, int, int]]) -> str:
    """The passage of ``text`` that shows the most matched phrases, each match in ``**``.

    ``hits`` are ``(first token, phrase number, tokens)``. The choice is that of FTS5's
    ``snippet()``: a phrase counts 1000 the first time and 1 after that, and a passage that
    opens a sentence is preferred. The text itself is never changed, only marked and cut.
    """
    hits = sorted(hits)
    at = spans(text)
    start = _best_passage(text, at, hits)
    last = min(start + search._SNIPPET_TOKENS, len(at)) - 1

    copied = at[start][0] if start else 0
    out = [search._SNIPPET_ELLIPSIS] if start else []
    for first, end in _merged(hits):
        if start <= first <= last:
            opens, closes = at[first][0], at[min(end, last)][1]
            out += (text[copied:opens], search._SNIPPET_OPEN, text[opens:closes],
                    search._SNIPPET_CLOSE)
            copied = closes
    if last == len(at) - 1:
        out.append(text[copied:])
    else:
        out += (text[copied:at[last][1]], search._SNIPPET_ELLIPSIS)
    return "".join(out)


def _best_passage(text: str, at: list[tuple[int, int]],
                  hits: list[tuple[int, int, int]]) -> int:
    """The token the snippet starts at."""
    width = search._SNIPPET_TOKENS
    if len(at) <= width:
        return 0
    firsts = [first for first, _, _ in hits]
    sentences = [n for n, (opens, _) in enumerate(at) if n == 0 or _opens_sentence(text, opens)]
    best_score = best = 0
    for first in firsts:
        score, inside = _score(hits, firsts, first)
        if score > best_score:
            covered = inside[-1][0] + inside[-1][2] - first
            centred = first - int((width - covered) / 2)
            best_score, best = score, max(0, min(centred, len(at) - width))
        sentence = sentences[bisect_right(sentences, first) - 1]
        if sentence < first:
            score = _score(hits, firsts, sentence)[0] + (100 if sentence else 120)
            if score > best_score:
                best_score, best = score, sentence
    return best


def _score(hits, firsts: list[int], start: int) -> tuple[int, list[tuple[int, int, int]]]:
    inside = hits[bisect_left(firsts, start):bisect_left(firsts, start + search._SNIPPET_TOKENS)]
    distinct = len({phrase for _, phrase, _ in inside})
    return 999 * distinct + len(inside), inside


def _opens_sentence(text: str, opens: int) -> bool:
    """Does white space, and a ``.`` or a ``:`` before it, come right before ``opens``?"""
    before = opens - 1
    while before >= 0 and text[before] in " \t\r\n":
        before -= 1
    return 0 <= before < opens - 1 and text[before] in ".:"


def _merged(hits: list[tuple[int, int, int]]) -> list[tuple[int, int]]:
    """``(first token, last token)`` of each run of overlapping hits."""
    runs: list[tuple[int, int]] = []
    for first, _, size in hits:
        end = first + size - 1
        if runs and first <= runs[-1][1]:
            runs[-1] = (runs[-1][0], max(runs[-1][1], end))
        else:
            runs.append((first, end))
    return runs
