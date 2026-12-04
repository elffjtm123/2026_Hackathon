"""Follow-up question quality rating sheet (plan stage 8).

For each sample document set: plan once, answer the questions with the written answers of
`experiment_interview.py` (ANSWERS cycled by STYLE_CYCLE), generate the round-2 follow-ups, and
write one row per follow-up: parent question, the answer text, the "missing element" (gap) the
follow-up claims, and columns for a human to mark whether that element is really missing from the
answer and whether the follow-up fits the answer. `is_fallback` is Y when the model's reply was
unusable and the fixed sentence for the gap was used; `rule_gaps` are the gaps found by the
string rules before the model call.

With --repeats > 1 the follow-ups are generated again on the same plan and answers with seed
offset r * 100 (run 0 = production seeds), since identical seeds would give identical output.

Usage:
  .venv310/bin/python scripts/interview_quality_followups.py [--sets ...] [--repeats 1]
      [--out-dir DIR] [--model-path GGUF | --endpoint URL] [--model-label NAME]
"""

from __future__ import annotations

import argparse
import asyncio
import random
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.interview_quality_common import (  # noqa: E402
    DEFAULT_OUT,
    DEFAULT_SETS,
    SeedOffsetSession,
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
    "parent_id",
    "parent_question",
    "answer_style",
    "answer",
    "claimed_gap",
    "rule_gaps",
    "follow_up",
    "answer_quote",
    "is_fallback",
]
RATING_FIELDS = [
    "빠진 요소가 실제로 없는가(Y/N)",
    "추가 질문이 답변에 맞는가(Y/N/부분)",
    "비고",
]
SHEET_FIELDS = CONTEXT_FIELDS + RATING_FIELDS


def build_followup_rows(
    name: str,
    run: int,
    items: list[Any],
    styles: dict[str, str],
    follow_ups: list[Any],
) -> list[dict[str, Any]]:
    from app.modules.interview.follow_ups import GapType, build_fallback_follow_up, detect_rule_gaps

    by_id = {item.question.id: item for item in items}
    rows = []
    for fu in follow_ups:
        parent = by_id[fu.parent_id]
        fixed = build_fallback_follow_up(parent.question, GapType(fu.subtype)).text
        rows.append(
            {
                "set": name,
                "run": run,
                "parent_id": fu.parent_id,
                "parent_question": parent.question.text,
                "answer_style": styles[fu.parent_id],
                "answer": parent.transcript,
                "claimed_gap": fu.subtype,
                "rule_gaps": " ".join(g.value for g in detect_rule_gaps(parent)),
                "follow_up": fu.text,
                "answer_quote": fu.source_quote,
                "is_fallback": "Y" if fu.text == fixed else "N",
            }
        )
    return rows


async def collect_followup_rows(
    sets: dict[str, list[Any]],
    repeats: int,
    llm: Any,
    interview: Any,
    job: str | None,
    max_count: int | None = None,
) -> list[dict[str, Any]]:
    from app.modules.interview.composition import Composition
    from scripts.experiment_interview import ANSWERS, STYLE_CYCLE
    from scripts.interview_quality_common import answer_item

    rows: list[dict[str, Any]] = []
    for name, documents in sets.items():
        plan = await interview.plan(documents, job, Composition(), [], None)
        items, styles, clock = [], {}, 0
        for index, question in enumerate(plan.questions):
            style = STYLE_CYCLE[index % len(STYLE_CYCLE)] if question.rubric_items else "good"
            item = answer_item(question, ANSWERS[style], clock)
            items.append(item)
            styles[question.id] = style
            clock = item.ended_ms + 1000
        async with llm.loaded() as session:
            for run in range(repeats):
                seeded = SeedOffsetSession(session, run_offset(run))
                # Production keeps 2 per interview; here every candidate is rated.
                limit = len(items) if max_count is None else max_count
                follow_ups = await interview.follow_ups(items, seeded, max_count=limit)
                rows.extend(build_followup_rows(name, run, items, styles, follow_ups))
    return rows


async def main(argv: list[str] | None = None) -> None:
    from scripts.interview_quality_questions import load_sets

    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("--sets", nargs="*", default=DEFAULT_SETS)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--job", default=None)
    parser.add_argument(
        "--max-follow-ups",
        type=int,
        default=None,
        help="follow-ups kept per set (default: every candidate, production keeps 2)",
    )
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    add_llm_arguments(parser)
    args = parser.parse_args(argv)

    llm, label, settings = build_llm(args)
    interview = make_interview(llm, settings, rng=random.Random(0))
    rows = await collect_followup_rows(
        load_sets(args.sets), args.repeats, llm, interview, args.job, args.max_follow_ups
    )
    write_csv(args.out_dir / "followup_ratings.csv", SHEET_FIELDS, rows)
    write_json(args.out_dir / "followups.json", {"model": label, "rows": rows})
    print(f"wrote {len(rows)} rows to {args.out_dir / 'followup_ratings.csv'}")


if __name__ == "__main__":
    asyncio.run(main())
