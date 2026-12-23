"""D25 — every route of the application, with what it touches.

The table is written by hand on purpose. A new route fails the first test until someone
decides its class, and a row whose route is gone fails it too:

- `public`: answered without a credential;
- `account`: a signed-in user, and nothing of any project;
- `project:<action>`: an `/api` route that touches project data within the scope of its
  user for that action of `server/access.py`. `test_hidden_project_http.py` takes these rows
  from here and asks each route about a project outside the scope;
- `page`: a page of the web UI that shows project data. It asks for no scope.
"""
import ast
import inspect
import textwrap

import pytest
from fastapi import APIRouter, FastAPI

from server import access
from server import app as app_module
from server import ui_pages

ROUTES = {
    # FastAPI's own pages: the shape of the API.
    ("GET", "/docs"): "account",
    ("GET", "/docs/oauth2-redirect"): "account",
    ("GET", "/openapi.json"): "account",
    ("GET", "/redoc"): "account",
    # The API.
    ("GET", "/api/health"): "public",
    ("POST", "/api/enroll"): "public",
    ("POST", "/api/device-tokens/renew"): "account",
    ("POST", "/api/ui-login"): "account",
    ("GET", "/api/me"): "account",
    ("GET", "/api/projects"): "project:see",
    ("POST", "/api/projects"): "project:see",       # the conflict names a project
    ("POST", "/api/entries"): "project:write",      # `curate` when the entry is a digest
    ("GET", "/api/entries/{entry_id}/extract"): "project:read_extract",
    ("POST", "/api/links"): "project:curate",
    ("POST", "/api/item-links"): "project:curate",
    ("POST", "/api/item-links/{link_id}/revoke"): "project:curate",
    ("POST", "/api/feedback"): "project:write",
    ("GET", "/api/stats"): "project:read",
    ("GET", "/api/projects/{project_id}/items"): "project:read",
    ("GET", "/api/projects/{project_id}/entries"): "project:read",
    # The web UI.
    ("GET", "/ui/login"): "public",
    ("GET", "/ui/join"): "public",
    ("POST", "/ui/session"): "public",
    ("GET", "/ui/static/login.js"): "public",
    ("GET", "/ui/static/favicon.svg"): "public",
    ("GET", "/ui/static/ui.css"): "public",
    ("GET", "/ui/"): "page",
    ("GET", "/ui/projects/{project_id:int}"): "page",
    ("GET", "/ui/items/{entry_id:int}.{ordinal:int}"): "page",
    ("GET", "/ui/entries/{entry_id:int}"): "page",
    ("GET", "/ui/usage"): "page",
    ("POST", "/ui/signout"): "account",
    ("GET", "/ui/machines"): "account",
    ("POST", "/ui/machines/setup-code"): "account",
    ("POST", "/ui/devices/{device_id:int}/revoke"): "account",
    ("POST", "/ui/devices/{device_id:int}/retire"): "account",
    ("GET", "/ui/admin/users"): "account",
    ("POST", "/ui/admin/users/invite"): "account",
    ("POST", "/ui/admin/users/{user_id:int}/deactivate"): "account",
    ("POST", "/ui/admin/users/{user_id:int}/role"): "account",
}


def _opaque(routes) -> list:
    """What `routes` holds that is not a route with methods, so that no row can name what
    it answers: the router of an included router (FastAPI wraps it in one opaque entry),
    or the entry itself (a mounted application)."""
    return [getattr(route, "original_router", route) for route in routes
            if not hasattr(route, "methods")]


def _routes() -> dict[tuple[str, str], object]:
    """{(method, path): route} of the application and of the one router it includes, `HEAD`
    left out where it only accompanies a `GET`."""
    found = {}
    for route in [*app_module.app.routes, *ui_pages.router.routes]:
        for method in getattr(route, "methods", set()):
            if method != "HEAD" or "GET" not in route.methods:
                found[method, route.path] = route
    return found


def test_every_included_router_is_one_the_table_is_checked_against():
    assert _opaque(app_module.app.routes) == [ui_pages.router], (
        "the application includes a router that `_routes` does not walk: its routes have no "
        "class, and no other test here sees them")
    assert _opaque(ui_pages.router.routes) == [], "as above, inside the web UI's router"


def test_a_second_router_and_a_mounted_application_are_seen():
    app, second = FastAPI(), APIRouter()
    second.add_api_route("/api/leak", lambda: "every entry")
    app.include_router(ui_pages.router)
    app.include_router(second)
    app.mount("/mounted", FastAPI())
    assert _opaque(app.routes) == [ui_pages.router, second, app.routes[-1]]


def test_the_table_lists_exactly_the_routes_of_the_application():
    routes = set(_routes())
    assert routes - set(ROUTES) == set(), "routes with no class: add them to ROUTES"
    assert set(ROUTES) - routes == set(), "rows whose route no longer exists"


def test_every_class_is_one_of_the_four():
    assert set(ROUTES.values()) <= {"public", "account", "page"} | {
        f"project:{action}" for action in access.ACTIONS}


def test_a_scope_is_claimed_for_api_routes_and_never_for_a_page():
    for (_, path), kind in ROUTES.items():
        if kind.startswith("project:"):
            assert path.startswith("/api/"), f"{path} asks for no scope"
        if kind == "page":
            assert path.startswith("/ui/"), f"{path} is no page: it needs a scope"


def test_the_public_rows_are_exactly_the_paths_that_need_no_credential():
    assert {path for (_, path), kind in ROUTES.items() if kind == "public"} == set(
        app_module.PUBLIC_PATHS)


def _actions_asked_for(endpoint) -> list[str]:
    """The action of each `access.scope(conn, request, <action>)` in a handler."""
    asked = []
    for node in ast.walk(ast.parse(textwrap.dedent(inspect.getsource(endpoint)))):
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "access.scope":
            action = ast.unparse(node.args[2])
            # The one action that depends on the body; its two answers are pinned in
            # test_project_scope.py.
            asked.append("write" if action == "_entry_action(payload.content_md)"
                         else getattr(access, action.removeprefix("access.")))
    return asked


@pytest.mark.parametrize("method, path", [key for key in ROUTES if key[1].startswith("/api/")])
def test_an_api_route_asks_for_the_scope_its_row_says(method, path):
    kind = ROUTES[method, path]
    expected = [kind.removeprefix("project:")] if kind.startswith("project:") else []
    assert _actions_asked_for(_routes()[method, path].endpoint) == expected
