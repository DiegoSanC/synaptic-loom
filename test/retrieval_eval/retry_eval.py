#!/usr/bin/env python3
"""Opt-in variant of the retrieval benchmark: one retry after an empty search (RT.1.6).

The ``/loom`` skill lets an agent repeat a topic search ONCE, with one other phrasing, when
the first found no entry. This replays that rule over ``run_eval.py``'s corpus and queries,
through the same real ``loom log`` command and routes, in process and with no model call:

1. every query is searched as the baseline searches it;
2. only when the command answers ``(no entries match this search)`` is the query's one
   alternative from ``alternatives.json`` searched, with the same flags. A page with any
   hit, a partial match included, is never retried.

**It models a possible reformulation. It does not measure an agent**: nobody here decides
whether to retry or how to word it. ``alternatives.json`` holds one alternative per
``synonym`` and ``no-answer`` query, written by the rule it states and committed before this
file first ran. Its author had read the corpus and the baseline's results, so the terms are
fixed in advance, not blind. Do not edit them to improve a figure.

Each retry gets one verdict: ``recovered`` (a relevant item is among the first five shown),
``false positive`` (items are shown and none of the first five is relevant; for a
``no-answer`` query, any item) or ``still empty``. The other categories are the controls:
they have no alternative, and an empty search in one of them fails the run.

``run_eval.py``, ``queries.json`` and ``RESULTS.md`` are only read. Regenerate the report with

    .venv/bin/python test/retrieval_eval/retry_eval.py --out test/retrieval_eval/RETRY_RESULTS.md
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
ALTERNATIVES = HERE / "alternatives.json"
# The categories whose queries have an alternative.
RETRIED = ("synonym", "no-answer")
RECOVERED, FALSE_POSITIVE, STILL_EMPTY = "recovered", "false positive", "still empty"


def _load_baseline():
    # `test/` is not a package, so the baseline is loaded from its file.
    spec = importlib.util.spec_from_file_location("retrieval_run_eval_retry", HERE / "run_eval.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module     # its dataclasses resolve their module through it
    spec.loader.exec_module(module)
    return module


bench = _load_baseline()
K = bench.K


@dataclass(frozen=True)
class Replay:
    query: bench.Query
    first: tuple[str, ...]              # the items the first search showed
    alternative: str | None = None      # the terms of the retry; None = not retried
    second: tuple[str, ...] | None = None

    @property
    def final(self) -> tuple[str, ...]:
        """What the reader ends up with."""
        return self.first if self.second is None else self.second

    @property
    def verdict(self) -> str | None:
        if self.second is None:
            return None
        if not self.second:
            return STILL_EMPTY
        found = set(self.second[:K]) & set(self.query.relevant)
        return RECOVERED if found else FALSE_POSITIVE


@dataclass(frozen=True)
class RetryReport:
    replays: tuple[Replay, ...]


def load_alternatives() -> dict[str, str]:
    return json.loads(ALTERNATIVES.read_text(encoding="utf-8"))["alternatives"]


def check_alternatives(queries: list, alternatives: dict[str, str]) -> list[str]:
    """Every problem with the alternatives, one line each; empty when they are usable."""
    wanted = {q.id: q for q in queries if q.category in RETRIED}
    problems = [f"{key}: no alternative" for key in wanted if key not in alternatives]
    for key, terms in alternatives.items():
        if key not in wanted:
            problems.append(f"{key}: takes no alternative")
        elif not isinstance(terms, str):
            problems.append(f"{key}: one phrasing, as a string")
        elif not bench.words(terms):
            problems.append(f"{key}: no search terms")
        elif bench.words(terms) == bench.words(wanted[key].terms):
            problems.append(f"{key}: repeats the query")
    return problems


def evaluate(workdir: Path, corpus_text: str | None = None, queries: list | None = None,
             alternatives: dict[str, str] | None = None) -> RetryReport:
    from loom import cli

    corpus_text = (bench.CORPUS.read_text(encoding="utf-8") if corpus_text is None
                   else corpus_text)
    queries = bench.load_queries() if queries is None else queries
    alternatives = load_alternatives() if alternatives is None else alternatives
    entries = bench.load_corpus(corpus_text)
    items = bench.corpus_items(entries)
    problems = (bench.check_corpus(corpus_text) + bench.validate(queries, items)
                + check_alternatives(queries, alternatives))
    if problems:
        raise bench.BenchmarkError("the benchmark's inputs are not usable:\n  "
                                   + "\n  ".join(problems))
    replays = []
    with bench._server(workdir) as (client, auth):
        item_key = {}
        for entry in entries:
            entry_id = bench._post(client, auth, entry)
            item_key.update({(entry_id, int(key.rsplit(".", 1)[1])): key
                             for key in items if items[key].entry == entry.key})
        for query in queries:
            # A command that fails, or says anything on stderr, stops the run in `loom_log`.
            printed = bench.loom_log(client, query.terms)
            first = tuple(bench.shown_items(printed, item_key))
            if cli.EMPTY_FILTERED_NOTE not in printed:
                replays.append(Replay(query, first))
                continue
            if query.id not in alternatives:
                raise bench.BenchmarkError(f"{query.id}: a control query found nothing")
            terms = alternatives[query.id]
            second = tuple(bench.shown_items(bench.loom_log(client, terms), item_key))
            replays.append(Replay(query, first, terms, second))
    return RetryReport(tuple(replays))


def _recall(replays: list[Replay], which: str) -> str:
    scores = [bench.recall_at_k(getattr(r, which), r.query.relevant) for r in replays]
    return f"{sum(scores) / len(scores):.2f}"


def _shown_share(replays: list[Replay], which: str) -> str:
    return f"{sum(bench.shows_an_item(getattr(r, which)) for r in replays) / len(replays):.2f}"


def render(report: RetryReport) -> str:
    """RETRY_RESULTS.md: deterministic, so the suite can compare it byte for byte."""
    by_category = {c: [r for r in report.replays if r.query.category == c]
                   for c in (*bench.CATEGORIES, bench.NO_ANSWER)}
    answered = [r for r in report.replays if r.query.category != bench.NO_ANSWER]
    unanswered = by_category[bench.NO_ANSWER]
    lines = [
        "# Retry after an empty search — results",
        "",
        "<!-- Generated by test/retrieval_eval/retry_eval.py from corpus.md, queries.json and",
        "     alternatives.json; do not edit by hand.",
        "     client/tests/integration/test_retry_eval.py checks it is current. -->",
        "",
        "Each query is searched as in `RESULTS.md`. Only one whose search answered \"no entries "
        "match\" is searched once more, with its one alternative from `alternatives.json`. "
        "**This models a possible reformulation; it does not measure an agent.** The "
        "alternatives were committed before the first run, by an author who had read the corpus "
        "and `RESULTS.md`. Definitions: `retry_eval.py`.",
        "",
        "## Retries",
        "",
        f"**recovered**: a relevant item among the first {K} the retry showed. **false "
        f"positive**: items shown, none of the first {K} relevant (no item is relevant to a "
        "`no-answer` query).",
        "",
        "| category | queries | eligible (empty) | recovered | false positive | still empty |",
        "|---|---|---|---|---|---|",
    ]
    for category in RETRIED:
        group = by_category[category]
        verdicts = [r.verdict for r in group]
        recovered = "—" if category == bench.NO_ANSWER else verdicts.count(RECOVERED)
        lines.append(f"| {category} | {len(group)} | {len(group) - verdicts.count(None)} | "
                     f"{recovered} | {verdicts.count(FALSE_POSITIVE)} | "
                     f"{verdicts.count(STILL_EMPTY)} |")
    lines += [
        "",
        f"| id | category | terms | alternative | relevant | first {K} shown by the retry | "
        "verdict |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in report.replays:
        if r.second is not None:
            lines.append(f"| {r.query.id} | {r.query.category} | `{r.query.terms}` | "
                         f"`{r.alternative}` | {', '.join(r.query.relevant) or '—'} | "
                         f"{', '.join(r.second[:K]) or '—'} | {r.verdict} |")
    not_retried = [r.query.id for r in report.replays
                   if r.query.category in RETRIED and r.second is None]
    lines += [
        "",
        "Not retried, because the first search showed something (its alternative is unused): "
        f"{', '.join(not_retried) or 'none'}.",
        "",
        "## First-five relevance",
        "",
        f"recall@{K} of the queries with an answer. Every category but `synonym` is a control: "
        "it is never retried.",
        "",
        "| category | queries | first search | with the retry |",
        "|---|---|---|---|",
    ]
    for label, group in [*((c, by_category[c]) for c in bench.CATEGORIES), ("**all**", answered)]:
        if group:
            lines.append(f"| {label} | {len(group)} | {_recall(group, 'first')} | "
                         f"{_recall(group, 'final')} |")
    if unanswered:
        lines += [
            "",
            f"The share of the `no-answer` queries shown an item among the first {K} (empty is "
            "correct):",
            "",
            "| queries | first search | with the retry |",
            "|---|---|---|",
            f"| {len(unanswered)} | {_shown_share(unanswered, 'first')} | "
            f"{_shown_share(unanswered, 'final')} |",
        ]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", type=Path, help="write the report here instead of stdout")
    args = ap.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="loom-retrieval-retry-") as workdir:
        text = render(evaluate(Path(workdir)))
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
