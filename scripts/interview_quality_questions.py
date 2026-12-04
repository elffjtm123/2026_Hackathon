"""Question quality rating sheet (plan stage 8).

Generates the interview plan N times for each sample document set and writes a CSV with one row
per generated question and empty columns for a human to mark: relevance, duplicate, factual
distortion against the documents, type misclassification, comment. The material the question was
based on (`source_quote`, the document sentence the model quoted) is in the row; the full
extracted document text of every set is written to `documents/<set>.txt` for checking
distortions.

Run r uses seed offset r * 100 (run 0 = production seeds), otherwise the repeats would be
identical (see `interview_quality_common`). Common-bank questions are left out by default
because they are fixed text; use --include-common to rate them too.

Usage:
  .venv310/bin/python scripts/interview_quality_questions.py [--sets a_ai_engineer ...]
      [--repeats 3] [--job "백엔드 개발자"] [--include-common] [--out-dir DIR]
      [--model-path GGUF | --endpoint URL] [--model-label NAME]
"""

from __future__ import annotations

import argparse
import asyncio
import random
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.interview_quality_common import (  # noqa: E402
    DEFAULT_OUT,
    DEFAULT_SETS,
    SeedOffsetLlm,
    add_llm_arguments,
    build_llm,
    make_interview,
    run_offset,
    write_csv,
    write_json,
)

CONTEXT_FIELDS = [
    "set",
    "run",
    "question_id",
    "type",
    "question",
    "rubric_items",
    "source_quote",
    "intent",
    "plan_warnings",
]
RATING_FIELDS = [
    "관련성(1-5)",
    "중복(Y/N)",
    "중복 대상(run/question_id)",
    "서류 사실 왜곡(Y/N)",
    "유형 오분류(Y/N)",
    "비고",
]
SHEET_FIELDS = CONTEXT_FIELDS + RATING_FIELDS


async def collect_question_rows(
    sets: dict[str, list[Any]],
    repeats: int,
    interview_for_run: Callable[[int], Any],
    job: str | None,
    include_common: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Plan `repeats` times per set; return (rating rows, raw plans for the JSON record)."""
    from app.modules.interview.composition import Composition

    rows: list[dict[str, Any]] = []
    raw: list[dict[str, Any]] = []
    for name, documents in sets.items():
        for run in range(repeats):
            interview = interview_for_run(run)
            plan = await interview.plan(documents, job, Composition(), [], None)
            warnings = ",".join(plan.warnings)
            raw.append(
                {
                    "set": name,
                    "run": run,
                    "warnings": list(plan.warnings),
                    "questions": [
                        {
                            "id": q.id,
                            "kind": q.kind,
                            "subtype": q.subtype,
                            "text": q.text,
                            "intent": q.intent,
                            "source_quote": q.source_quote,
                            "rubric_items": [i.value for i in q.rubric_items],
                        }
                        for q in plan.questions
                    ],
                }
            )
            for q in plan.questions:
                if q.kind != "document" and not include_common:
                    continue
                rows.append(
                    {
                        "set": name,
                        "run": run,
                        "question_id": q.id,
                        "type": q.subtype if q.kind == "document" else f"common/{q.subtype}",
                        "question": q.text,
                        "rubric_items": " ".join(i.value for i in q.rubric_items),
                        "source_quote": q.source_quote,
                        "intent": q.intent,
                        "plan_warnings": warnings,
                    }
                )
    return rows, raw


def load_sets(names: list[str]) -> dict[str, list[Any]]:
    from scripts.experiment_interview import FIXTURES, load_documents

    return {name: load_documents(FIXTURES / name) for name in names}


async def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("--sets", nargs="*", default=DEFAULT_SETS)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--job", default=None)
    parser.add_argument("--include-common", action="store_true")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    add_llm_arguments(parser)
    args = parser.parse_args(argv)

    llm, label, settings = build_llm(args)
    sets = load_sets(args.sets)

    def interview_for_run(run: int) -> Any:
        return make_interview(SeedOffsetLlm(llm, run_offset(run)), settings, rng=random.Random(run))

    rows, raw = await collect_question_rows(
        sets, args.repeats, interview_for_run, args.job, args.include_common
    )
    out = args.out_dir
    write_csv(out / "question_ratings.csv", SHEET_FIELDS, rows)
    write_json(
        out / "question_plans.json",
        {"model": label, "repeats": args.repeats, "job": args.job, "plans": raw},
    )
    (out / "documents").mkdir(parents=True, exist_ok=True)
    for name, documents in sets.items():
        text = "\n\n".join(f"[{d.kind.value}]\n{d.text}" for d in documents)
        (out / "documents" / f"{name}.txt").write_text(text, encoding="utf-8")
    print(f"wrote {len(rows)} rows to {out / 'question_ratings.csv'}")


if __name__ == "__main__":
    asyncio.run(main())
