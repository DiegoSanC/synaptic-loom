"""D26 — a row of `users` or `projects` is never deleted and its id is never reused.

A plugin's table may reference both, so the promise is the core's to keep. SQLite gives a
new row an id that no row holds, so an id comes back only after its row is gone: what has
to be absent from the server is a statement or a schema rule that removes such a row or
changes its id.

Two checks look for one. The first reads every SQL text in `server/`; a statement whose
table is computed is refused too, because nothing here can tell which table it empties. The
second reads the schema `init_db` builds. Both know the forms their cases below list and no
others: this is a guard against a likely mistake, not an analysis of SQL. For example, SQL
put together over several Python statements, or an upsert that sets the id, is not seen.
"""
import ast
import re
import sqlite3
from pathlib import Path

import pytest

from server import db

SERVER = Path(__file__).resolve().parents[1]
PERMANENT = {"users", "projects"}
COMPUTED = "<computed>"

_NAME = r"""(?:["'`\[]?main["'`\]]?\s*\.\s*)?["'`\[]?(\w+|<computed>|$|[%{])"""
# `$`, `%` and `{` after the keyword: the table name is concatenated or formatted in.
_REMOVES = re.compile(
    rf"(?:\bDELETE\s+FROM|\bREPLACE\s+INTO|\bUPDATE\s+OR\s+REPLACE)\s*{_NAME}", re.I)
_DROPS = re.compile(rf"\bDROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?{_NAME}", re.I)
_RENAMES = re.compile(rf"\bALTER\s+TABLE\s+{_NAME}[\"'`\]]?\s+RENAME\s+TO\b", re.I)
# The id has three more names in SQLite. It is set alone or in a list: `SET (id, name) =`.
_ID = r"""(?<![\w.])["'`\[]?(?:id|rowid|_rowid_|oid)["'`\]]?\s*"""
_SETS_ID = re.compile(rf"\bUPDATE\s+(?:OR\s+\w+\s+)?{_NAME}[^;]*?\bSET\b(?:(?!\bWHERE\b)[^;])*?"
                      rf"(?:{_ID}=|\([^()]*{_ID}(?:,[^()]*)?\)\s*=)", re.I)
_COMMENT = re.compile(r"/\*.*?\*/|--[^\n]*", re.S)
# What holds no rule in a table's definition: a comment, a text or a quoted name. One search
# from the left finds all three, so a quote in a comment or `--` in a text starts nothing.
_NO_RULE = re.compile(rf"""'(?:[^']|'')*'|"(?:[^"]|"")*"|{_COMMENT.pattern}""", re.S)
_REPLACES_ON_CONFLICT = re.compile(r"\bON\s+CONFLICT\s+REPLACE\b", re.I)


def _pieces(node: ast.AST) -> list[ast.AST]:
    """The nodes ``node`` puts together into one string: an f-string, `+`, or `"…".join` of
    a literal list or tuple (the separator comes first). Nothing else is followed."""
    if isinstance(node, ast.JoinedStr):
        return node.values
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return [node.left, node.right]
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
            and node.func.attr == "join" and len(node.args) == 1 \
            and isinstance(node.args[0], (ast.List, ast.Tuple)):
        return [node.func.value, *node.args[0].elts]
    return []


def _folded(node: ast.AST) -> str:
    """The string ``node`` makes, with `<computed>` for each part that is no literal."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    pieces = [_folded(piece) for piece in _pieces(node)]
    if isinstance(node, ast.Call) and pieces:
        return pieces[0].join(pieces[1:])
    return "".join(pieces) or COMPUTED


def _python_texts(source: str) -> list[str]:
    """Every string in ``source``, docstrings included; adjacent literals are one string
    to the parser, and a value put into an f-string reads `<computed>`. A string made of
    pieces is read whole and not piece by piece: `"DELETE FROM "` alone names no table."""
    tree = ast.parse(source)
    parts = {id(piece) for node in ast.walk(tree) for piece in _pieces(node)}
    return [_folded(node) for node in ast.walk(tree) if id(node) not in parts
            and (_pieces(node)
                 or (isinstance(node, ast.Constant) and isinstance(node.value, str)))]


def _readings(text: str) -> set[str]:
    """``text`` as it is, without its comments, and also without what its parentheses hold,
    so that a `WHERE` inside a subquery does not end the search. Each one is read, because
    outside SQL `--` starts no comment."""
    plain = _COMMENT.sub(" ", text)
    flat, before = plain, None
    while flat != before:
        flat, before = re.sub(r"\([^()]*\)", " ", flat), flat
    return {text, plain, flat}


def _removed_from(text: str) -> set[str]:
    """The tables ``text`` removes rows of, or changes the id of."""
    found = set()
    for reading in _readings(text):
        found |= {name.lower() if re.fullmatch(r"\w+", name) else COMPUTED
                  for name in _REMOVES.findall(reading)}
        found |= {name.lower() for pattern in (_DROPS, _RENAMES, _SETS_ID)
                  for name in pattern.findall(reading) if name.lower() in PERMANENT}
    return found


def _removed_by_schema(conn: sqlite3.Connection) -> set[str]:
    """The permanent tables whose rows a rule of the schema can remove: a foreign key of
    their own that cascades, a constraint that replaces the row it conflicts with, or a
    trigger. A cascade from another table to one of these removes the other table's rows."""
    found = set()
    for table in PERMANENT:
        keys = conn.execute("SELECT on_delete FROM pragma_foreign_key_list(?)", (table,))
        (sql,) = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' "
                              "AND name = ?", (table,)).fetchone()
        if ("CASCADE" in [key[0] for key in keys]
                or _REPLACES_ON_CONFLICT.search(_NO_RULE.sub(" ", sql))):
            found.add(table)
    for (sql,) in conn.execute("SELECT sql FROM sqlite_master WHERE type = 'trigger'"):
        found |= _removed_from(sql) & (PERMANENT | {COMPUTED})
    return found


def _server_texts() -> dict[str, list[str]]:
    texts = {}
    for path in sorted(SERVER.rglob("*")):
        where = path.relative_to(SERVER)
        if where.parts[0] == "tests" or path.suffix not in {".py", ".sql", ".sh"}:
            continue
        source = path.read_text(encoding="utf-8")
        texts[str(where)] = _python_texts(source) if path.suffix == ".py" else [source]
    return texts


def test_no_server_code_removes_a_user_or_a_project_or_changes_its_id():
    found = {(where, table) for where, texts in _server_texts().items()
             for text in texts for table in _removed_from(text)}

    assert {(w, t) for w, t in found if t in PERMANENT or t == COMPUTED} == set()
    # The scan does read the server's code: these are the deletions it has today.
    assert found >= {("auth_events.py", "auth_events"), ("extracts.py", "entry_extracts"),
                     ("ui_auth.py", "ui_sessions")}


@pytest.mark.parametrize("source, table", [
    ('conn.execute("DELETE FROM users WHERE id = ?", (1,))', "users"),
    ('conn.execute("DELETE "\n    "FROM projects")', "projects"),
    ("conn.execute('''delete\n  from \"users\"''')", "users"),
    ('conn.execute(f"DELETE FROM projects WHERE {where}")', "projects"),
    ('conn.execute(f"DELETE FROM {table} WHERE id = 1")', COMPUTED),
    ('conn.execute("DELETE FROM " + table)', COMPUTED),
    ('conn.execute("DELETE FROM %s" % table)', COMPUTED),
    ('conn.execute("DELETE FROM {}".format(table))', COMPUTED),
    ('conn.execute("INSERT OR REPLACE INTO users (id) VALUES (1)")', "users"),
    ('conn.execute("REPLACE INTO projects (id) VALUES (1)")', "projects"),
    ('conn.execute("UPDATE users SET name = \'x\', id = 9 WHERE id = 1")', "users"),
    ('conn.execute("DROP TABLE IF EXISTS projects")', "projects"),
    ('conn.execute("DELETE /* row cleanup */ FROM projects")', "projects"),
    ('conn.execute("DELETE -- row cleanup\\n FROM users")', "users"),
    ('conn.execute("".join(("DELETE ", "FROM ", "projects WHERE id=1")))', "projects"),
    ('conn.execute(" ".join(["DELETE", "FROM", "users"]))', "users"),
    ('conn.execute("DELETE " + "FROM users")', "users"),
    ('conn.execute("REPLACE INTO \\"main\\".\\"users\\" (id) VALUES (1)")', "users"),
    ('conn.executescript("UPDATE projects SET (id, name) = (9, \'x\') WHERE id=1;")',
     "projects"),
    ('conn.execute("UPDATE projects SET _rowid_=9 WHERE id=1")', "projects"),
    ('conn.execute("UPDATE users SET oid = 2 WHERE id = 1")', "users"),
    ('conn.execute("UPDATE users SET \\"id\\" = 2 WHERE id = 1")', "users"),
    ('conn.execute("UPDATE users SET name = (SELECT name FROM users WHERE id = 1), id = 9")',
     "users"),
    ('conn.execute("ALTER TABLE users RENAME TO users_old")', "users"),
    ('conn.execute("DELETE " + "FROM " + "users WHERE id=1")', "users"),
    ('conn.execute("DELETE " + "FROM " + table)', COMPUTED),
    ('conn.execute("PRAGMA x;" + ("DELETE FROM %s" % table))', COMPUTED),
])
def test_the_scan_sees_each_way_to_lose_a_row(source, table):
    assert {t for text in _python_texts(source) for t in _removed_from(text)} == {table}


@pytest.mark.parametrize("source", [
    'conn.execute("UPDATE users SET active = 0 WHERE id = ?", (1,))',
    'conn.execute("UPDATE projects SET created_by = 1, store_extracts = 0 WHERE id = 1")',
    'conn.execute("SELECT id FROM users")',
    'conn.execute("UPDATE users SET (name, active) = (SELECT name, id FROM users)")',
    'conn.execute("ALTER TABLE users ADD COLUMN note TEXT")',
    '" ".join(["one", "two"]) + "three"',
])
def test_the_scan_leaves_other_statements_alone(source):
    assert [t for text in _python_texts(source) for t in _removed_from(text)] == []


@pytest.mark.parametrize("source", [
    'conn.execute("DELETE " + "FROM " + "auth_events WHERE id=1")',
    'conn.execute("DELETE FROM " + "auth_events")',
    'conn.execute(" ".join(["DELETE FROM", "auth_events"]))',
])
def test_the_scan_knows_the_table_of_a_statement_made_of_literals(source):
    """The parts alone would read as a deletion from a computed table."""
    assert {t for text in _python_texts(source) for t in _removed_from(text)} == {
        "auth_events"}


_PARENTS = ("CREATE TABLE batches (id INTEGER PRIMARY KEY);"
            "CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT{users});"
            "CREATE TABLE projects (id INTEGER PRIMARY KEY{projects});")


def _database(users: str = "", projects: str = "", more: str = "") -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.executescript(_PARENTS.format(users=users, projects=projects) + more)
    return conn


def test_the_cores_schema_removes_no_user_and_no_project_by_itself(tmp_path):
    conn = db.init_db(str(tmp_path / "loom.db"))
    try:
        assert _removed_by_schema(conn) == set()
    finally:
        conn.close()


@pytest.mark.parametrize("schema, table", [
    ({"projects": ", batch INTEGER REFERENCES batches(id) ON DELETE CASCADE"}, "projects"),
    ({"users": " UNIQUE ON CONFLICT REPLACE"}, "users"),
    ({"users": " UNIQUE ON /* the last wins */ CONFLICT REPLACE"}, "users"),
    ({"users": " DEFAULT 'it''s -- /* text' UNIQUE ON CONFLICT REPLACE"}, "users"),
    ({"users": " UNIQUE /* don't */ ON CONFLICT REPLACE"}, "users"),
    ({"more": "CREATE TRIGGER clean AFTER UPDATE ON users BEGIN "
              "DELETE /* row cleanup */ FROM projects; END;"}, "projects"),
])
def test_the_schema_check_sees_each_rule_that_removes_a_row(schema, table):
    assert _removed_by_schema(_database(**schema)) == {table}


@pytest.mark.parametrize("schema", [
    # Deleting a user would delete the child's rows; nothing here deletes a user.
    {"more": "CREATE TABLE notes (user_id INTEGER REFERENCES users(id) ON DELETE CASCADE);"},
    {"projects": ", owner INTEGER REFERENCES users(id) ON DELETE SET NULL"},
    {"more": "CREATE TABLE seen (name TEXT UNIQUE ON CONFLICT REPLACE);"},
    # A text, not a rule: a second row with the same email is refused.
    {"users": " UNIQUE NOT NULL DEFAULT 'ON CONFLICT REPLACE'"},
    {"more": "CREATE TRIGGER clean AFTER UPDATE ON users BEGIN DELETE FROM batches; END;"},
])
def test_the_schema_check_leaves_other_rules_alone(schema):
    assert _removed_by_schema(_database(**schema)) == set()
