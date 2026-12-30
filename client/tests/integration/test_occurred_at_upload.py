"""`occurred_at`: the entry says when the session it covers ended (DESIGN §4.2, §6.2).

Asserted on the body of `POST /api/entries`, through the real capture pass and a mock
server:

- it is the timestamp of the last transcript message the entry covers, in UTC;
- without a usable timestamp on that message the field is absent, never null, never
  malformed, and never borrowed from an earlier message;
- it changes nothing else: `content_hash` is the one the same delta always had (I6);
- a server from before the field, which ignores it, still gets the entry stored.
"""
from __future__ import annotations

import json
import re

import pytest

from loom import processor

SUMMARY = "## Context\nQueue storage.\n## Decisions\n- **Use WAL** — readers.\n"
# What a server accepts (DESIGN §6.2), written here as its own literal.
ACCEPTED = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", re.ASCII)
ABSENT = object()


def _turn(n: int, timestamp=ABSENT) -> dict:
    turn = {"type": "user" if n % 2 else "assistant", "uuid": f"t-{n}",
            "message": {"role": "user" if n % 2 else "assistant", "content": f"turn {n}"}}
    if timestamp is not ABSENT:
        turn["timestamp"] = timestamp
    return turn


def _write(env, lines: list[dict]) -> None:
    env.transcript.write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")


def _server(env, answer: dict | None = None) -> None:
    env.register_projects()
    env.httpserver.expect_request("/api/entries", method="POST").respond_with_json(
        answer or {"id": 1, "extract_stored": False}, status=201)


def _capture(env, session="sess-when", **config) -> list[str]:
    cfg = env.config(env.make_stub(stdout=SUMMARY), **config)
    env.drop_marker(session)
    return [o.action for o in processor.run_once(cfg).outcomes]


def test_the_entry_carries_the_time_of_the_last_message_it_covers(env):
    _server(env)
    _write(env, [_turn(1, "2026-07-24T12:00:00.100Z"), _turn(2, "2026-07-24T12:20:15.639Z"),
                 # Not a message: Claude Code goes on writing metadata after the last turn.
                 {"type": "system", "uuid": "m-1", "timestamp": "2026-07-24T18:00:00.000Z"}])

    assert _capture(env) == ["posted"]
    [posted] = env.posted_entries()
    assert posted["covered_to"] == "t-2"
    assert posted["occurred_at"] == "2026-07-24T12:20:15Z"


def test_a_resumed_session_states_the_time_of_each_part(env):
    _server(env)
    first = [_turn(1, "2026-07-24T12:00:00Z"), _turn(2, "2026-07-24T12:20:15Z")]
    _write(env, first)
    _capture(env)
    _write(env, first + [_turn(3, "2026-07-26T09:00:00Z"), _turn(4, "2026-07-26T09:05:00Z")])
    _capture(env)

    assert [e["occurred_at"] for e in env.posted_entries()] == [
        "2026-07-24T12:20:15Z", "2026-07-26T09:05:00Z"]


def test_a_time_with_another_offset_is_sent_in_utc(env):
    _server(env)
    _write(env, [_turn(1, "2026-07-25T01:20:15+02:00")])

    _capture(env)
    assert env.posted_entries()[0]["occurred_at"] == "2026-07-24T23:20:15Z"


@pytest.mark.parametrize("last", [
    ABSENT, None, "", "yesterday", "2026-07-24T12:20:15", "2026-13-01T00:00:00Z",
    1753359615, {"at": "2026-07-24T12:20:15Z"},
    "0001-01-01T00:00:00+05:00",          # an instant before year 1 once it is in UTC
    "9999-12-31T23:59:59-05:00",          # and one after year 9999
])
def test_a_time_the_transcript_does_not_give_is_left_out(env, last):
    """The earlier turn has a time; it is not the time the entry's last message has."""
    _server(env)
    _write(env, [_turn(1, "2026-07-24T12:00:00Z"), _turn(2, last)])

    assert _capture(env) == ["posted"]
    [posted] = env.posted_entries()
    assert "occurred_at" not in posted


@pytest.mark.parametrize("last", [
    "2026-07-24", "20260724T122015Z", "2026-W30-5T12:20:15Z", "2026-07-24 12:20:15Z",
    "2026-07-24T12:20Z", "2026-07-24T12:20:15,639Z", "2026-07-24T12:20:15.639123456Z",
    "2026-07-24T12:20:15+00:00:30", "0001-01-01T00:00:00Z", "0987-06-05T04:03:02Z",
    "9999-12-31T23:59:59.999999Z", "2026-07-24T12:20:15-23:59", "２０２６-07-24T12:20:15Z",
])
def test_whatever_the_transcript_says_no_malformed_time_is_sent(env, last):
    _server(env)
    _write(env, [_turn(1, last)])

    assert _capture(env) == ["posted"]
    [posted] = env.posted_entries()
    assert "occurred_at" not in posted or ACCEPTED.fullmatch(posted["occurred_at"]), posted


def test_the_time_is_no_part_of_the_content_hash(env):
    _server(env)
    _write(env, [_turn(1, "2026-07-24T12:00:00Z")])
    _capture(env, "sess-dated")
    env.transcript = env.transcript.with_name("undated.jsonl")
    _write(env, [_turn(1)])
    _capture(env, "sess-undated")

    dated, undated = env.posted_entries()
    assert "occurred_at" in dated and "occurred_at" not in undated
    assert dated["content_hash"] == undated["content_hash"]


def test_a_quarantined_entry_keeps_its_time_for_the_hand_upload(env):
    _server(env)
    _write(env, [_turn(1, "2026-07-24T12:20:15Z")])
    leaky = SUMMARY + "- key AKIAABCDEFGHIJKLMNOP\n"
    cfg = env.config(env.make_stub(stdout=leaky))
    env.drop_marker("sess-leaky")

    assert [o.action for o in processor.run_once(cfg).outcomes] == ["quarantined"]
    [record] = (env.home / "quarantine").glob("*.json")
    assert json.loads(record.read_text())["entry"]["occurred_at"] == "2026-07-24T12:20:15Z"


def test_a_server_from_before_the_field_still_stores_the_entry(env):
    """It ignores a field it does not know and answers what it always did."""
    _server(env, answer={"id": 7})
    _write(env, [_turn(1, "2026-07-24T12:20:15Z")])

    assert _capture(env) == ["posted"]
    assert env.pointer()["last_uuid"] == "t-1"
    assert list((env.home / "queue").glob("*.json")) == []
