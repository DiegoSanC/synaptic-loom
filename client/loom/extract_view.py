"""What ``loom extract`` prints of one stored extract (D22, DESIGN.md §7).

The client looks for the literal, here, in the text that was redacted before its upload and
that the server returned whole. The server searches nothing: no index reads an extract.

An offset is a zero-based count of code points of the stored text, which is what Python
indexes, so the server's ``chars``, every offset printed here and ``--offset`` agree.
"""
from __future__ import annotations

import re

from loom.config import DEFAULT_LOG_CHAR_BUDGET, MIN_LOG_CHAR_BUDGET

# One consultation costs a context window the same whatever it reads, so the ceiling is the
# budget `loom log` ships with, and the floor is the one its config accepts.
MAX_CHARS = DEFAULT_LOG_CHAR_BUDGET
MIN_CHARS = MIN_LOG_CHAR_BUDGET
# Characters shown on each side of a match: enough to read it, not a page of the session.
MATCH_CONTEXT = 400
# The last line that is ours. Everything after it is text of the extract, which can hold
# anything, a line that looks like one of the notes included. So every note goes above it.
TEXT_RULE = "--- the rest of this output is text of the extract ---"
# The line `processor.cap_extract` puts between the two halves it keeps.
_CUT = re.compile(r"\n\n\[loom: ([0-9]{1,18}) characters omitted here\]\n\n")
# Tool output holds escape codes, and one can clear the notes off a terminal or write over
# them. Each control character but newline and tab is shown as ONE other character, so that
# offsets and lengths stay those of the stored text: C0 and DEL have symbols, C1 has none.
_SHOWN_AS = {**{code: 0x2400 + code for code in range(0x20) if chr(code) not in "\n\t"},
             0x7F: 0x2421, **dict.fromkeys(range(0x80, 0xA0), 0xFFFD)}
CONTROLS_NOTE = "Control characters are shown as symbols (␛ is escape). Each keeps its offset."


def text_of(body: object, entry_id: int) -> str | None:
    """The extract in a ``200`` answer, or ``None`` when the answer is not the one §6.2
    describes for this entry: then no part of it can be trusted to be what was asked for."""
    if not isinstance(body, dict):
        return None
    text, chars = body.get("extract"), body.get("chars")
    if type(body.get("entry_id")) is not int or body["entry_id"] != entry_id:
        return None
    if not isinstance(text, str) or not text or type(chars) is not int or chars != len(text):
        return None
    try:
        text.encode("utf-8")        # a lone surrogate is no character, and cannot be printed
    except UnicodeEncodeError:
        return None
    return text


def _cut_note(text: str) -> list[str]:
    """What the client left out before the upload (D22). Its line stands between two halves
    of one length; the same words anywhere else are a quotation, not a cut."""
    for cut in _CUT.finditer(text):
        if cut.start() == len(text) - cut.end():
            return [f"Cut at capture: {cut[1]} characters are missing at offset "
                    f"{cut.start()}. They were never stored."]
    return []


def render(entry_id: int, text: str, *, framing: str, budget: int, offset: int = 0,
           literal: str | None = None, page_size: int | None = None) -> str:
    """At most ``budget`` characters, the framing and every note included.

    From ``offset`` (which must be inside ``text``), or around the first ``literal`` that
    starts at or after it. ``page_size`` is the ``--max-chars`` the reader gave, if any:
    the command that reads on repeats it.
    """
    total = len(text)
    about = [f"Stored extract of entry {entry_id}: {total} characters.", *_cut_note(text)]
    found = found_end = None
    if literal is not None:
        found = text.find(literal, offset)
        if found < 0:
            after = f" at or after offset {offset}" if offset else ""
            return "\n".join([
                framing, "", *about,
                f"The literal was not found in the stored extract{after}. That does not show "
                "that it was absent from the session: the stored extract can leave text out.",
                ""])
        found_end = found + len(literal)
        about.append(f"Match: offsets {found} to {found_end}, end not included.")
        following = text.find(literal, found_end)
        about.append(f"No match starts at or after offset {found_end}." if following < 0 else
                     f"Next match: offset {following}. Repeat the command with "
                     f"--offset {following}.")

    def page(room: int) -> str:
        if found is None:
            start, end = offset, min(total, offset + room)
        else:
            side = min(MATCH_CONTEXT, max(0, room - (found_end - found)) // 2)
            start, end = max(0, found - side), min(total, found_end + side, found + room)
        notes = [*about, f"Shown: offsets {start} to {end}, end not included. "
                         f"Not shown: {start} characters before, {total - end} after."]
        if end < total:
            size = f" --max-chars {page_size}" if page_size is not None else ""
            notes.append(f"Read on: loom extract {entry_id} --offset {end}{size}")
        shown = text[start:end].translate(_SHOWN_AS)
        if shown != text[start:end]:
            notes.append(CONTROLS_NOTE)
        return "\n".join([framing, "", *notes, TEXT_RULE, shown, ""])

    # The notes name the window and count against the same budget, so their length depends
    # on the window: give back what is over until it fits. MIN_CHARS leaves room for text.
    room = budget
    while len(out := page(room)) > budget:
        room -= len(out) - budget
    return out
