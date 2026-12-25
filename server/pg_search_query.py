"""The search expression language on PostgreSQL: FTS5's, parsed and answered here.

``parse`` reads the expressions ``search._fts_expression`` lets through — quoted words,
phrases (``a + b``), prefixes (``migrat*``), ``^`` (the first word of the text),
``NEAR(a b, 5)``, AND/OR/NOT, parentheses and the ``column:`` filter — with FTS5's grammar,
so what is a syntax error on SQLite is one here. ``Query.starts`` and ``Query.hits`` answer it
for one text at a time, from the positions of its terms, which ``pg_search`` reads from the
index: a search never holds more than one text's positions.

No message carries any part of the query: a malformed one is ``search.InvalidQuery`` with a
fixed text, and that is all a caller learns.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import NamedTuple, NoReturn

from server import pg_search_text, search

_LEXEME_RE = re.compile(
    r'[ \t\r\n]*(?:(?P<string>"(?:[^"]|"")*")|(?P<word>[A-Za-z0-9_\x1a\x80-\U0010ffff]+)'
    r"|(?P<sign>[-(){}:,+*^])|(?P<end>\Z))")
_OPERATORS = ("AND", "OR", "NOT")
_PRECEDENCE = {"OR": 1, "AND": 2, "NOT": 3}
_DEFAULT_DISTANCE = 10
_MAX_DISTANCE = 1 << 30


class Term(NamedTuple):
    text: str
    prefix: bool


@dataclass(eq=False)
class Phrase:
    """Terms that must follow one another; ``first``: from the first word of the text."""
    terms: list[Term]
    first: bool = False

    def starts(self, positions: dict[Term, list[int]]) -> list[int]:
        """Where the phrase starts in a text whose terms are at ``positions``, ascending."""
        lists = [positions.get(term) for term in self.terms]
        if not all(lists):
            return []
        found = lists[0]
        if len(lists) > 1:
            later = [set(at) for at in lists[1:]]
            found = [start for start in found
                     if all(start + n in at for n, at in enumerate(later, 1))]
        if self.first:
            return [start for start in found[:1] if start == 0]
        return found


class Hit(NamedTuple):
    """One place a phrase matched: ``size`` tokens from ``start``."""
    start: int
    phrase: int
    size: int


@dataclass(eq=False)
class Near:
    """One phrase, or several within ``distance`` tokens of each other."""
    phrases: list[Phrase]
    distance: int = _DEFAULT_DISTANCE
    # Under a filter that leaves out the only column there is: matches nothing.
    excluded: bool = False


@dataclass(eq=False)
class Operation:
    operator: str
    left: Near | Operation
    right: Near | Operation


@dataclass(eq=False)
class Query:
    root: Near | Operation
    phrases: list[Phrase] = field(default_factory=list)

    @property
    def terms(self) -> set[Term]:
        return {term for phrase in self.phrases for term in phrase.terms}

    def starts(self, positions: dict[Term, list[int]]) -> list[list[int]]:
        """Where each of ``phrases`` starts in the text whose terms are at ``positions``."""
        return [phrase.starts(positions) for phrase in self.phrases]

    def hits(self, starts: list[list[int]]) -> list[Hit]:
        """The hits that make that text match; none when it does not."""
        return _hits(self.root, dict(zip(self.phrases, enumerate(starts))))


def parse(expression: str, column: str) -> Query:
    """``expression`` over an index whose one column is ``column``; raises
    ``search.InvalidQuery`` when FTS5 would refuse it."""
    return _Parser(expression, column).parse()


def _refuse() -> NoReturn:
    raise search.InvalidQuery("the search query is not a valid FTS5 expression")


class _Parser:
    """FTS5's grammar (``fts5parse.y``). Operators are resolved with an explicit stack, so
    the depth of the parentheses costs no Python recursion."""

    def __init__(self, expression: str, column: str) -> None:
        self._column = column
        self._phrases: list[Phrase] = []
        self._lexemes = self._read(expression)
        self._at = 0

    @staticmethod
    def _read(expression: str) -> list[tuple[str, str]]:
        """``(kind, text)`` pairs: a sign or an operator is its own kind."""
        lexemes = []
        # FTS5 reads a C string: a NUL ends it, also inside quotes.
        expression, at = expression.split("\0", 1)[0], 0
        while True:
            found = _LEXEME_RE.match(expression, at)
            if found is None:
                _refuse()
            at, kind, text = found.end(), found.lastgroup, found[found.lastgroup]
            if kind == "sign" or (kind == "word" and text in _OPERATORS):
                kind = text
            lexemes.append((kind, text))
            if kind == "end":
                return lexemes

    def _peek(self, ahead: int = 0) -> str:
        return self._lexemes[min(self._at + ahead, len(self._lexemes) - 1)][0]

    def _take(self, *kinds: str) -> str:
        kind, text = self._lexemes[self._at]
        if kind not in kinds:
            _refuse()
        self._at += 1
        return text

    def _skip(self, kind: str) -> bool:
        if self._peek() != kind:
            return False
        self._at += 1
        return True

    def parse(self) -> Query:
        operands: list[Near | Operation] = []
        pending: list[tuple[str, bool]] = []    # operators and "(" with its column filter

        def reduce(precedence: int) -> None:
            while pending and _PRECEDENCE.get(pending[-1][0], 0) >= precedence:
                operator, _ = pending.pop()
                right = operands.pop()
                operands.append(Operation(operator, operands.pop(), right))

        while True:
            # An operand: "(" as often as it comes, or a run of phrases.
            excluded = self._column_filter()
            if self._skip("("):
                pending.append(("(", excluded))
                continue
            operands.append(self._phrase_run(excluded))
            while self._peek() == ")":
                reduce(1)
                if not pending:
                    _refuse()
                self._at += 1
                if pending.pop()[1]:
                    _exclude(operands[-1])
            if self._peek() == "end":
                break
            operator = self._take(*_OPERATORS)
            reduce(_PRECEDENCE[operator])
            pending.append((operator, False))
        reduce(1)
        if pending:
            _refuse()
        return Query(operands[0], self._phrases)

    def _column_filter(self) -> bool:
        """Skip a ``column:`` filter; does it leave out this index's column?"""
        inverted = self._peek() == "-"
        ahead = int(inverted)
        if self._peek(ahead) != "{" and not (
                self._peek(ahead) in ("word", "string") and self._peek(ahead + 1) == ":"):
            if inverted:
                _refuse()
            return False
        self._at += ahead
        if self._skip("{"):
            self._column_name()
            while not self._skip("}"):
                self._column_name()
        else:
            self._column_name()
        self._take(":")
        return inverted

    def _column_name(self) -> None:
        if _unquoted(self._take("word", "string")).lower() != self._column:
            _refuse()

    def _phrase_run(self, excluded: bool) -> Near | Operation:
        """Phrases side by side: all of them are required. One without a word in it (`"-"`)
        asks for nothing there, and matches nothing on its own."""
        run = self._near(excluded)
        while self._peek() in ("word", "string", "^", "-", "{"):
            right = self._near(self._column_filter())
            if isinstance(run, Near) and not run.phrases:
                run = right
            elif right.phrases:
                run = Operation("AND", run, right)
        return run

    def _near(self, excluded: bool) -> Near:
        if self._skip("^"):
            phrase = self._phrase()
            phrase.first = True
            return self._keep([phrase], excluded=excluded)
        if self._peek(1) != "(":
            return self._keep([self._phrase()], excluded=excluded)
        if self._take("word", "string") != "NEAR":
            _refuse()
        self._take("(")
        phrases = [self._phrase()]
        while self._peek() in ("word", "string"):
            phrases.append(self._phrase())
        distance = _DEFAULT_DISTANCE
        if self._skip(","):
            digits = self._take("word", "string")
            if not (digits.isascii() and digits.isdigit()):
                _refuse()
            distance = min(int(digits), _MAX_DISTANCE)
        self._take(")")
        return self._keep(phrases, distance, excluded)

    def _keep(self, phrases: list[Phrase], distance: int = _DEFAULT_DISTANCE,
              excluded: bool = False) -> Near:
        phrases = [phrase for phrase in phrases if phrase.terms]
        self._phrases.extend(phrases)
        return Near(phrases, distance, excluded)

    def _phrase(self) -> Phrase:
        """Strings joined by ``+``; a ``*`` makes the last word so far a prefix."""
        phrase = Phrase([])
        while True:
            text = _unquoted(self._take("word", "string"))
            phrase.terms += [Term(term, False) for term in pg_search_text.terms(text)]
            prefix = self._skip("*")
            if phrase.terms:
                phrase.terms[-1] = phrase.terms[-1]._replace(prefix=prefix)
            if not self._skip("+"):
                return phrase


def _unquoted(text: str) -> str:
    return text[1:-1].replace('""', '"') if text.startswith('"') else text


def _exclude(node: Near | Operation) -> None:
    waiting = [node]
    while waiting:
        node = waiting.pop()
        if isinstance(node, Near):
            node.excluded = True
        else:
            waiting += (node.left, node.right)


# {phrase: (its number, where it starts)}
_Found = dict[Phrase, tuple[int, list[int]]]


def _hits(node: Near | Operation, found: _Found) -> list[Hit]:
    if isinstance(node, Near):
        return [] if node.excluded or not node.phrases else _near_hits(node, found)
    left = _hits(node.left, found)
    if not left and node.operator != "OR":
        return []
    right = _hits(node.right, found)
    if node.operator == "NOT":
        return [] if right else left
    if node.operator == "AND" and not right:
        return []
    return left + right


def _near_hits(near: Near, found: _Found) -> list[Hit]:
    """Alone, a phrase matches wherever it is. Several match where, as in FTS5, each starts
    at most ``its size + distance`` tokens before the one that starts last."""
    phrases = [(*found[phrase], len(phrase.terms)) for phrase in near.phrases]
    if len(phrases) == 1:
        (number, starts, size), = phrases
        return [Hit(start, number, size) for start in starts]
    if not all(starts for _, starts, _ in phrases):
        return []
    hits: set[Hit] = set()
    at = [0] * len(phrases)
    while True:
        last = max(starts[at[n]] for n, (_, starts, _) in enumerate(phrases))
        moved = False
        for n, (_, starts, size) in enumerate(phrases):
            while starts[at[n]] < last - size - near.distance:
                at[n] += 1
                moved = True
                if at[n] == len(starts):
                    return sorted(hits)
        if moved:
            continue
        hits.update(Hit(starts[at[n]], number, size)
                    for n, (number, starts, size) in enumerate(phrases))
        # Next: the phrase whose following start comes first.
        following = [(starts[at[n] + 1], n) for n, (_, starts, _) in enumerate(phrases)
                     if at[n] + 1 < len(starts)]
        if not following:
            return sorted(hits)
        at[min(following)[1]] += 1
