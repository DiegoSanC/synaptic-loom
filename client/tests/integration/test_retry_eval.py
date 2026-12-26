"""The empty-search retry benchmark (`test/retrieval_eval/retry_eval.py`, DESIGN.md §12.3).

Its rules on a worked corpus judged by hand, its frozen terms, and `RETRY_RESULTS.md` as a
golden of the current search. It replays a possible reformulation through the real CLI and
server; it does not measure an agent.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

EVAL_DIR = Path(__file__).resolve().parents[3] / "test" / "retrieval_eval"


def _load_harness():
    spec = importlib.util.spec_from_file_location("retrieval_retry_eval", EVAL_DIR / "retry_eval.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module     # its dataclasses resolve their module through it
    spec.loader.exec_module(module)
    return module


retry = _load_harness()
bench = retry.bench

CORPUS = ("<!-- entry e01 2026-01-01 -->\n## Context\nx\n## Decisions\n"
          "- [fact] **Admins use two-factor login** — y. Evidence: z.\n"
          "<!-- entry e02 2026-01-02 -->\n## Context\nx\n## Decisions\n"
          "- [fact] **Deploys run nightly** — y. Evidence: z.\n")
QUERIES = [
    bench.Query("a", "exact", "need", "nightly", ("e02.1",)),
    bench.Query("b", "synonym", "need", "2FA", ("e01.1",)),
    bench.Query("c", "synonym", "need", "MFA", ("e01.1",)),
    bench.Query("d", "synonym", "need", "OTP", ("e01.1",)),
    bench.Query("e", "synonym", "need", "rollout deploys", ("e01.1",)),   # a partial, wrong hit
    bench.Query("f", "no-answer", "need", "GraphQL", ()),
    bench.Query("g", "no-answer", "need", "Kafka", ()),
    bench.Query("h", "no-answer", "need", "nightly price", ()),           # a partial hit
]
ALTERNATIVES = {"b": "two-factor", "c": "nightly", "d": "passcode", "e": "two-factor",
                "f": "deploys schema", "g": "broker", "h": "tariff"}


@pytest.fixture(scope="module")
def worked(tmp_path_factory):
    return retry.evaluate(tmp_path_factory.mktemp("retry_worked"), CORPUS, QUERIES, ALTERNATIVES)


@pytest.fixture(scope="module")
def report(tmp_path_factory):
    return retry.evaluate(tmp_path_factory.mktemp("retry_eval"))


def test_only_an_empty_search_is_retried_and_only_once(worked):
    assert [(r.query.id, r.first, r.second) for r in worked.replays] == [
        ("a", ("e02.1",), None),
        ("b", (), ("e01.1",)),
        ("c", (), ("e02.1",)),
        ("d", (), ()),
        ("e", ("e02.1",), None),        # wrong, but a hit: no retry
        ("f", (), ("e02.1",)),
        ("g", (), ()),
        ("h", ("e02.1",), None),
    ]


def test_each_retry_is_recovered_a_false_positive_or_still_empty(worked):
    assert {r.query.id: r.verdict for r in worked.replays} == {
        "a": None, "b": "recovered", "c": "false positive", "d": "still empty",
        "e": None, "f": "false positive", "g": "still empty", "h": None}


def test_a_relevant_item_past_the_fifth_is_not_recovered():
    query = bench.Query("q", "synonym", "need", "x", ("z",))
    late = retry.Replay(query, (), "y", ("a", "b", "c", "d", "e", "z"))
    assert late.verdict == "false positive"


def test_the_report_counts_retries_and_first_five_relevance(worked):
    text = retry.render(worked)
    assert "| synonym | 4 | 3 | 1 | 1 | 1 |" in text
    assert "| no-answer | 3 | 2 | — | 1 | 1 |" in text
    # recall@5, first search and with the retry; the control is not touched.
    assert "| exact | 1 | 1.00 | 1.00 |" in text
    assert "| synonym | 4 | 0.00 | 0.25 |" in text
    # The share of unanswerable queries shown an item: 1 of 3, then 2 of 3.
    assert "| 3 | 0.33 | 0.67 |" in text
    assert "does not measure an agent" in text


@pytest.mark.parametrize("change, fragment", [
    (lambda a: a.pop("b"), "b: no alternative"),
    (lambda a: a.update(a="deploy"), "a: takes no alternative"),
    (lambda a: a.update(zz="deploy"), "zz: takes no alternative"),
    (lambda a: a.update(b=" - "), "b: no search terms"),
    (lambda a: a.update(b="2fa"), "b: repeats the query"),
    (lambda a: a.update(b=["two-factor", "TOTP"]), "b: one phrasing"),
])
def test_unusable_alternatives_fail_the_run(change, fragment, tmp_path):
    alternatives = dict(ALTERNATIVES)
    change(alternatives)
    with pytest.raises(bench.BenchmarkError, match=fragment):
        retry.evaluate(tmp_path, CORPUS, QUERIES, alternatives)


def test_the_first_search_is_the_baseline_benchmark(report, tmp_path):
    baseline = bench.evaluate(tmp_path)
    expected = {o.query.id: o.ranked for o in baseline.outcomes}
    expected.update({o.query.id: o.any_term for o in baseline.no_answer})
    assert {r.query.id: r.first for r in report.replays} == expected


def test_the_control_queries_are_never_retried(report):
    controls = [r for r in report.replays if r.query.category == "exact"]
    assert controls
    assert all(r.second is None and r.query.relevant[0] in r.first for r in controls)


def test_the_command_prints_the_report_and_writes_nothing(capsys, monkeypatch, worked):
    monkeypatch.setattr(retry, "evaluate", lambda workdir: worked)
    before = {p.name: p.read_bytes() for p in EVAL_DIR.iterdir() if p.is_file()}
    assert retry.main([]) == 0
    assert capsys.readouterr().out == retry.render(worked)
    assert {p.name: p.read_bytes() for p in EVAL_DIR.iterdir() if p.is_file()} == before


def test_retry_results_md_is_what_the_current_search_produces(report):
    assert (EVAL_DIR / "RETRY_RESULTS.md").read_text(encoding="utf-8") == retry.render(report), (
        "regenerate it and commit the diff, without editing alternatives.json:\n"
        "  .venv/bin/python test/retrieval_eval/retry_eval.py "
        "--out test/retrieval_eval/RETRY_RESULTS.md")


def test_there_is_one_frozen_alternative_per_synonym_and_no_answer_query():
    frozen = json.loads((EVAL_DIR / "alternatives.json").read_text(encoding="utf-8"))
    wanted = {q.id for q in bench.load_queries() if q.category in ("synonym", "no-answer")}
    assert set(frozen["alternatives"]) == wanted and len(wanted) == 24
