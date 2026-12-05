"""Follow-up question quality rating sheet (plan stage 8).

For each sample document set: plan once, answer the questions, generate the round-2 follow-ups,
and write one row per follow-up: parent question, the answer text, the "missing element" (gap)
the follow-up claims, and columns for a human to mark whether that element is really missing
from the answer and whether the follow-up fits the answer. `is_fallback` is Y when the model's
reply was unusable and the fixed sentence for the gap was used; `rule_gaps` are the gaps found
by the string rules before the model call.

Answer source (--answer-source):
  matched (default)  the model answers every scored question from the set's documents, in a
      style cycle over the scored questions: missing, missing, complete, generic. A "missing"
      answer deliberately leaves out one planted gap (rotating over the question's allowed
      gaps), "complete" covers all allowed gaps, "generic" is the fixed vague text. An unusable
      model answer is retried once, then replaced by the fixed good answer (style "fallback").
      Unscored questions (closing) get the fixed good answer. All answers are written to
      followup_answers.json; --answers-file reuses them (match: set + question text; a question
      without a cached answer is generated), so two models see identical answers.
  fixed              the old behaviour: the fixed texts of experiment_interview.py (ANSWERS
      cycled by STYLE_CYCLE), which are a backend story whatever the question asks.

`planted_gap` is the gap a "missing" answer leaves out. `gap_hit` is Y when the follow-up's
claimed gap equals the planted gap, N when a planted gap exists and differs, empty otherwise.
followups.json holds a `summary` (first run only): per style the number of answers and how many
got a follow-up (few "complete" answers should), plus the gap_hit count for "missing". Only
answers whose question has an allowed gap are `eligible` for a follow-up; `with_follow_up`
can only come from those, so compare it with `eligible`, not `answers`.
Limitation: the same model writes the answers and the follow-ups, so a hit shows that the
follow-up notices the omission the model itself planted, not that it would for a real person.

With --repeats > 1 the follow-ups are generated again on the same plan and answers with seed
offset r * 100 (run 0 = production seeds), since identical seeds would give identical output.
Answers are made once per set, with fixed seeds 42/43.

Usage:
  .venv310/bin/python scripts/interview_quality_followups.py [--sets ...] [--repeats 1]
      [--answer-source matched|fixed] [--answers-file PATH] [--out-dir DIR]
      [--model-path GGUF | --endpoint URL] [--model-label NAME]
"""

from __future__ import annotations

import argparse
import asyncio
import json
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

# What an answer must leave out (missing) or include (complete) for each gap, in plain words.
GAP_LABEL = {
    "own_role": "본인이 직접 맡아서 한 역할",
    "reasoning": "그 방법이나 결정을 고른 이유",
    "result_check": "결과를 어떻게 확인하거나 측정했는지",
    "learning": "그 경험에서 배운 점과 이후 달라진 점",
    "collaboration": "팀원과 의견을 조율하거나 협업한 과정",
    "concrete_example": "실제 사례나 구체적인 장면",
    "expected_result": "그렇게 했을 때 예상되는 결과",
    "core_task": "상황의 핵심 과제가 무엇인지",
    "stakeholders": "먼저 고려해야 할 사람이나 이해관계자",
}
ANSWER_CYCLE = ["missing", "missing", "complete", "generic"]
ANSWER_SEEDS = (42, 43)  # first try / retry; fixed, independent of the follow-up repeat offset
ANSWER_MAX_TOKENS = 400
DOCUMENT_CHARS = 2500
ANSWER_SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
}

CONTEXT_FIELDS = [
    "set",
    "run",
    "parent_id",
    "parent_question",
    "answer_style",
    "answer",
    "planted_gap",
    "claimed_gap",
    "gap_hit",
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
    planted: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    from app.modules.interview.follow_ups import GapType, build_fallback_follow_up, detect_rule_gaps

    by_id = {item.question.id: item for item in items}
    rows = []
    for fu in follow_ups:
        parent = by_id[fu.parent_id]
        fixed = build_fallback_follow_up(parent.question, GapType(fu.subtype)).text
        gap = (planted or {}).get(fu.parent_id, "")
        rows.append(
            {
                "set": name,
                "run": run,
                "parent_id": fu.parent_id,
                "parent_question": parent.question.text,
                "answer_style": styles[fu.parent_id],
                "answer": parent.transcript,
                "planted_gap": gap,
                "claimed_gap": fu.subtype,
                "gap_hit": ("Y" if fu.subtype == gap else "N") if gap else "",
                "rule_gaps": " ".join(g.value for g in detect_rule_gaps(parent)),
                "follow_up": fu.text,
                "answer_quote": fu.source_quote,
                "is_fallback": "Y" if fu.text == fixed else "N",
            }
        )
    return rows


def answer_prompt(
    question: Any, documents: list[Any], job: str | None, style: str, gaps: list[str]
) -> str:
    text = ""
    for document in documents:
        room = DOCUMENT_CHARS - len(text)
        if room <= 0:
            break
        text += document.text[:room] + "\n"
    lines = [
        f"당신은 {job or '개발자'} 직무에 지원한 지원자입니다. 면접 질문에 1인칭으로 답하세요.",
        "말하듯이 4~6문장으로 답하고, 아래 지원 서류에 있는 사실만 사용하세요.",
        f"[지원 서류]\n{text.strip()}",
    ]
    if question.source_quote:
        lines.append(f"[질문 근거 문장]\n{question.source_quote}")
    lines.append(f"[면접 질문]\n{question.text}")
    labels = [GAP_LABEL[g] for g in gaps]
    if style == "missing":
        lines.append(f"다음 내용은 답변에 전혀 언급하지 마세요: {labels[0]}")
    else:
        lines.append("답변에 다음 내용을 각각 반드시 포함하세요: " + "; ".join(labels))
    return "\n\n".join(lines)


async def generate_answer(
    session: Any, question: Any, documents: list[Any], job: str | None, style: str, gaps: list[str]
) -> tuple[str, str]:
    """(style, answer). An unusable model reply twice in a row falls back to the fixed good
    answer with style "fallback"; the run never stops for it."""
    from scripts.experiment_interview import ANSWERS

    prompt = answer_prompt(question, documents, job, style, gaps)
    for seed in ANSWER_SEEDS:
        try:
            raw = await session.complete_json(
                prompt,
                ANSWER_SCHEMA,
                max_tokens=ANSWER_MAX_TOKENS,
                schema_name="followup_answer",
                seed=seed,
            )
            answer = str(raw.get("answer", "")).strip()
        except Exception:  # noqa: BLE001 - a bad reply must not stop the experiment
            answer = ""
        if answer:
            return style, answer
    return "fallback", ANSWERS["good"]


async def matched_answers(
    session: Any,
    name: str,
    documents: list[Any],
    questions: list[Any],
    job: str | None,
    cache: dict[tuple[str, str], dict[str, Any]],
) -> list[dict[str, Any]]:
    """One answer per scored question (style cycle, rotating planted gaps), in plan order.

    A cached answer (same set and question text) is reused as it is; the cycle still advances
    over it so the other questions keep their styles."""
    from app.modules.interview.follow_ups import allowed_gaps
    from scripts.experiment_interview import ANSWERS

    records, scored, missing = [], 0, 0
    for question in questions:
        if not question.rubric_items:
            continue
        style = ANSWER_CYCLE[scored % len(ANSWER_CYCLE)]
        scored += 1
        allowed = [g.value for g in allowed_gaps(question)]
        planted = ""
        if style == "missing":
            if allowed:
                planted = allowed[missing % len(allowed)]
                missing += 1
            else:
                style = "complete"
        cached = cache.get((name, question.text))
        if cached is not None:
            records.append({**cached, "question_id": question.id, "allowed_gaps": allowed})
            continue
        if style == "generic":
            answer = ANSWERS["generic"]
        else:
            gaps = [planted] if planted else allowed
            style, answer = await generate_answer(session, question, documents, job, style, gaps)
            if style == "fallback":
                planted = ""
        records.append(
            {
                "set": name,
                "question_id": question.id,
                "question": question.text,
                "style": style,
                "planted_gap": planted,
                "allowed_gaps": allowed,
                "answer": answer,
            }
        )
    return records


async def collect_followup_rows(
    sets: dict[str, list[Any]],
    repeats: int,
    llm: Any,
    interview: Any,
    job: str | None,
    max_count: int | None = None,
    *,
    answer_source: str = "matched",
    cached_answers: list[dict[str, Any]] | None = None,
    answers_out: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    from app.modules.interview.composition import Composition
    from scripts.experiment_interview import ANSWERS, STYLE_CYCLE
    from scripts.interview_quality_common import answer_item

    cache = {(a["set"], a["question"]): a for a in cached_answers or []}
    rows: list[dict[str, Any]] = []
    for name, documents in sets.items():
        plan = await interview.plan(documents, job, Composition(), [], None)
        async with llm.loaded() as session:
            texts: dict[str, str] = {}
            styles: dict[str, str] = {}
            planted: dict[str, str] = {}
            if answer_source == "matched":
                records = await matched_answers(
                    session, name, documents, plan.questions, job, cache
                )
                for q in plan.questions:  # unscored (closing) questions keep the fixed answer
                    texts[q.id], styles[q.id] = ANSWERS["good"], "good"
                for record in records:
                    qid = record["question_id"]
                    texts[qid], styles[qid] = record["answer"], record["style"]
                    planted[qid] = record["planted_gap"]
                if answers_out is not None:
                    answers_out.extend(records)
            else:
                for index, q in enumerate(plan.questions):
                    style = STYLE_CYCLE[index % len(STYLE_CYCLE)] if q.rubric_items else "good"
                    texts[q.id], styles[q.id] = ANSWERS[style], style
            items, clock = [], 0
            for q in plan.questions:
                item = answer_item(q, texts[q.id], clock)
                items.append(item)
                clock = item.ended_ms + 1000
            for run in range(repeats):
                seeded = SeedOffsetSession(session, run_offset(run))
                # Production keeps 2 per interview; here every candidate is rated.
                limit = len(items) if max_count is None else max_count
                follow_ups = await interview.follow_ups(items, seeded, max_count=limit)
                rows.extend(build_followup_rows(name, run, items, styles, follow_ups, planted))
    return rows


def summarize_followups(
    rows: list[dict[str, Any]], answers: list[dict[str, Any]]
) -> dict[str, dict[str, int]]:
    """How the follow-ups of the first run (production seeds) relate to the answer styles."""
    asked = {(r["set"], r["parent_id"]) for r in rows if r["run"] == 0}
    hits = sum(1 for r in rows if r["run"] == 0 and r["gap_hit"] == "Y")
    summary: dict[str, dict[str, int]] = {}
    for style in ("missing", "complete", "generic"):
        of_style = [a for a in answers if a["style"] == style]
        entry = {
            "answers": len(of_style),
            "eligible": sum(1 for a in of_style if a["allowed_gaps"]),
            "with_follow_up": sum(1 for a in of_style if (a["set"], a["question_id"]) in asked),
        }
        if style == "missing":
            entry["gap_hit"] = hits
        summary[style] = entry
    return summary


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
    parser.add_argument(
        "--answer-source",
        choices=["matched", "fixed"],
        default="matched",
        help="matched: the model answers each question (default); fixed: the old fixed texts",
    )
    parser.add_argument(
        "--answers-file",
        type=Path,
        default=None,
        help="reuse the answers of an earlier followup_answers.json (match: set + question text)",
    )
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    add_llm_arguments(parser)
    args = parser.parse_args(argv)

    llm, label, settings = build_llm(args)
    interview = make_interview(llm, settings, rng=random.Random(0))
    cached = None
    if args.answers_file:
        data = json.loads(args.answers_file.read_text(encoding="utf-8"))
        cached = data["answers"] if isinstance(data, dict) else data
    answers: list[dict[str, Any]] = []
    rows = await collect_followup_rows(
        load_sets(args.sets),
        args.repeats,
        llm,
        interview,
        args.job,
        args.max_follow_ups,
        answer_source=args.answer_source,
        cached_answers=cached,
        answers_out=answers,
    )
    result: dict[str, Any] = {"model": label, "answer_source": args.answer_source}
    if args.answer_source == "matched":
        write_json(args.out_dir / "followup_answers.json", {"model": label, "answers": answers})
        result["summary"] = summarize_followups(rows, answers)
    write_csv(args.out_dir / "followup_ratings.csv", SHEET_FIELDS, rows)
    write_json(args.out_dir / "followups.json", {**result, "rows": rows})
    print(f"wrote {len(rows)} rows to {args.out_dir / 'followup_ratings.csv'}")


if __name__ == "__main__":
    asyncio.run(main())
