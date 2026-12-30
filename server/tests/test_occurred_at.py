"""`entries.occurred_at` — when the session an entry covers happened (DESIGN §6.1, §6.2).

`created_at` says when the entry ARRIVED. `occurred_at` is the optional time of the last
transcript message it covers, stated by the client and bounded by the server's clock.
Everything is asserted through the HTTP routes; every expected value is a literal, except
the cap, whose oracle is the `created_at` the same listing serves.
"""
import pytest

REMOTE = "github.com/org/b"


@pytest.fixture
def dev(client, user_factory):
    user = user_factory("dev1")
    resp = client.post("/api/projects", headers=user["auth"],
                       json={"remote_url": "git@github.com:org/b.git"})
    assert resp.status_code == 201, resp.text
    return {"auth": user["auth"], "pid": resp.json()["id"]}


def _post(client, dev, sid="s1", **over):
    return client.post("/api/entries", headers=dev["auth"], json={
        "project_remote": REMOTE, "session_id": sid, "covered_from": "uuid-a",
        "covered_to": "uuid-b", "content_md": f"## Context\nvacuum notes of {sid}",
        "content_hash": f"h-{sid}", "model": "sonnet", "prompt_version": "v4", **over})


def _entries(client, dev, **params) -> list[dict]:
    resp = client.get(f"/api/projects/{dev['pid']}/entries", headers=dev["auth"],
                      params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()["entries"]


def test_an_entry_is_listed_with_the_time_its_session_ended(client, dev):
    assert _post(client, dev, occurred_at="2026-07-24T12:20:15Z").status_code == 201

    [listed] = _entries(client, dev)
    assert listed["occurred_at"] == "2026-07-24T12:20:15Z"
    assert listed["created_at"] > "2026-07-24T12:20:15Z"      # arrival, still its own fact


def test_a_search_hit_carries_it_too(client, dev):
    _post(client, dev, occurred_at="2026-07-24T12:20:15Z")

    [strict] = _entries(client, dev, q="vacuum")
    [loose] = _entries(client, dev, q="vacuum nowhere", fallback="any_term")
    assert strict["occurred_at"] == loose["occurred_at"] == "2026-07-24T12:20:15Z"
    assert loose["match_mode"] == "any_term"


@pytest.mark.parametrize("sent, stored", [
    ("2026-07-24T12:20:15.639Z", "2026-07-24T12:20:15Z"),
    ("2026-07-24T12:20:15.999999Z", "2026-07-24T12:20:15Z"),
    ("2026-07-24T12:20:15+00:00", "2026-07-24T12:20:15Z"),
])
def test_it_is_stored_in_the_form_of_created_at(client, dev, sent, stored):
    """One spelling, second precision: the two columns compare as text."""
    assert _post(client, dev, occurred_at=sent).status_code == 201
    assert _entries(client, dev)[0]["occurred_at"] == stored


def test_a_time_later_than_the_servers_clock_is_stored_as_created_at(client, dev):
    assert _post(client, dev, occurred_at="2999-01-01T00:00:00Z").status_code == 201

    [listed] = _entries(client, dev)
    assert listed["occurred_at"] == listed["created_at"]


@pytest.mark.parametrize("bad", [
    "yesterday", "", " ", "2026-07-24", "2026-07-24T12:20:15",        # no zone
    "2026-07-24T14:20:15+02:00",                                      # a zone, not UTC
    "2026-13-01T00:00:00Z", "2026-02-30T00:00:00Z", "2026-07-24T25:00:00Z",
    "2026-07-24T12:20:61Z", "2026-07-24T12:20:15.Z", "2026-07-24T12:20:15z",
    "0000-01-01T00:00:00Z", "2026-07-24 12:20:15Z", "2026-07-24T12:20:15Z\n",
    "２０２６-07-24T12:20:15Z",                                         # non-ASCII digits
    1753359615, True, ["2026-07-24T12:20:15Z"],
])
def test_anything_but_a_utc_timestamp_is_422_and_stores_nothing(client, dev, bad):
    resp = _post(client, dev, occurred_at=bad)
    assert resp.status_code == 422, resp.text
    assert resp.json()["error"] == "validation_error"
    assert _entries(client, dev) == []


def test_the_refused_value_is_not_echoed(client, dev):
    resp = _post(client, dev, occurred_at="<script>noon</script>")
    assert resp.status_code == 422 and "<script>" not in resp.text


@pytest.mark.parametrize("extra", [{}, {"occurred_at": None}], ids=["absent", "null"])
def test_a_client_that_does_not_send_it_gets_the_entry_it_always_got(client, dev, extra):
    """An entry whose time is unknown is served with the keys it had before the field."""
    assert _post(client, dev, **extra).status_code == 201

    [listed] = _entries(client, dev)
    assert set(listed) == {"id", "author", "session_id", "created_at", "covered_from",
                           "covered_to", "content_md", "links_in", "links_out", "status"}


def test_it_is_no_part_of_the_entrys_identity(client, dev):
    """I6: the same delta posted twice is a duplicate, whatever time each POST states,
    and the first statement stands."""
    assert _post(client, dev, occurred_at="2026-07-24T12:20:15Z").status_code == 201

    for again in ({"occurred_at": "2026-07-20T00:00:00Z"}, {}):
        resp = _post(client, dev, **again)
        assert (resp.status_code, resp.json()["error"]) == (409, "duplicate_entry")
    assert [e["occurred_at"] for e in _entries(client, dev)] == ["2026-07-24T12:20:15Z"]


def test_the_listing_order_stays_the_order_of_arrival(client, dev):
    """A late entry about an earlier session is still the newest entry."""
    _post(client, dev, sid="recent", occurred_at="2026-07-24T12:00:00Z")
    _post(client, dev, sid="late", occurred_at="2026-07-01T12:00:00Z")

    assert [e["session_id"] for e in _entries(client, dev)] == ["late", "recent"]
