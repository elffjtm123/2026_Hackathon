"""Seams: the stage 8 quality experiment scripts, driven by fakes (no real model is run)."""

import argparse
from pathlib import Path

import pytest

from app.ai.interview_llm import InterviewLlm
from app.modules.interview.evaluation import InterviewEvaluation, ItemEvaluation
from app.modules.interview.follow_ups import GapType, build_fallback_follow_up
from app.modules.interview.plan import InterviewPlan
from app.modules.interview.questions import PlannedQuestion, RubricItem
from scripts import interview_quality_agreement as agreement
from scripts import interview_quality_followups as followups
from scripts import interview_quality_questions as questions
from scripts import interview_quality_stability as stability
from scripts.experiment_interview import ANSWERS
from scripts.interview_quality_common import (
    RemoteLlm,
    SeedOffsetLlm,
    SeedOffsetSession,
    add_llm_arguments,
    answer_item,
    build_llm,
    evaluation_timeout_for,
    load_samples,
    read_csv,
    write_csv,
)
from tests.test_interview_llm import FakeLlm, FakeSession

# ---------------------------------------------------------------- common


async def test_seed_offset_session_adds_the_offset_to_first_try_and_retry_seeds() -> None:
    fake = FakeSession({"x": {}})
    session = SeedOffsetSession(fake, 200)
    await session.complete_json("p", {}, max_tokens=1, schema_name="x")
    await session.complete_json("p", {}, max_tokens=1, schema_name="x", seed=43)
    assert fake.seeds == [242, 243]  # 42 + 200, 43 + 200


async def test_seed_offset_llm_wraps_the_session_it_loads() -> None:
    fake = FakeSession({"x": {}})
    async with SeedOffsetLlm(FakeLlm(fake), 100).loaded() as session:
        await session.complete_json("p", {}, max_tokens=1, schema_name="x")
    assert fake.seeds == [142]


def test_csv_is_utf8_with_bom_and_round_trips_korean(tmp_path: Path) -> None:
    path = tmp_path / "out.csv"
    write_csv(path, ["a", "b"], [{"a": "질문, 하나", "b": None}])
    assert path.read_bytes().startswith(b"\xef\xbb\xbf")
    assert read_csv(path) == [{"a": "질문, 하나", "b": ""}]


def test_model_path_option_overrides_the_settings_without_code_changes() -> None:
    args = argparse.Namespace(
        server_path=None, model_path="models/Kanana-2-3B.gguf", endpoint=None, model_label=None
    )
    llm, label, settings = build_llm(args)
    assert label == "Kanana-2-3B.gguf"
    assert llm.settings.summary_model_path == "models/Kanana-2-3B.gguf"
    assert settings.summary_model_path == "models/Kanana-2-3B.gguf"


def test_endpoint_option_uses_a_running_server() -> None:
    args = argparse.Namespace(
        server_path=None, model_path=None, endpoint="http://127.0.0.1:8080/", model_label="kanana"
    )
    llm, label, _ = build_llm(args)
    assert isinstance(llm, RemoteLlm)
    assert (label, llm.endpoint) == ("kanana", "http://127.0.0.1:8080")


def test_builtin_samples_cover_five_questions_by_four_levels_with_unique_ids() -> None:
    samples = load_samples(None)
    assert len(samples) == 20
    assert len({s.id for s in samples}) == 20
    assert {s.level for s in samples} == {"high", "mid", "generic", "off_topic"}
    assert all(s.question.id == s.id and s.question.rubric_items for s in samples)


# ---------------------------------------------------------------- question sheet


class FakeInterview:
    def __init__(self, run: int) -> None:
        self.run = run

    async def plan(self, documents, job, composition, exclude, progress):
        common = PlannedQuestion("c-1", "common", "motivation", "지원 동기는 무엇인가요?")
        doc = PlannedQuestion(
            "doc-1",
            "document",
            "job",
            f"run {self.run}: FastAPI를 고른 이유는 무엇인가요?",
            intent="기술 선택 근거",
            source_quote="FastAPI로 서버를 만들었습니다.",
            rubric_items=[RubricItem.UNDERSTANDING, RubricItem.REASONING],
        )
        return InterviewPlan([common, doc], ["few_materials"])


async def test_question_sheet_has_one_row_per_document_question_and_blank_rating_columns() -> None:
    made: list[int] = []

    def interview_for_run(run: int) -> FakeInterview:
        made.append(run)
        return FakeInterview(run)

    rows, raw = await questions.collect_question_rows(
        {"a_set": [], "b_set": []}, 3, interview_for_run, None
    )
    assert made == [0, 1, 2, 0, 1, 2]  # each repeat gets its own run index (seed offset)
    assert len(rows) == 6 and len(raw) == 6
    row = rows[1]
    assert (row["set"], row["run"], row["type"]) == ("a_set", 1, "job")
    assert row["source_quote"] == "FastAPI로 서버를 만들었습니다."
    assert row["rubric_items"] == "understanding reasoning"
    assert row["plan_warnings"] == "few_materials"
    assert all(row.get(field) in (None, "") for field in questions.RATING_FIELDS)
    assert list(row) == questions.CONTEXT_FIELDS  # rating columns are added by write_csv


async def test_common_questions_are_included_only_on_request() -> None:
    rows, _ = await questions.collect_question_rows(
        {"s": []}, 1, FakeInterview, None, include_common=True
    )
    assert [r["type"] for r in rows] == ["common/motivation", "job"]


# ---------------------------------------------------------------- follow-up sheet


def test_follow_up_rows_show_parent_answer_gap_and_flag_the_fixed_sentence() -> None:
    parent = PlannedQuestion(
        "q1",
        "document",
        "experience",
        "맡은 역할은 무엇인가요?",
        rubric_items=[RubricItem.SPECIFICITY, RubricItem.REASONING, RubricItem.LEARNING],
    )
    item = answer_item(
        parent, "우리 팀은 서버를 만들고 배포해서 결과가 좋았습니다 정말 열심히 했습니다"
    )
    fixed = build_fallback_follow_up(parent, GapType.REASONING)
    modelled = PlannedQuestion(
        "q1-f",
        "follow_up",
        "own_role",
        "서버를 만들 때 본인이 한 부분은 무엇이었나요?",
        source_quote="서버를 만들고 배포해서",
        parent_id="q1",
        round=2,
    )
    rows = followups.build_followup_rows("s", 0, [item], {"q1": "generic"}, [modelled, fixed])
    assert [r["is_fallback"] for r in rows] == ["N", "Y"]
    first = rows[0]
    assert first["parent_question"] == "맡은 역할은 무엇인가요?"
    assert first["answer"] == item.transcript
    assert first["claimed_gap"] == "own_role"
    assert first["answer_quote"] == "서버를 만들고 배포해서"
    assert first["rule_gaps"] == "own_role"  # "우리" without "제가"
    assert first["answer_style"] == "generic"


# ---------------------------------------------------------------- grading stability


def test_summarize_grades_reports_distribution_std_and_pairwise_agreement() -> None:
    stats = stability.summarize_grades([3, 3, 4, 3, None])
    assert stats["n_valid"] == 4
    assert stats["distribution"] == {"3": 3, "4": 1}
    assert stats["mean"] == 3.25
    assert stats["std"] == 0.5  # sample std of 3, 3, 4, 3
    assert stats["exact_agreement"] == 0.5  # 3 equal pairs of 6
    assert stats["mode_share"] == 0.75
    assert stability.summarize_grades([None, None])["std"] is None


class SeedSensitiveSession(FakeSession):
    """Grades 0 or 1 (valid without a quote) depending on the seed, like a sampled model."""

    async def complete_json(
        self, prompt, schema, *, max_tokens, on_delta=None, schema_name="x", seed=42
    ):
        self.seeds.append(seed)
        if schema_name == "summary":
            return {"overview": "o", "strengths": ["a"], "improvements": ["b"], "next_goals": ["c"]}
        grade = (seed // 100) % 2
        entry = {
            "grade": grade,
            "evidence_quote": "",
            "evidence_source": "main",
            "reason": "r",
            "improvement": "i",
        }
        return {key: entry for key in schema["required"]}


async def test_stability_repeats_use_different_seeds_so_grades_can_differ() -> None:
    fake = SeedSensitiveSession({})
    llm = FakeLlm(fake)
    interview = InterviewLlm(llm)
    samples = [s for s in load_samples(None) if s.id == "problem_solving-generic"]
    result = await stability.run_stability(samples, 4, llm, interview)
    assert result["seed_offsets"] == [0, 100, 200, 300]
    assert sorted(set(fake.seeds)) == [42, 142, 242, 342]  # run 0 = production seeds
    (case,) = result["cases"]
    assert set(case["items"]) == {"specificity", "reasoning", "learning"}
    reasoning = case["items"]["reasoning"]
    assert reasoning["grades"] == [0, 1, 0, 1]
    assert reasoning["exact_agreement"] == pytest.approx(1 / 3, abs=0.001)
    rows = stability.csv_rows(result)
    assert len(rows) == 3 and rows[0]["grades"] == "0 1 0 1"


# ---------------------------------------------------------------- statistics


def test_quadratic_weighted_kappa_matches_hand_computed_values() -> None:
    kappa = agreement.quadratic_weighted_kappa
    assert kappa([0, 1, 2, 3, 4], [0, 1, 2, 3, 4]) == pytest.approx(1.0)
    assert kappa([0, 0, 4, 4], [4, 4, 0, 0]) == pytest.approx(-1.0)
    # worked by hand: 1 - (1/16) / (56 / 64)
    assert kappa([0, 1, 2, 3], [0, 1, 2, 4]) == pytest.approx(0.928571, abs=1e-5)
    assert kappa([2, 2, 2], [2, 2, 2]) is None  # no variation: undefined


def test_spearman_uses_average_ranks_for_ties() -> None:
    assert agreement.spearman([1, 2, 3, 4], [10, 20, 30, 40]) == pytest.approx(1.0)
    assert agreement.spearman([1, 2, 3], [3, 2, 1]) == pytest.approx(-1.0)
    # ranks [1, 2.5, 2.5, 4] vs [1, 3, 2, 4]: 4.5 / sqrt(4.5 * 5)
    assert agreement.spearman([1, 2, 2, 3], [1, 3, 2, 4]) == pytest.approx(0.948683, abs=1e-5)
    assert agreement.spearman([1, 1, 1], [1, 2, 3]) is None


# ---------------------------------------------------------------- agreement forms


def test_prepare_writes_blinded_forms_in_different_orders_and_a_separate_key(
    tmp_path: Path,
) -> None:
    key = agreement.prepare(load_samples(None), tmp_path, 20, seed=7)
    form_a, form_b = read_csv(tmp_path / "rater_A.csv"), read_csv(tmp_path / "rater_B.csv")
    assert len(form_a) == len(form_b) == len(key) == 20
    header = (tmp_path / "rater_A.csv").read_text(encoding="utf-8-sig").splitlines()[0]
    assert header.split(",") == agreement.FORM_FIELDS
    assert sorted(r["sample_id"] for r in form_a) == [f"S{n:02d}" for n in range(1, 21)]
    assert [r["sample_id"] for r in form_a] != [r["sample_id"] for r in form_b]
    text = (tmp_path / "rater_A.csv").read_text(encoding="utf-8-sig")
    assert "off_topic" not in text and "problem_solving" not in text  # level and source hidden
    assert all(r[f"grade_{n}"] == "" for r in form_a for n in agreement.ITEM_NAMES)
    assert (tmp_path / "key.json").is_file()
    assert "[grade_reasoning]" in (tmp_path / "rubric_guide.txt").read_text(encoding="utf-8")


async def test_model_step_grades_every_sample_in_the_raters_format(tmp_path: Path) -> None:
    key = agreement.prepare(load_samples(None)[:3], tmp_path, 20, seed=1)
    llm = FakeLlm(SeedSensitiveSession({}))
    rows, detail = await agreement.grade_with_model(key, llm, InterviewLlm(llm))
    assert detail["warnings"] == []
    assert [r["sample_id"] for r in rows] == [k["sample_id"] for k in key]
    first = rows[0]
    graded = [n for n in agreement.ITEM_NAMES if first[f"grade_{n}"] != ""]
    assert graded and set(graded) == set(first["applicable_items"].split())
    assert detail["samples"][0]["status"] == "evaluated"


def write_form(path: Path, grades: list[object], extra: dict[str, object] | None = None) -> None:
    rows = []
    for number, grade in enumerate(grades, 1):
        row = {
            "sample_id": f"S{number:02d}",
            "question": "q",
            "applicable_items": "understanding",
            "answer": "a",
            "grade_understanding": grade,
        }
        rows.append(row | (extra or {}))
    write_csv(path, agreement.FORM_FIELDS, rows)


def test_analyze_computes_pair_statistics_from_filled_forms(tmp_path: Path) -> None:
    write_form(tmp_path / "a.csv", [0, 1, 2, 3])
    write_form(tmp_path / "b.csv", [0, 1, 2, 4])
    write_form(tmp_path / "m.csv", [0, 1, 2, 3])
    result = agreement.analyze(
        {"A": tmp_path / "a.csv", "B": tmp_path / "b.csv", "model": tmp_path / "m.csv"}
    )
    ab = result["pairs"]["A-B"]
    assert ab["item_grades"] == {
        "n": 4,
        "exact_agreement": 0.75,
        "within_one": 1.0,
        "qwk": 0.929,
        "spearman": 1.0,
    }
    assert ab["per_item"]["understanding"]["n"] == 4
    assert ab["question_scores"]["mean_abs_diff"] == 1.25  # one sample differs by 5 points
    assert result["pairs"]["A-model"]["item_grades"]["qwk"] == 1.0
    assert "human_mean-model" in result
    assert {r["pair"] for r in agreement.csv_rows(result)} >= {"A-B", "B-model"}


def test_analyze_skips_blank_cells_ignores_inapplicable_grades_and_rejects_bad_grades(
    tmp_path: Path,
) -> None:
    write_form(tmp_path / "a.csv", [0, 1, 2, 3], {"grade_reasoning": 2})
    write_form(tmp_path / "b.csv", [0, "", 2, 3])
    result = agreement.analyze({"A": tmp_path / "a.csv", "B": tmp_path / "b.csv"})
    assert result["pairs"]["A-B"]["item_grades"]["n"] == 3
    assert any("grade_reasoning" in w or "reasoning" in w for w in result["warnings"])
    write_form(tmp_path / "bad.csv", [0, 1, 7, 3])
    with pytest.raises(ValueError, match="outside 0-4"):
        agreement.analyze({"A": tmp_path / "a.csv", "B": tmp_path / "bad.csv"})


# ---------------------------------------------------------------- review fixes


def test_evaluation_timeout_scales_with_the_sample_count_unless_given() -> None:
    assert evaluation_timeout_for(None, 3) == 600  # never below the production budget
    assert evaluation_timeout_for(None, 20) == 1200  # 60 s per sample
    assert evaluation_timeout_for(90, 20) == 90


class TimedOutInterview:
    """Evaluates the first sample, then runs out of time for the rest."""

    async def evaluate(self, items, session, on_progress=None):
        done = ItemEvaluation(items[0].question.id, "evaluated")
        late = [ItemEvaluation(i.question.id, "failed") for i in items[1:]]
        return InterviewEvaluation(
            [done, *late],
            None,
            None,
            "m",
            1.0,
            ["evaluation_timeout"],  # type: ignore[arg-type]
        )


async def test_stability_marks_timed_out_cells_distinctly_and_records_warnings() -> None:
    samples = [s for s in load_samples(None) if s.id.startswith("weakness-")][:2]
    llm = FakeLlm(FakeSession({}))
    result = await stability.run_stability(samples, 2, llm, TimedOutInterview())
    assert result["run_warnings"] == [["evaluation_timeout"], ["evaluation_timeout"]]
    late = result["cases"][1]["items"]["specificity"]
    assert late["cells"] == ["T", "T"] and late["n_valid"] == 0
    first = result["cases"][0]["items"]["specificity"]
    assert first["cells"] == ["x", "x"]  # evaluated but evidence invalid: not a timeout
    rows = stability.csv_rows(result)
    assert {r["grades"] for r in rows if r["case_id"] == samples[1].id} == {"T T"}


async def test_model_detail_records_evaluation_warnings(tmp_path: Path) -> None:
    key = agreement.prepare(load_samples(None)[:2], tmp_path, 20, seed=1)
    llm = FakeLlm(FakeSession({}))
    rows, detail = await agreement.grade_with_model(key, llm, TimedOutInterview())
    assert detail["warnings"] == ["evaluation_timeout"]
    assert detail["samples"][1]["status"] == "failed"
    assert all(r[f"grade_{n}"] == "" for r in rows[1:] for n in agreement.ITEM_NAMES)


def test_rater_forms_show_intent_and_source_quote_but_stay_blinded(tmp_path: Path) -> None:
    agreement.prepare(load_samples(None), tmp_path, 20, seed=3)
    assert {"intent", "source_quote"} <= set(agreement.FORM_FIELDS)
    rows = read_csv(tmp_path / "rater_A.csv")
    assert all(r["intent"] for r in rows)  # bank questions carry an intent
    assert "level" not in agreement.FORM_FIELDS


def test_prepare_refuses_to_overwrite_existing_forms_without_force(tmp_path: Path) -> None:
    agreement.prepare(load_samples(None), tmp_path, 20, seed=1)
    before = (tmp_path / "key.json").read_text(encoding="utf-8")
    with pytest.raises(FileExistsError, match="--force"):
        agreement.prepare(load_samples(None), tmp_path, 20, seed=2)
    assert (tmp_path / "key.json").read_text(encoding="utf-8") == before
    agreement.prepare(load_samples(None), tmp_path, 20, seed=2, force=True)
    assert (tmp_path / "key.json").read_text(encoding="utf-8") != before


def test_read_csv_explains_how_to_save_a_non_utf8_file(tmp_path: Path) -> None:
    path = tmp_path / "cp949.csv"
    path.write_bytes("sample_id,answer\nS01,한글 답변\n".encode("cp949"))
    with pytest.raises(ValueError, match="CSV UTF-8"):
        read_csv(path)


def test_endpoint_and_model_path_are_mutually_exclusive() -> None:
    parser = argparse.ArgumentParser()
    add_llm_arguments(parser)
    with pytest.raises(SystemExit):
        parser.parse_args(["--endpoint", "http://x", "--model-path", "m.gguf"])
    assert parser.parse_args(["--endpoint", "http://x"]).endpoint == "http://x"


def test_kappa_is_zero_for_a_constant_rater_and_undefined_only_when_both_are_constant() -> None:
    assert agreement.quadratic_weighted_kappa([2, 2, 2], [0, 1, 2]) == pytest.approx(0.0)
    assert agreement.quadratic_weighted_kappa([2, 2], [2, 2]) is None


def test_analyze_warns_about_blank_applicable_cells(tmp_path: Path) -> None:
    write_form(tmp_path / "a.csv", [0, 1, 2, 3])
    write_form(tmp_path / "m.csv", [0, "", "", 3])
    result = agreement.analyze({"A": tmp_path / "a.csv", "model": tmp_path / "m.csv"})
    assert any("m.csv" in w and "2" in w and "blank" in w for w in result["warnings"])
    assert not any(w.startswith("a.csv") for w in result["warnings"])


class RecordingInterview:
    def __init__(self) -> None:
        self.max_count: int | None = -1

    async def plan(self, documents, job, composition, exclude, progress):
        qs = [
            PlannedQuestion(
                f"doc-{n}",
                "document",
                "experience",
                "역할은?",
                rubric_items=[RubricItem.SPECIFICITY],
            )
            for n in range(1, 5)
        ]
        return InterviewPlan(qs, [])

    async def follow_ups(self, items, session, *, max_count=None):
        self.max_count = max_count
        return []


async def test_followup_sheet_asks_for_every_candidate_not_just_two_per_set() -> None:
    interview = RecordingInterview()
    await followups.collect_followup_rows({"s": []}, 1, FakeLlm(FakeSession({})), interview, None)
    assert interview.max_count == 4  # number of answered questions
    await followups.collect_followup_rows(
        {"s": []}, 1, FakeLlm(FakeSession({})), interview, None, max_count=2
    )
    assert interview.max_count == 2


# ---------------------------------------------------------------- matched answers

SCORED = [RubricItem.SPECIFICITY, RubricItem.REASONING, RubricItem.LEARNING]
# allowed gaps for SCORED, in priority order: own_role, learning, reasoning, concrete_example


class MatchedInterview:
    """Plans five scored questions and a closing one; follow-ups claim the gap given per id."""

    def __init__(self, claims: dict[str, GapType] | None = None) -> None:
        self.claims = claims or {}
        self.seen_items: list = []

    async def plan(self, documents, job, composition, exclude, progress):
        qs = [
            PlannedQuestion(
                f"doc-{n}", "document", "experience", f"{n}번 질문은?", rubric_items=SCORED
            )
            for n in range(1, 6)
        ]
        qs.append(PlannedQuestion("closing", "common", "closing", "마지막으로 하실 말씀은?"))
        return InterviewPlan(qs, [])

    async def follow_ups(self, items, session, *, max_count=None):
        self.seen_items = items
        by_id = {i.question.id: i for i in items}
        return [
            PlannedQuestion(
                f"{pid}-f", "follow_up", gap.value, "추가 질문?", parent_id=pid, round=2
            )
            for pid, gap in self.claims.items()
            if pid in by_id
        ]


def answer_session(*answers: str) -> FakeSession:
    return FakeSession({"followup_answer": [{"answer": a} for a in answers]})


async def run_matched(interview, session, **kwargs):
    answers: list[dict] = []
    rows = await followups.collect_followup_rows(
        {"s": []},
        1,
        FakeLlm(session),
        interview,
        "백엔드 개발자",
        answers_out=answers,
        **kwargs,
    )
    return rows, answers


async def test_matched_answers_cycle_styles_and_rotate_planted_gaps_over_scored_questions() -> None:
    interview = MatchedInterview()
    session = answer_session("a1", "a2", "a3", "a5")
    _, answers = await run_matched(interview, session)
    assert [(a["question_id"], a["style"], a["planted_gap"]) for a in answers] == [
        ("doc-1", "missing", "own_role"),
        ("doc-2", "missing", "learning"),
        ("doc-3", "complete", ""),
        ("doc-4", "generic", ""),
        ("doc-5", "missing", "reasoning"),  # third missing answer: allowed[2]
    ]
    assert session.count("followup_answer") == 4  # generic reuses the fixed text
    prompts = [p for _, p in session.calls]
    label = followups.GAP_LABEL
    assert label[GapType.OWN_ROLE] in prompts[0] and label[GapType.LEARNING] in prompts[1]
    assert all(label[g] in prompts[2] for g in (GapType.OWN_ROLE, GapType.CONCRETE_EXAMPLE))
    assert [a["answer"] for a in answers][:3] == ["a1", "a2", "a3"]
    # the closing question is not generated; it still gets an answer so follow_ups input is valid
    texts = {i.question.id: i.transcript for i in interview.seen_items}
    assert set(texts) == {"doc-1", "doc-2", "doc-3", "doc-4", "doc-5", "closing"}
    assert texts["doc-4"] == ANSWERS["generic"]


def test_gap_hit_is_y_n_or_empty() -> None:
    qs = [
        PlannedQuestion("q1", "document", "experience", "질문 하나", rubric_items=SCORED),
        PlannedQuestion("q2", "document", "experience", "질문 둘", rubric_items=SCORED),
    ]
    items = [answer_item(q, "답변입니다 " * 3) for q in qs]
    fus = [
        PlannedQuestion("a", "follow_up", "own_role", "x", parent_id="q1", round=2),
        PlannedQuestion("b", "follow_up", "learning", "x", parent_id="q1", round=2),
        PlannedQuestion("c", "follow_up", "learning", "x", parent_id="q2", round=2),
    ]
    rows = followups.build_followup_rows(
        "s",
        0,
        items,
        {"q1": "missing", "q2": "complete"},
        fus,
        planted={"q1": "own_role"},
    )
    assert [(r["planted_gap"], r["gap_hit"]) for r in rows] == [
        ("own_role", "Y"),
        ("own_role", "N"),
        ("", ""),
    ]


async def test_cached_answers_are_reused_without_calling_the_model() -> None:
    first_session = answer_session("a1", "a2", "a3", "a5")
    _, saved = await run_matched(MatchedInterview(), first_session)
    # drop the cached answer of doc-3: only that question is generated again
    cached = [a for a in saved if a["question_id"] != "doc-3"]
    session = answer_session("new complete")
    _, answers = await run_matched(MatchedInterview(), session, cached_answers=cached)
    assert session.count("followup_answer") == 1
    assert [a["answer"] for a in answers] == ["a1", "a2", "new complete", ANSWERS["generic"], "a5"]
    _, again = await run_matched(MatchedInterview(), answer_session(), cached_answers=answers)
    assert [a["answer"] for a in again] == [a["answer"] for a in answers]


async def test_empty_model_answer_is_retried_then_falls_back_without_stopping_the_run() -> None:
    session = answer_session("", "다시 쓴 답변", "", "", "a3", "a5")
    interview = MatchedInterview({"doc-2": GapType.OWN_ROLE})
    rows, answers = await run_matched(interview, session)
    assert answers[0]["style"] == "missing" and answers[0]["answer"] == "다시 쓴 답변"
    assert session.seeds[:2] == [42, 43]  # retry uses another seed
    assert (answers[1]["style"], answers[1]["answer"]) == ("fallback", ANSWERS["good"])
    assert answers[1]["planted_gap"] == ""  # nothing was deliberately left out
    assert [r["answer_style"] for r in rows] == ["fallback"]
    assert rows[0]["gap_hit"] == ""


async def test_fixed_answer_source_keeps_the_old_style_cycle_and_never_calls_the_model() -> None:
    session = FakeSession({})
    interview = MatchedInterview({"doc-1": GapType.OWN_ROLE, "doc-2": GapType.OWN_ROLE})
    rows, answers = await run_matched(interview, session, answer_source="fixed")
    assert session.calls == [] and answers == []
    assert [(r["answer_style"], r["answer"], r["planted_gap"]) for r in rows] == [
        ("good", ANSWERS["good"], ""),
        ("generic", ANSWERS["generic"], ""),
    ]


def test_summary_counts_follow_ups_and_gap_hits_per_answer_style() -> None:
    answers = [
        {
            "set": "s",
            "question_id": "q1",
            "style": "missing",
            "planted_gap": "own_role",
            "allowed_gaps": ["own_role"],
        },
        {
            "set": "s",
            "question_id": "q2",
            "style": "missing",
            "planted_gap": "learning",
            "allowed_gaps": ["learning"],
        },
        {
            "set": "s",
            "question_id": "q3",
            "style": "complete",
            "planted_gap": "",
            "allowed_gaps": ["own_role"],
        },
        {
            "set": "s",
            "question_id": "q4",
            "style": "complete",
            "planted_gap": "",
            "allowed_gaps": [],
        },
        {
            "set": "s",
            "question_id": "q5",
            "style": "generic",
            "planted_gap": "",
            "allowed_gaps": ["own_role"],
        },
    ]
    rows = [
        {"set": "s", "run": 0, "parent_id": "q1", "gap_hit": "Y"},
        {"set": "s", "run": 0, "parent_id": "q3", "gap_hit": ""},
        {"set": "s", "run": 1, "parent_id": "q2", "gap_hit": "N"},  # repeats are not counted
    ]
    assert followups.summarize_followups(rows, answers) == {
        "missing": {"answers": 2, "eligible": 2, "with_follow_up": 1, "gap_hit": 1},
        "complete": {"answers": 2, "eligible": 1, "with_follow_up": 1},
        "generic": {"answers": 1, "eligible": 1, "with_follow_up": 0},
    }
