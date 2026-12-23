"""The strict half of RT.1.4's "`wrong` goes 0.00 → 0.14" (DESIGN.md §12.3).

``test/retrieval_eval/RESULTS.md`` holds the 0.14. It runs strict search only for the
queries with no answer, so nothing there notices when the 0.00 stops being true. This runs
the queries that DO have an answer without the any-term fallback. If it fails after an
intended change to search, correct the sentence in RT.1.4 together with the literal here.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

HARNESS = Path(__file__).resolve().parents[3] / "test" / "retrieval_eval" / "run_eval.py"


def _load_harness():
    # `test/` is not a package. The name differs from the one the server suite registers.
    spec = importlib.util.spec_from_file_location("retrieval_run_eval_strict", HARNESS)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module     # its dataclasses resolve their module through it
    spec.loader.exec_module(module)
    return module


def test_strict_search_shows_no_wrong_items_for_a_query_that_has_an_answer(tmp_path):
    bench = _load_harness()
    entries = bench.load_corpus(bench.CORPUS.read_text(encoding="utf-8"))
    keys = bench.corpus_items(entries)
    queries = [q for q in bench.load_queries() if q.category != bench.NO_ANSWER]
    with bench._server(tmp_path) as (client, auth):
        refs = {}
        for entry in entries:
            entry_id = bench._post(client, auth, entry)
            refs.update({(entry_id, int(key.rsplit(".", 1)[1])): key
                         for key in keys if keys[key].entry == entry.key})
        shown = {q.id: bench.shown_items(bench.loom_log(client, q.terms, strict=True), refs)
                 for q in queries}

    assert len(queries) == 58
    assert shown["x1"] == ["e07.1"]         # strict search does answer: 0.00 is not "empty"
    wrong = [q.id for q in queries if shown[q.id] and not set(shown[q.id]) & set(q.relevant)]
    assert wrong == []                      # RT.1.4: `wrong` is 0.00 without the fallback
