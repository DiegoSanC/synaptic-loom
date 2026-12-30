"""The PostgreSQL version matrix (docs/qualification/postgres-matrix.md).

    PYTHONPATH="$PWD/client:$PWD" python -m pytest tools/qualification/test_postgres_matrix.py
    LOOM_PG_MATRIX=1 ...          # the same, and the whole matrix on real servers in Docker

These tests are outside ``testpaths``: the regression suite does not collect them. Without the
variable no container starts.
"""
from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from server import storage

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "tools/qualification/postgres_matrix.py"
DOC = REPO / "docs/qualification/postgres-matrix.md"
_spec = importlib.util.spec_from_file_location("postgres_matrix", SCRIPT)
matrix = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = matrix
_spec.loader.exec_module(matrix)


def run_script(**environ) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True,
                          timeout=900, cwd=REPO, env={**os.environ, **environ})


# --- the override -------------------------------------------------------------------------
def test_the_override_is_in_one_child_process_and_nowhere_else(tmp_path):
    (tmp_path / "show.py").write_text(
        "import sys\nfrom server import storage\n"
        "print(__name__, storage.MIN_POSTGRES, sys.argv[1:])\n")

    def said(args):
        return subprocess.run(args, cwd=tmp_path, capture_output=True, text=True, check=True,
                              env={**os.environ, "PYTHONPATH": str(REPO)}).stdout

    plain = [sys.executable, "-m", "show", "a", "b"]
    assert said(matrix.with_floor(plain, 14)) == "__main__ 14 ['a', 'b']\n"
    assert said(plain) == "__main__ 17 ['a', 'b']\n"
    assert storage.MIN_POSTGRES == 17


# --- the judgement ------------------------------------------------------------------------
def suite(tmp_path, cases: str):
    path = tmp_path / "junit.xml"
    path.write_text(f"<testsuites><testsuite>{cases}</testsuite></testsuites>")
    return matrix.suite_result("search", path)


def test_a_suite_passes_only_when_every_test_ran_and_passed(tmp_path):
    good = '<testcase name="a"/>'
    assert suite(tmp_path, good * 2) == matrix.Check("search", "pass", "2 tests")
    failed = suite(tmp_path, good + '<testcase name="b"><failure message="x"/></testcase>')
    assert (failed.status, failed.evidence) == ("fail", "1 of 2 tests did not pass: b")
    error = suite(tmp_path, '<testcase name="c"><error message="x"/></testcase>')
    assert (error.status, error.evidence) == ("fail", "1 of 1 tests did not pass: c")
    assert suite(tmp_path, good + '<testcase name="d"><skipped/></testcase>').status == "fail"
    assert suite(tmp_path, "").status == "fail"


def test_a_suite_that_wrote_no_result_is_a_failure(tmp_path):
    assert matrix.suite_result("search", tmp_path / "absent.xml").status == "fail"


def test_the_report_names_each_failure_and_the_exit_code_follows():
    good = {14: [matrix.Check("a", "pass", "fine")], 17: [matrix.Check("a", "pass", "fine")]}
    versions = {14: "14.1", 17: "17.2"}
    assert matrix.render(versions, good).splitlines()[:3] == [
        "| Check | 14.1 | 17.2 |", "|---|---|---|", "| a | pass | pass |"]
    assert matrix.exit_code(good) == 0
    bad = {**good, 14: [matrix.Check("a", "fail", "no such setting")]}
    assert "| a | **fail** | pass |" in matrix.render(versions, bad)
    assert "- **14, a:** no such setting" in matrix.render(versions, bad)
    assert matrix.exit_code(bad) == 1


def test_a_failure_on_17_makes_the_whole_run_worthless():
    """It is the control: Loom is tested there, so the fault is of the run or of the machine."""
    fine, broken = [matrix.Check("a", "pass", "")], [matrix.Check("a", "fail", "")]
    assert matrix.exit_code({14: fine, 17: broken}) == 2
    assert matrix.exit_code({14: broken, 17: broken}) == 2


class Engine:
    """A Docker that gives fixed answers, by the first argument."""

    def __init__(self, **answers):
        self.answers, self.asked = answers, []

    def __call__(self, *args, timeout=60):
        self.asked.append(args)
        code, out = self.answers.get(args[0], (0, ""))
        return subprocess.CompletedProcess(args, code, out, "said by the engine")


def test_an_engine_that_does_not_answer_is_no_proof_of_a_clean_end():
    assert matrix.clean(Engine(), "k=1", []) == ([], [])
    assert matrix.clean(Engine(ps=(1, "")), "k=1", [])[0] != []
    engine = Engine(ps=(0, "abc\n"))
    assert matrix.clean(engine, "k=1", []) == (["abc"], [])
    assert ("ps", "--all", "--quiet", "--filter", "label=k=1") in engine.asked
    assert ("rm", "--force", "--volumes", "abc") in engine.asked
    assert matrix.clean(Engine(rmi=(1, "")), "k=1", ["postgres:14"]) == ([], ["postgres:14"])


def test_too_little_memory_stops_the_run_before_any_server():
    gib = 1024 * 1024
    matrix.require_memory(Engine(run=(0, f"{4 * gib}\n")), "k=1")
    for answer in ((0, f"{gib}\n"), (1, "")):
        with pytest.raises(RuntimeError, match="memory"):
            matrix.require_memory(Engine(run=answer), "k=1")


def test_a_check_that_one_version_did_not_run_is_shown_as_not_run():
    results = {14: [matrix.Check("a", "pass", "")],
               17: [matrix.Check("a", "pass", ""), matrix.Check("b", "pass", "")]}
    assert "| b | not run | pass |" in matrix.render({14: "14.1", 17: "17.2"}, results)


# --- where it may run ---------------------------------------------------------------------
def test_an_engine_that_is_not_local_is_never_used():
    done = run_script(DOCKER_HOST="tcp://192.0.2.1:2375")
    assert done.returncode == 2, done.stdout + done.stderr
    assert "not on a local Unix socket" in done.stderr and "|" not in done.stdout


# --- the real thing -----------------------------------------------------------------------
def table(text: str) -> dict[str, list[str]]:
    """``{check: status of each major}``. The minor versions of the header are not compared."""
    rows = [[cell.strip() for cell in line.strip("|").split("|")]
            for line in text.splitlines() if line.startswith("|")]
    header = [re.sub(r"\..*", "", cell) for cell in rows[0]]
    assert header == ["Check", "14", "15", "16", "17"]
    return {row[0]: row[1:] for row in rows[2:]}


@pytest.mark.skipif(os.environ.get("LOOM_PG_MATRIX") != "1",
                    reason="set LOOM_PG_MATRIX=1: it starts PostgreSQL containers")
def test_the_document_has_what_the_four_servers_do():
    done = run_script()
    print(done.stdout, done.stderr)
    assert done.returncode in (0, 1), done.stderr
    recorded = re.search(r"<!-- report -->\n(.*?)<!-- /report -->", DOC.read_text(), re.S)[1]
    found = table(done.stdout)
    assert found == table(recorded)
    # Whatever the document says, these are the acceptance criteria.
    assert found["start of the product, empty database"] == ["refused"] * 3 + ["starts"]
    assert "nothing left" in done.stdout
