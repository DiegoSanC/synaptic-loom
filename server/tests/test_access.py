"""D25 — `server/access.py`: the set of projects a request may touch for one action."""
import ast
import sqlite3
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import SimpleNamespace

import pytest

from server import access

SERVER_DIR = Path(access.__file__).parent
SIGNED_IN = SimpleNamespace(state=SimpleNamespace(user_id=1))


def _selected(scope: access.Scope) -> list[int]:
    """The rows 1, 2 and 3 of a table, as `where` filters them in real SQL."""
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE p (id INTEGER)")
        conn.executemany("INSERT INTO p VALUES (?)", [(1,), (2,), (3,)])
        condition, params = scope.where("p.id")
        return [row[0] for row in conn.execute(
            f"SELECT id FROM p WHERE {condition} ORDER BY id", params)]
    finally:
        conn.close()


@pytest.mark.parametrize("scope, selected", [
    (access.EVERYTHING, [1, 2, 3]),
    (access.only({1}), [1]),
    (access.only([3, 1]), [1, 3]),
    (access.only({2, 99}), [2]),
    (access.only(()), []),
])
def test_where_selects_the_projects_in_scope(scope, selected):
    assert _selected(scope) == selected


def test_where_adds_no_parameter_for_everything_and_one_for_any_number_of_projects():
    assert access.EVERYTHING.where("p.id") == ("1", ())
    for ids in ((), {1}, range(1, 5001)):
        condition, params = access.only(ids).where("p.id")
        assert condition.count("?") == len(params) == 1


def test_membership():
    assert 1 in access.only({1}) and 2 not in access.only({1})
    assert 1 not in access.only(())
    assert 1 in access.EVERYTHING and 999 in access.EVERYTHING


def test_only_an_explicit_everything_is_everything():
    assert access.EVERYTHING.everything is True
    assert access.only(()).everything is False
    assert access.only({1, 2, 3}).everything is False


@pytest.mark.parametrize("project_ids", [None, 1, "12", {"1"}, [None], [True], [1.0]])
def test_only_refuses_what_is_not_a_set_of_project_ids(project_ids):
    with pytest.raises(TypeError):
        access.only(project_ids)


@pytest.mark.parametrize("everything, project_ids", [
    (None, frozenset()), (1, frozenset()), (False, None), (False, {1}),
    (True, frozenset({1})),
])
def test_a_scope_cannot_be_built_from_anything_ambiguous(everything, project_ids):
    with pytest.raises((TypeError, ValueError)):
        access.Scope(everything, project_ids)


def test_a_scope_is_immutable():
    ids = {1}
    scope = access.only(ids)
    ids.add(2)
    assert 2 not in scope
    with pytest.raises(FrozenInstanceError):
        scope.everything = True


# --- `where(column)`: a literal of the calling module, never input --------------- #
@pytest.mark.parametrize("column", [
    "", "1", "p.id OR 1", "p.id) OR (1", "p.id--", "p.id\n", 'p."id"', "a.b.c", "P.ID; DROP",
])
@pytest.mark.parametrize("scope", [access.EVERYTHING, access.only({1})])
def test_where_refuses_what_is_not_a_plain_column_name(scope, column):
    with pytest.raises(ValueError):
        scope.where(column)


def test_every_where_in_the_server_names_its_column_with_a_literal():
    calls = [(path.name, node) for path in sorted(SERVER_DIR.glob("*.py"))
             for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
             if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
             and node.func.attr == "where"]
    assert calls, "no call found: the check below would pass on nothing"
    for name, node in calls:
        [column] = node.args
        assert isinstance(column, ast.Constant) and isinstance(column.value, str), (
            f"{name}:{node.lineno}: the column of `where` must be a string literal")


# --- `scope()`: the one place that produces a scope ------------------------------ #
@pytest.mark.parametrize("action", ["see", "read", "read_extract", "write", "curate"])
def test_a_signed_in_request_may_touch_every_project_for_every_action(action):
    assert access.scope(None, SIGNED_IN, action) is access.EVERYTHING


def test_the_actions_are_a_closed_list():
    assert access.ACTIONS == {"see", "read", "read_extract", "write", "curate"}
    for action in ("administer", "", None):
        with pytest.raises(ValueError):
            access.scope(None, SIGNED_IN, action)


@pytest.mark.parametrize("request_", [
    None, SimpleNamespace(state=SimpleNamespace()),
    SimpleNamespace(state=SimpleNamespace(user_id=None)),
])
def test_a_request_with_no_signed_in_user_has_no_scope(request_):
    with pytest.raises((AttributeError, PermissionError)):
        access.scope(None, request_, access.READ)
