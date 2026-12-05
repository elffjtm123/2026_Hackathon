"""Seams: the pure parts of scripts/check_interview_demo.py (script parsing, outcome judgement)."""

import pytest

from app.modules.interview.evaluation import InterviewEvaluation, ItemEvaluation
from app.modules.interview.follow_ups import GapType
from app.modules.interview.questions import PlannedQuestion
from scripts.check_interview_demo import (
    DEFAULT_QUESTIONS,
    DEFAULT_SCRIPT,
    compare_with_script,
    parse_demo_script,
)

SAMPLE = """# 제목

- 설정

## 질문 1. 자기소개

> 인용된 질문

첫째 줄입니다.
둘째 줄입니다.

## 질문 2. 직무

> 질문

답 하나.

`[멈춤 3초]`

답 둘.

> 메모 줄

---

## 2라운드: 추가 질문

설명 문장.

> 배운 점은 이렇습니다.
> 그래서 이렇게 합니다.

다른 설명.
"""


def test_parse_demo_script_splits_round1_answers_and_round2_answer():
    answers, round2 = parse_demo_script(SAMPLE)
    assert answers == ["첫째 줄입니다. 둘째 줄입니다.", "답 하나. 답 둘."]
    assert round2 == "배운 점은 이렇습니다. 그래서 이렇게 합니다."


def test_real_demo_script_has_six_answers_and_round2():
    answers, round2 = parse_demo_script(DEFAULT_SCRIPT.read_text(encoding="utf-8"))
    assert len(answers) == 6
    assert all(answers)
    assert round2


def test_default_questions_file_exists():
    assert DEFAULT_QUESTIONS.exists()


def _follow_up(parent_id: str, subtype: str) -> PlannedQuestion:
    return PlannedQuestion(
        id="f1", kind="follow_up", subtype=subtype, text="배운 점은요?", parent_id=parent_id
    )


def _evaluation(*statuses: str) -> InterviewEvaluation:
    items = [ItemEvaluation(question_id=f"q{i}", status=s) for i, s in enumerate(statuses)]
    return InterviewEvaluation(
        items=items, overall_score=10.0, summary=None, model="m", elapsed_seconds=1
    )


IDS = ["q1", "q2", "q3", "q4"]


def test_compare_matches_when_one_learning_follow_up_on_question_3():
    fus = [_follow_up("q3", GapType.LEARNING.value)]
    ev = _evaluation("evaluated", "not_scored", "evaluated")
    assert compare_with_script(IDS, fus, ev) == []


@pytest.mark.parametrize(
    "fus, fragment",
    [
        ([], "추가 질문이 0개"),
        ([_follow_up("q3", "learning"), _follow_up("q2", "reasoning")], "추가 질문이 2개"),
        ([_follow_up("q2", "learning")], "질문 2"),
        ([_follow_up("q3", "reasoning")], "reasoning"),
    ],
)
def test_compare_reports_follow_up_differences(fus, fragment):
    diffs = compare_with_script(IDS, fus, _evaluation("evaluated"))
    assert any(fragment in d for d in diffs)


def test_compare_reports_unevaluated_scored_question():
    fus = [_follow_up("q3", "learning")]
    diffs = compare_with_script(IDS, fus, _evaluation("evaluated", "failed", "not_evaluable"))
    assert len(diffs) == 2
    assert "failed" in diffs[0]
