"""Development-only: build an InterviewPlan from a JSON file instead of generating questions.

Errors name the file and the question number but never quote question text.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.modules.interview.plan import InterviewPlan
from app.modules.interview.questions import (
    EXPERIENCE,
    JOB,
    CommonCategory,
    PlannedQuestion,
    RubricItem,
)

_SUBTYPES = {
    "common": {c.value for c in CommonCategory},
    "document": {JOB, EXPERIENCE},
}


# InterviewStartData.question_ids accepts at most this many ids.
MAX_QUESTIONS = 50


class FixedQuestionsError(ValueError):
    pass


def load_fixed_plan(path: Path) -> InterviewPlan:
    """Parse `path` into a round-1 plan in file order, with fresh ids on every call."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FixedQuestionsError(
            f"{path}: cannot read as UTF-8 JSON ({type(exc).__name__})"
        ) from None
    items = raw.get("questions") if isinstance(raw, dict) else None
    if not isinstance(items, list) or not items:
        raise FixedQuestionsError(f"{path}: 'questions' must be a non-empty list")
    if len(items) > MAX_QUESTIONS:
        raise FixedQuestionsError(f"{path}: at most {MAX_QUESTIONS} questions are allowed")
    run = uuid4().hex[:8]
    return InterviewPlan(
        questions=[_parse(path, n, item, f"fixed-{run}-{n}") for n, item in enumerate(items, 1)]
    )


def _parse(path: Path, n: int, item: Any, question_id: str) -> PlannedQuestion:
    def bad(reason: str) -> FixedQuestionsError:
        return FixedQuestionsError(f"{path}: question #{n}: {reason}")

    if not isinstance(item, dict):
        raise bad("must be an object")
    kind, subtype, text = item.get("kind"), item.get("subtype"), item.get("text")
    if kind not in _SUBTYPES:
        raise bad("kind must be 'common' or 'document'")
    if subtype not in _SUBTYPES[kind]:
        raise bad(f"unknown subtype for kind '{kind}'")
    if not isinstance(text, str) or not text.strip():
        raise bad("text must be a non-empty string")
    rubric_raw = item.get("rubric_items", [])
    try:
        if not isinstance(rubric_raw, list):
            raise ValueError
        rubric = [RubricItem(r) for r in rubric_raw]
    except ValueError:
        raise bad("rubric_items must be a list of known rubric items") from None
    if subtype == CommonCategory.CLOSING.value and rubric:
        raise bad("closing must have no rubric_items")
    optional: dict[str, str | None] = {}
    for key in ("intent", "source_quote", "bank_id"):
        value = item.get(key)
        if value is not None and not isinstance(value, str):
            raise bad(f"{key} must be a string")
        optional[key] = value
    return PlannedQuestion(
        id=question_id,
        kind=kind,
        subtype=subtype,
        text=text.strip(),
        intent=optional["intent"] or "",
        source_quote=optional["source_quote"],
        rubric_items=rubric,
        bank_id=optional["bank_id"],
    )
