"""Grading stability: evaluate the same answers N times and measure the spread (plan stage 8).

Seed handling: `LlmSession.complete_json` sends temperature 0.2 with `seed` (default 42), and
`InterviewLlm` passes 42 on the first attempt and 43 on the retry, so with production settings
every repeat of the same prompt gives the same output. This script therefore wraps the session
(`SeedOffsetSession`) and adds `run * 100` to every seed: run 0 is exactly what production sends,
runs 1..N-1 are different samples of the same model at the same temperature. The measured spread
is the sampling noise a user would see if the seed changed, not what production shows today.

Per rubric item of every case the output has: the N grades; a per-run `cells` list saying why
a grade is missing (x = evidence quote invalid, a model outcome; F = call failed; T = evaluation
time budget ran out; N = not evaluable); distribution; mean; sample standard deviation (n-1; null
below 2 valid grades); exact agreement (share of grade pairs across runs that are equal); mode
share (share of runs equal to the most frequent grade). Question scores (0-20) get mean and
standard deviation too. Each run also makes one summary call (part of `InterviewLlm.evaluate`)
that is not measured.

Cases are the built-in answer samples, or --cases JSON (see `load_samples`). --case-ids narrows
the list. Outputs: stability.json (with `run_warnings`
per run) and stability.csv in --out-dir. One `evaluate` call grades all cases, so its time budget
is scaled to the sample count (--evaluation-timeout overrides); check `run_warnings` and the T/F
cells before trusting the statistics.

Usage:
  .venv310/bin/python scripts/interview_quality_stability.py [--repeats 5] [--case-ids a b]
      [--cases FILE] [--out-dir DIR] [--model-path GGUF | --endpoint URL] [--model-label NAME]
"""

from __future__ import annotations

import argparse
import asyncio
import random
import statistics
import sys
from collections import Counter
from itertools import combinations
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.interview_quality_common import (  # noqa: E402
    DEFAULT_OUT,
    ITEM_ORDER,
    AnswerSample,
    SeedOffsetSession,
    add_evaluation_timeout_argument,
    add_llm_arguments,
    answer_item,
    build_llm,
    evaluation_timeout_for,
    load_samples,
    make_interview,
    run_offset,
    write_csv,
    write_json,
)

CSV_FIELDS = [
    "case_id",
    "item",
    "n_runs",
    "n_valid",
    "grades",
    "n_failed",
    "n_excluded",
    "distribution",
    "mean",
    "std",
    "exact_agreement",
    "mode_share",
]


def _cell(status: str, grade: Any, timed_out: bool) -> str:
    """One run's cell: the grade, or why there is none. x = evidence quote failed validation
    (model variation), F = the call failed, T = the evaluation time budget ran out,
    N = not evaluable or not scored."""
    if grade is not None:
        return str(grade.grade)
    if status == "failed":
        return "T" if timed_out else "F"
    return "x" if status == "evaluated" else "N"


def summarize_grades(grades: list[int | None], cells: list[str] | None = None) -> dict[str, Any]:
    valid = [g for g in grades if g is not None]
    pairs = list(combinations(valid, 2))
    shown = cells if cells is not None else ["-" if g is None else str(g) for g in grades]
    return {
        "grades": grades,
        "cells": shown,
        "n_failed": sum(c in ("F", "T") for c in shown),
        "n_excluded": sum(c == "x" for c in shown),
        "n_runs": len(grades),
        "n_valid": len(valid),
        "distribution": {str(g): n for g, n in sorted(Counter(valid).items())},
        "mean": round(statistics.fmean(valid), 3) if valid else None,
        "std": round(statistics.stdev(valid), 3) if len(valid) >= 2 else None,
        "exact_agreement": (
            round(sum(a == b for a, b in pairs) / len(pairs), 3) if pairs else None
        ),
        "mode_share": round(max(Counter(valid).values()) / len(valid), 3) if valid else None,
    }


async def run_stability(
    samples: list[AnswerSample], repeats: int, llm: Any, interview: Any
) -> dict[str, Any]:
    items = []
    clock = 0
    for sample in samples:
        item = answer_item(sample.question, sample.answer, clock)
        items.append(item)
        clock = item.ended_ms + 1000
    grades: dict[str, dict[str, list[int | None]]] = {
        s.id: {i.value: [] for i in s.question.rubric_items} for s in samples
    }
    cells: dict[str, dict[str, list[str]]] = {
        s.id: {i.value: [] for i in s.question.rubric_items} for s in samples
    }
    run_warnings: list[list[str]] = []
    scores: dict[str, list[float | None]] = {s.id: [] for s in samples}
    statuses: dict[str, list[str]] = {s.id: [] for s in samples}
    async with llm.loaded() as session:
        for run in range(repeats):
            result = await interview.evaluate(items, SeedOffsetSession(session, run_offset(run)))
            run_warnings.append(list(result.warnings))
            timed_out = (
                "evaluation_timeout" in result.warnings
                and "item_evaluation_failed" not in result.warnings
            )
            by_id = {e.question_id: e for e in result.items}
            for sample in samples:
                evaluation = by_id[sample.id]
                statuses[sample.id].append(evaluation.status)
                scores[sample.id].append(evaluation.score)
                for rubric in sample.question.rubric_items:
                    grade = evaluation.grades.get(rubric)
                    grades[sample.id][rubric.value].append(None if grade is None else grade.grade)
                    cells[sample.id][rubric.value].append(
                        _cell(evaluation.status, grade, timed_out)
                    )
    cases = []
    for sample in samples:
        ordered = [i.value for i in ITEM_ORDER if i.value in grades[sample.id]]
        valid_scores = [s for s in scores[sample.id] if s is not None]
        cases.append(
            {
                "case_id": sample.id,
                "level": sample.level,
                "question": sample.question.text,
                "statuses": statuses[sample.id],
                "scores": scores[sample.id],
                "score_mean": round(statistics.fmean(valid_scores), 3) if valid_scores else None,
                "score_std": (
                    round(statistics.stdev(valid_scores), 3) if len(valid_scores) >= 2 else None
                ),
                "items": {
                    name: summarize_grades(grades[sample.id][name], cells[sample.id][name])
                    for name in ordered
                },
            }
        )
    return {
        "repeats": repeats,
        "seed_offsets": [run_offset(r) for r in range(repeats)],
        "run_warnings": run_warnings,
        "cases": cases,
    }


def csv_rows(result: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for case in result["cases"]:
        for name, stats in case["items"].items():
            rows.append(
                {
                    "case_id": case["case_id"],
                    "item": name,
                    "n_runs": stats["n_runs"],
                    "n_valid": stats["n_valid"],
                    "grades": " ".join(stats["cells"]),
                    "n_failed": stats["n_failed"],
                    "n_excluded": stats["n_excluded"],
                    "distribution": " ".join(f"{g}:{n}" for g, n in stats["distribution"].items()),
                    "mean": stats["mean"],
                    "std": stats["std"],
                    "exact_agreement": stats["exact_agreement"],
                    "mode_share": stats["mode_share"],
                }
            )
    return rows


async def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--cases", type=Path, default=None)
    parser.add_argument("--case-ids", nargs="*", default=None)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    add_evaluation_timeout_argument(parser)
    add_llm_arguments(parser)
    args = parser.parse_args(argv)

    samples = load_samples(args.cases)
    if args.case_ids:
        samples = [s for s in samples if s.id in args.case_ids]
    llm, label, settings = build_llm(args)
    timeout = evaluation_timeout_for(args.evaluation_timeout, len(samples))
    interview = make_interview(llm, settings, timeout, rng=random.Random(0))
    result = await run_stability(samples, args.repeats, llm, interview)
    result["model"] = label
    result["evaluation_timeout_seconds"] = timeout
    write_json(args.out_dir / "stability.json", result)
    write_csv(args.out_dir / "stability.csv", CSV_FIELDS, csv_rows(result))
    print(f"wrote {args.out_dir / 'stability.json'} and stability.csv")


if __name__ == "__main__":
    asyncio.run(main())
