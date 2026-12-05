"""Pre-recording check of the interview demo kit (docs/interview-demo/) with the real local model.

It runs the demo's fixed questions and the answers of `시연 대본.md` through the production
follow-up generation and evaluation, then compares the outcome with what the script expects:
exactly one follow-up, hanging off question 3 (the experience question), asking about
`learning`, and every scored question evaluated. A different outcome is not necessarily a
bug (speech recognition and hardware vary); report the differences to the human.

Takes roughly 3 minutes on an M-series 16GB Mac (follow-ups ~30s, evaluation ~2-3 min).
Needs the local models of README section 5-1.

Exit codes: 0 same as the script, 2 different from the script, 1 the model could not run or
the script file does not fit the questions.

Usage:
  .venv310/bin/python scripts/check_interview_demo.py [--questions PATH] [--script PATH]
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.ai.local_llm import LocalLlm  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.modules.interview.evaluation import InterviewEvaluation  # noqa: E402
from app.modules.interview.fixed_questions import load_fixed_plan  # noqa: E402
from app.modules.interview.questions import PlannedQuestion  # noqa: E402
from scripts.interview_quality_common import answer_item, make_interview  # noqa: E402

DEMO_DIR = Path(__file__).resolve().parents[1] / "docs" / "interview-demo"
DEFAULT_QUESTIONS = DEMO_DIR / "fixed_questions.json"
DEFAULT_SCRIPT = DEMO_DIR / "시연 대본.md"

EXIT_SAME = 0
EXIT_ERROR = 1
EXIT_DIFFERENT = 2

EXPECTED_PARENT_NUMBER = 3
EXPECTED_SUBTYPE = "learning"

_ROUND2_HEADING = "## 2라운드"
_QUESTION_HEADING = re.compile(r"^## 질문 \d+\.")


def parse_demo_script(markdown: str) -> tuple[list[str], str]:
    """Round-1 answers (one per `## 질문 N.` section) and the round-2 answer (quoted block)."""
    head, _, tail = markdown.partition(_ROUND2_HEADING)
    answers: list[str] = []
    lines: list[str] | None = None
    for line in head.splitlines():
        if _QUESTION_HEADING.match(line):
            if lines is not None:
                answers.append(" ".join(lines))
            lines = []
        elif lines is None:
            continue
        elif line.startswith(("---", "## ")):
            answers.append(" ".join(lines))
            lines = None
        elif line.strip() and not line.startswith((">", "`", "#")):
            lines.append(line.strip())
    if lines is not None:
        answers.append(" ".join(lines))
    quoted = [line[2:].strip() for line in tail.splitlines() if line.startswith("> ")]
    return answers, " ".join(quoted)


def compare_with_script(
    question_ids: list[str],
    follow_ups: list[PlannedQuestion],
    evaluation: InterviewEvaluation,
) -> list[str]:
    """Differences (Korean) from the outcome the script expects; empty means the same."""
    diffs: list[str] = []
    if len(follow_ups) != 1:
        diffs.append(f"추가 질문이 {len(follow_ups)}개입니다 (대본: 1개).")
    for fu in follow_ups:
        number = question_ids.index(fu.parent_id) + 1 if fu.parent_id in question_ids else None
        if number != EXPECTED_PARENT_NUMBER:
            diffs.append(
                f"추가 질문이 질문 {number}에 붙었습니다 (대본: 질문 {EXPECTED_PARENT_NUMBER})."
            )
        if fu.subtype != EXPECTED_SUBTYPE:
            diffs.append(f"추가 질문의 빠진 요소가 {fu.subtype}입니다 (대본: {EXPECTED_SUBTYPE}).")
    for item in evaluation.items:
        if item.status not in ("evaluated", "not_scored"):
            diffs.append(
                f"질문 {item.question_id}의 평가 상태가 {item.status}입니다 (대본: evaluated)."
            )
    return diffs


def _print_report(
    question_ids: list[str],
    follow_ups: list[PlannedQuestion],
    evaluation: InterviewEvaluation,
    follow_up_secs: float,
    evaluation_secs: float,
) -> None:
    print("추가 질문:")
    if not follow_ups:
        print("  (없음)")
    for fu in follow_ups:
        number = question_ids.index(fu.parent_id) + 1 if fu.parent_id in question_ids else "?"
        print(f"  질문 {number}에 붙음 / 빠진 요소: {fu.subtype} / {fu.text}")
    print("질문별 평가:")
    for item in evaluation.items:
        number = (
            question_ids.index(item.question_id) + 1 if item.question_id in question_ids else "?"
        )
        score = "-" if item.score is None else f"{item.score:.1f}"
        print(f"  질문 {number}: {item.status}, 점수 {score}")
    print(f"전체 점수: {evaluation.overall_score}")
    print(f"걸린 시간: 추가 질문 {follow_up_secs:.0f}초, 평가 {evaluation_secs:.0f}초")


async def run_check(questions_path: Path, script_text: str) -> int:
    plan = load_fixed_plan(questions_path)
    answers, round2 = parse_demo_script(script_text)
    if len(answers) != len(plan.questions):
        print(
            f"오류: 대본의 1라운드 답변이 {len(answers)}개인데 "
            f"질문은 {len(plan.questions)}개입니다.",
            file=sys.stderr,
        )
        return EXIT_ERROR
    if not round2:
        print(
            "오류: 대본에서 2라운드 답변(> 로 시작하는 인용 블록)을 찾지 못했습니다.",
            file=sys.stderr,
        )
        return EXIT_ERROR

    items = []
    clock = 0
    for question, answer in zip(plan.questions, answers, strict=True):
        item = answer_item(question, answer, clock)
        items.append(item)
        clock = item.ended_ms + 1000

    settings = get_settings()
    llm = LocalLlm(settings)
    interview = make_interview(llm, settings)
    async with llm.loaded() as session:
        started = time.monotonic()
        follow_ups = await interview.follow_ups(items, session)
        follow_up_secs = time.monotonic() - started
        for follow_up in follow_ups:
            item = answer_item(follow_up, round2, clock)
            items.append(item)
            clock = item.ended_ms + 1000
        started = time.monotonic()
        evaluation = await interview.evaluate(items, session)
        evaluation_secs = time.monotonic() - started

    question_ids = [q.id for q in plan.questions]
    _print_report(question_ids, follow_ups, evaluation, follow_up_secs, evaluation_secs)
    diffs = compare_with_script(question_ids, follow_ups, evaluation)
    if not diffs:
        print("결과: 대본과 같음")
        return EXIT_SAME
    print("결과: 대본과 다름")
    for diff in diffs:
        print(f"  - {diff}")
    return EXIT_DIFFERENT


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--questions", type=Path, default=DEFAULT_QUESTIONS)
    parser.add_argument("--script", type=Path, default=DEFAULT_SCRIPT)
    args = parser.parse_args()
    try:
        return asyncio.run(run_check(args.questions, args.script.read_text(encoding="utf-8")))
    except Exception as exc:
        print(f"오류: {exc}", file=sys.stderr)
        print("힌트: 모델 준비는 README 5-1 ③을 확인하세요.", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
