"""A synthetic server that holds the audience contract (docs/qualification/audience.md).

The rules are written here by hand from the contract, not taken from the client: a
protected project accepts an entry only with the current revision, and only when that
client and profile confirmed it.
"""
from __future__ import annotations

import json

from werkzeug.wrappers import Response

REMOTE = "github.com/org/b"
READERS = ["Ana <ana@example.test>", "Bo <bo@example.test>"]


def reply(body, status=200):
    return Response(json.dumps(body), status=status, content_type="application/json")


class AudienceServer:
    def __init__(self, httpserver, *, protected=True, listed=None, revision="rev-1"):
        self.protected = protected
        self.listed = protected if listed is None else listed
        self.revision = revision
        self.readers = list(READERS)
        self.confirmed: set[tuple[str, str, str]] = set()
        self.calls: list[str] = []
        self.asked: list[dict] = []
        self.confirmations: list[dict] = []
        self.posts: list[dict] = []
        self.held: dict[str, dict] = {}
        self.answers: dict[str, list] = {"get": [], "confirm": [], "post": []}
        httpserver.expect_request("/api/projects", method="GET").respond_with_handler(
            self._projects)
        httpserver.expect_request("/api/audience", method="GET").respond_with_handler(
            self._audience)
        httpserver.expect_request("/api/audience/confirm", method="POST"
                                  ).respond_with_handler(self._confirm)
        httpserver.expect_request("/api/entries", method="POST").respond_with_handler(
            self._entry)

    def confirm(self, client="claude", profile="default"):
        self.confirmed.add((client, profile, self.revision))

    def _scripted(self, kind):
        """The next scripted answer: a status, a callable that changes the world, or none."""
        step = self.answers[kind].pop(0) if self.answers[kind] else None
        if callable(step):
            step()
            step = None
        return step

    def _projects(self, request):
        self.calls.append("projects")
        project = {"id": 1, "canonical_remote": REMOTE, "name": "b",
                   "created_by": "dev2", "created_at": "2026-07-01T00:00:00Z"}
        if self.listed:
            project["audience_protected"] = True
        return reply({"projects": [project]})

    def _audience(self, request):
        self.calls.append("audience")
        self.asked.append(request.args.to_dict())
        step = self._scripted("get")
        if isinstance(step, int):
            return reply({"error": "synthetic"}, step)
        if step is not None:
            return reply(step)
        if not self.protected:
            return reply({"protected": False})
        who = (request.args["client"], request.args["profile"], self.revision)
        return reply({"protected": True, "readers": self.readers,
                      "revision": self.revision, "confirmed": who in self.confirmed})

    def _confirm(self, request):
        self.calls.append("confirm")
        body = request.get_json()
        self.confirmations.append(body)
        step = self._scripted("confirm")
        if isinstance(step, int):
            return reply({"error": "synthetic"}, step)
        if step is not None:
            return reply(step)
        if not self.protected or body["revision"] != self.revision:
            return reply({"error": "audience_confirmation_required"}, 412)
        self.confirmed.add((body["client"], body["profile"], body["revision"]))
        return reply({"confirmed": True})

    def _entry(self, request):
        self.calls.append("entry")
        body = request.get_json()
        self.posts.append(body)
        step = self._scripted("post")
        if isinstance(step, int):
            return reply({"error": "synthetic"}, step)
        if self.protected:
            given = body.get("audience") or {}
            who = (given.get("client"), given.get("profile"), given.get("revision"))
            if given.get("revision") != self.revision or who not in self.confirmed:
                return reply({"error": "audience_confirmation_required"}, 412)
        if body["content_hash"] in self.held:
            return reply({"error": "duplicate_entry"}, 409)
        self.held[body["content_hash"]] = body
        return reply({"id": len(self.held)}, 201)
