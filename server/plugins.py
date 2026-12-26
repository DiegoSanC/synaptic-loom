"""Server plugins (D21): installed distributions that add routes to the server.

A plugin declares an entry point in the group `loom.server_plugins` whose object is a
callable `register(app)`. `server.app` calls `load` once, after every core route is
declared. A plugin that cannot be loaded, raises, or declares a method and path the server
already answers stops the server from starting: a half-loaded server, or a plugin route
silently shadowed by an earlier one, is worse than no plugin.

A plugin that keeps its own tables hands `db.extend_schema` a function from `register(app)`
(D26): the plugins are loaded before the database is opened, so `init_db` calls it later.
Those functions belong to the process and not to an app, so once there is one, a second
`load` in the process is refused.
A plugin that decides which projects a user reaches hands `access.use` its policy (D27).
While a policy is in use, `load` refuses to run again: the policy is the process's.
"""
from importlib.metadata import entry_points

from fastapi import FastAPI

from server import access, db

GROUP = "loom.server_plugins"


def _answered(app: FastAPI) -> set[tuple[str, str]]:
    return {(method, route.path)
            for route in app.routes for method in getattr(route, "methods", None) or ()}


def refuse_another_load() -> None:
    """Raise if a plugin loaded in this process keeps state that belongs to the process: a
    schema function (D26) or the access policy (D27). `server.app` calls this before it makes
    anything, so that a second import or a reload changes nothing of the first application."""
    if extended := db.extended_by():
        raise RuntimeError("server plugins were already loaded in this process, and their "
                           f"schema functions cannot be undone ({', '.join(extended)}): "
                           "load them for one app in each process")
    access.refuse_another_load()


def load(app: FastAPI) -> list[str]:
    """Register every installed plugin on `app`, in entry-point-name order; return the names."""
    refuse_another_load()
    names = []
    for entry_point in sorted(entry_points(group=GROUP), key=lambda ep: ep.name):
        try:
            register = entry_point.load()
        except Exception as exc:
            raise RuntimeError(f"server plugin {entry_point.name!r} could not be loaded: "
                               f"{exc}") from exc
        before = _answered(app)
        routes = len(app.routes)
        try:
            with db.registering(entry_point.name):
                register(app)
        except Exception as exc:
            raise RuntimeError(f"server plugin {entry_point.name!r} failed to register: "
                               f"{exc}") from exc
        for route in app.routes[routes:]:
            for method in sorted(getattr(route, "methods", None) or ()):
                if (method, route.path) in before:
                    raise RuntimeError(f"server plugin {entry_point.name!r} declares {method} "
                                       f"{route.path}, which the server already answers")
        names.append(entry_point.name)
    return names
