"""Seam: load_fixed_plan (pure loader) and the INTERVIEW_FIXED_QUESTIONS_PATH setting."""

import json
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.modules.interview.fixed_questions import FixedQuestionsError, load_fixed_plan
from app.modules.interview.questions import RubricItem
from app.services.interview_store import InterviewStore
from tests.test_interview_follow_ups import I_ANSWER, FakeSession, answered, interview, reply


def question(**over) -> dict:
    base = {
        "kind": "common",
        "subtype": "self_introduction",
        "text": "자기소개를 해 주세요.",
        "intent": "소개",
        "rubric_items": ["understanding"],
    }
    return {**base, **over}


def write(tmp_path: Path, data: object) -> Path:
    path = tmp_path / "fixed.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def test_valid_file_keeps_order_and_gets_unique_ids(tmp_path) -> None:
    path = write(
        tmp_path,
        {
            "note": "무시",
            "questions": [
                question(bank_id="basic-intro-1"),
                question(
                    kind="document",
                    subtype="job",
                    text="직무 질문",
                    source_quote="근거",
                    rubric_items=["understanding", "reasoning"],
                ),
                question(subtype="closing", text="마무리", rubric_items=[]),
            ],
        },
    )
    plan = load_fixed_plan(path)
    assert [q.text for q in plan.questions] == ["자기소개를 해 주세요.", "직무 질문", "마무리"]
    assert len({q.id for q in plan.questions}) == 3
    first, second, closing = plan.questions
    assert (first.round, first.parent_id, first.bank_id) == (1, None, "basic-intro-1")
    assert second.source_quote == "근거"
    assert second.rubric_items == [RubricItem.UNDERSTANDING, RubricItem.REASONING]
    assert closing.rubric_items == []
    assert plan.warnings == []
    assert {q.id for q in load_fixed_plan(path).questions}.isdisjoint(
        {q.id for q in plan.questions}
    )


@pytest.mark.parametrize(
    ("data", "needle"),
    [
        ({"questions": []}, "questions"),
        ({"questions": "x"}, "questions"),
        (["x"], "questions"),
        ({"questions": [question(), question(kind="follow_up")]}, "#2"),
        ({"questions": [question(subtype="nope")]}, "#1"),
        ({"questions": [question(), question(text="  ")]}, "#2"),
        ({"questions": [question(rubric_items=["bogus"])]}, "#1"),
        ({"questions": [question(subtype="closing", rubric_items=["understanding"])]}, "#1"),
        ({"questions": [question(kind="document", subtype="self_introduction")]}, "#1"),
        ({"questions": ["text"]}, "#1"),
    ],
)
def test_invalid_file_names_file_and_index(tmp_path, data, needle) -> None:
    path = write(tmp_path, data)
    with pytest.raises(FixedQuestionsError) as info:
        load_fixed_plan(path)
    assert str(path) in str(info.value)
    assert needle in str(info.value)


def test_missing_and_malformed_files_raise(tmp_path) -> None:
    with pytest.raises(FixedQuestionsError):
        load_fixed_plan(tmp_path / "absent.json")
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(FixedQuestionsError):
        load_fixed_plan(bad)


def test_error_does_not_echo_question_text(tmp_path) -> None:
    path = write(tmp_path, {"questions": [question(text="비밀문장", subtype="nope")]})
    with pytest.raises(FixedQuestionsError) as info:
        load_fixed_plan(path)
    assert "비밀문장" not in str(info.value)


def test_setting_allowed_in_development_only(tmp_path) -> None:
    common = {"jwt_secret": "test-secret-that-is-definitely-long-enough"}
    Settings(app_env="development", interview_fixed_questions_path=tmp_path / "q.json", **common)
    assert Settings(app_env="production", **common).interview_fixed_questions_path is None
    for env in ("test", "production"):
        with pytest.raises(ValidationError, match="INTERVIEW_FIXED_QUESTIONS_PATH"):
            Settings(
                app_env=env,
                interview_fixed_questions_path=tmp_path / "q.json",
                jwt_secret="x" * 64 + "-prod-secret-value",
            )


def test_more_than_fifty_questions_are_rejected(tmp_path) -> None:
    path = write(tmp_path, {"questions": [question() for _ in range(51)]})
    with pytest.raises(FixedQuestionsError, match="50"):
        load_fixed_plan(path)
    assert len(load_fixed_plan(write(tmp_path, {"questions": [question()] * 50})).questions) == 50


@pytest.mark.parametrize("empty", ["", "   "])
def test_empty_path_means_off(empty, monkeypatch) -> None:
    monkeypatch.setenv("INTERVIEW_FIXED_QUESTIONS_PATH", empty)
    secret = "x" * 64 + "-prod-secret-value"
    for env in ("development", "production"):
        assert Settings(app_env=env, jwt_secret=secret).interview_fixed_questions_path is None


def test_environment_variable_does_not_leak_into_test_settings() -> None:
    settings = Settings(jwt_secret="test-secret-that-is-definitely-long-enough")
    assert settings.interview_fixed_questions_path is None


async def test_fixed_plan_runs_through_round_two(tmp_path) -> None:
    path = write(
        tmp_path,
        {
            "questions": [
                question(
                    kind="document",
                    subtype="experience",
                    rubric_items=["specificity", "reasoning", "learning"],
                ),
                question(
                    kind="document",
                    subtype="experience",
                    text="두번째",
                    rubric_items=["specificity", "reasoning", "learning"],
                ),
                question(subtype="closing", text="마무리", rubric_items=[]),
            ]
        },
    )
    plan = load_fixed_plan(path)
    store = InterviewStore(ttl_seconds=600, max_entries=5)
    interview_id = store.create(plan)
    ids = [q.id for q in plan.questions]
    chosen = store.attach_session(interview_id, uuid4(), ids)
    assert [q.id for q in chosen] == ids
    store.save_items(interview_id, [answered(q, I_ANSWER) for q in chosen])
    items = store.get(interview_id).items
    session = FakeSession({"follow_up": reply("reasoning")})
    children = await interview().follow_ups(items, session)
    assert [c.parent_id for c in children] == ids[:2]  # closing is not scored
    assert [c.id for c in children] == [f"{i}-f" for i in ids[:2]]
    assert len({c.id for c in children} | set(ids)) == 5
