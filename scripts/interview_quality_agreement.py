"""Human agreement: blinded rating forms and agreement statistics (plan stage 8).

Three steps (subcommands):

  prepare  Write `rater_A.csv` and `rater_B.csv` (the same ~20 question+answer samples in a
           different random order, opaque ids S01.., empty grade columns), `rubric_guide.txt`
           (the section 5 rubric the model uses, so humans and model share one standard) and
           `key.json` (id -> source sample, intended level, question data). Give raters only the
           CSVs and the guide; keep key.json and model files away from them.
  model    Grade the same samples with the model (production seeds, one call per sample, same
           prompt as the interview) and write `model_grades.csv` in the raters' format plus
           `model_detail.json` (evidence and reasons, shown to humans only after they finish).
  analyze  From the three filled CSVs compute, for rater pairs A-B, A-model, B-model, quadratic
           weighted Cohen's kappa (grades 0-4), Spearman rank correlation, exact and within-one
           agreement on item grades (overall and per rubric item) and on question scores
           (0-20, only samples graded on every applicable item), plus mean-of-humans vs model.
           Blank cells are skipped (an item the model could not grade, or a rater skipped);
           grades given for items that are not applicable are ignored and listed.

Kappa and Spearman are plain Python (no scipy/sklearn needed). A statistic is null when it is
undefined: Spearman needs 2+ pairs and variation in both raters; kappa is 0.0 when only one rater
is constant and undefined only when both use the same single grade. Blank cells (also the
model's, when the call failed or timed out) are listed in `warnings`.

Usage:
  .venv310/bin/python scripts/interview_quality_agreement.py prepare [--samples FILE] [--count 20]
  .venv310/bin/python scripts/interview_quality_agreement.py model
      [--model-path GGUF | --endpoint URL] [--model-label NAME]
  .venv310/bin/python scripts/interview_quality_agreement.py analyze --rater-a FILE --rater-b FILE
      [--model-grades FILE]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import random
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.interview_quality_common import (  # noqa: E402
    DEFAULT_OUT,
    ITEM_ORDER,
    AnswerSample,
    add_evaluation_timeout_argument,
    add_llm_arguments,
    answer_item,
    build_llm,
    evaluation_timeout_for,
    load_samples,
    make_interview,
    read_csv,
    write_csv,
    write_json,
)

MAX_GRADE = 4
ITEM_NAMES = [i.value for i in ITEM_ORDER]
FORM_FIELDS = [
    "sample_id",
    "question",
    "intent",
    "source_quote",
    "applicable_items",
    "answer",
    *[f"grade_{name}" for name in ITEM_NAMES],
    "comment",
]


# ------------------------------------------------------------------ statistics


def quadratic_weighted_kappa(
    a: Sequence[int], b: Sequence[int], max_grade: int = MAX_GRADE
) -> float | None:
    """Cohen's kappa with weights (i-j)^2 / max_grade^2 over grades 0..max_grade."""
    if len(a) != len(b):
        raise ValueError("rating lists differ in length")
    n = len(a)
    if n == 0:
        return None
    size = max_grade + 1
    observed = [[0.0] * size for _ in range(size)]
    for x, y in zip(a, b, strict=True):
        observed[x][y] += 1
    row = [sum(observed[i]) for i in range(size)]
    col = [sum(observed[i][j] for i in range(size)) for j in range(size)]
    num = den = 0.0
    for i in range(size):
        for j in range(size):
            weight = (i - j) ** 2 / max_grade**2
            num += weight * observed[i][j]
            den += weight * row[i] * col[j] / n
    if den == 0:
        return None  # both raters used the same single grade: kappa is undefined
    return 1 - num / den


def _ranks(values: Sequence[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    start = 0
    while start < len(order):
        end = start
        while end + 1 < len(order) and values[order[end + 1]] == values[order[start]]:
            end += 1
        for k in range(start, end + 1):
            ranks[order[k]] = (start + end) / 2 + 1  # average rank for ties
        start = end + 1
    return ranks


def spearman(a: Sequence[float], b: Sequence[float]) -> float | None:
    """Pearson correlation of the average ranks."""
    if len(a) != len(b):
        raise ValueError("rating lists differ in length")
    if len(a) < 2:
        return None
    ra, rb = _ranks(a), _ranks(b)
    mean_a, mean_b = sum(ra) / len(ra), sum(rb) / len(rb)
    cov = sum((x - mean_a) * (y - mean_b) for x, y in zip(ra, rb, strict=True))
    var_a = sum((x - mean_a) ** 2 for x in ra)
    var_b = sum((y - mean_b) ** 2 for y in rb)
    if var_a == 0 or var_b == 0:
        return None
    return cov / math.sqrt(var_a * var_b)


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 3)


def compare(a: Sequence[float], b: Sequence[float], *, integer: bool) -> dict[str, Any]:
    n = len(a)
    result: dict[str, Any] = {"n": n}
    if integer:
        result["exact_agreement"] = (
            _round(sum(x == y for x, y in zip(a, b, strict=True)) / n) if n else None
        )
        result["within_one"] = (
            _round(sum(abs(x - y) <= 1 for x, y in zip(a, b, strict=True)) / n) if n else None
        )
        result["qwk"] = _round(quadratic_weighted_kappa([int(x) for x in a], [int(y) for y in b]))
    else:
        result["mean_abs_diff"] = (
            _round(sum(abs(x - y) for x, y in zip(a, b, strict=True)) / n) if n else None
        )
    result["spearman"] = _round(spearman(a, b))
    return result


# ------------------------------------------------------------------ reading filled forms


def read_ratings(
    path: Path, warnings: list[str]
) -> tuple[dict[tuple[str, str], int], dict[str, list[str]]]:
    """({(sample_id, item): grade}, {sample_id: applicable items}) from a filled CSV."""
    ratings: dict[tuple[str, str], int] = {}
    applicable: dict[str, list[str]] = {}
    for row in read_csv(path):
        sample_id = row["sample_id"].strip()
        items = row["applicable_items"].split()
        applicable[sample_id] = items
        for name in ITEM_NAMES:
            cell = row.get(f"grade_{name}", "").strip()
            if not cell:
                continue
            try:
                grade = int(cell)
            except ValueError:
                raise ValueError(
                    f"{path.name}: {sample_id} {name}: grade {cell!r} is not an integer"
                ) from None
            if not 0 <= grade <= MAX_GRADE:
                raise ValueError(
                    f"{path.name}: {sample_id} {name}: grade {grade} is outside 0-{MAX_GRADE}"
                )
            if name not in items:
                warnings.append(f"{path.name}: {sample_id} {name} is not applicable, ignored")
                continue
            ratings[(sample_id, name)] = grade
    blank = sum(1 for sid, items in applicable.items() for n in items if (sid, n) not in ratings)
    if blank:
        warnings.append(
            f"{path.name}: {blank} applicable cells are blank (skipped by every statistic; for "
            "the model: failed, timed out, or invalid evidence, see model_detail.json)"
        )
    return ratings, applicable


def question_scores(
    ratings: dict[tuple[str, str], int], applicable: dict[str, list[str]]
) -> dict[str, float]:
    """Section 5 question score 0-20 for samples graded on every applicable item."""
    scores = {}
    for sample_id, items in applicable.items():
        grades = [ratings.get((sample_id, name)) for name in items]
        if items and all(g is not None for g in grades):
            scores[sample_id] = (
                20 * sum(g for g in grades if g is not None) / (MAX_GRADE * len(items))
            )
    return scores


def analyze(paths: dict[str, Path]) -> dict[str, Any]:
    """`paths` maps rater names ("A", "B", optionally "model") to filled CSVs."""
    warnings: list[str] = []
    ratings: dict[str, dict[tuple[str, str], int]] = {}
    applicable: dict[str, list[str]] = {}
    for name, path in paths.items():
        ratings[name], items = read_ratings(path, warnings)
        for sample_id, listed in items.items():
            if applicable.setdefault(sample_id, listed) != listed:
                raise ValueError(
                    f"{path.name}: applicable items of {sample_id} differ between files"
                )
    names = list(paths)
    pairs = [(x, y) for i, x in enumerate(names) for y in names[i + 1 :]]
    scores = {name: question_scores(ratings[name], applicable) for name in names}
    result: dict[str, Any] = {
        "raters": names,
        "samples": len(applicable),
        "warnings": warnings,
        "pairs": {},
    }
    for x, y in pairs:
        keys = sorted(set(ratings[x]) & set(ratings[y]))
        va, vb = [ratings[x][k] for k in keys], [ratings[y][k] for k in keys]
        per_item = {}
        for item in ITEM_NAMES:
            sub = [k for k in keys if k[1] == item]
            if sub:
                per_item[item] = compare(
                    [ratings[x][k] for k in sub], [ratings[y][k] for k in sub], integer=True
                )
        shared = sorted(set(scores[x]) & set(scores[y]))
        result["pairs"][f"{x}-{y}"] = {
            "item_grades": compare(va, vb, integer=True),
            "per_item": per_item,
            "question_scores": compare(
                [scores[x][s] for s in shared], [scores[y][s] for s in shared], integer=False
            ),
        }
    if {"A", "B", "model"} <= set(names):
        shared = sorted(set(scores["A"]) & set(scores["B"]) & set(scores["model"]))
        human = [(scores["A"][s] + scores["B"][s]) / 2 for s in shared]
        result["human_mean-model"] = {
            "question_scores": compare(human, [scores["model"][s] for s in shared], integer=False)
        }
    return result


def csv_rows(result: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for pair, data in result["pairs"].items():
        rows.append({"pair": pair, "scope": "item_grades", "item": "all", **data["item_grades"]})
        for item, stats in data["per_item"].items():
            rows.append({"pair": pair, "scope": "item_grades", "item": item, **stats})
        rows.append(
            {"pair": pair, "scope": "question_scores", "item": "", **data["question_scores"]}
        )
    if "human_mean-model" in result:
        rows.append(
            {
                "pair": "human_mean-model",
                "scope": "question_scores",
                "item": "",
                **result["human_mean-model"]["question_scores"],
            }
        )
    return rows


AGREEMENT_FIELDS = [
    "pair",
    "scope",
    "item",
    "n",
    "exact_agreement",
    "within_one",
    "qwk",
    "mean_abs_diff",
    "spearman",
]


# ------------------------------------------------------------------ prepare / model


def rubric_guide() -> str:
    from app.modules.interview.rubric import GRADE_DEFINITIONS, RUBRIC

    lines = [
        "채점 안내",
        "",
        "`applicable_items`에 적힌 항목만 0~4등급 정수로 채점해 grade_ 칸에 적습니다.",
        "적용되지 않는 항목 칸은 비워 둡니다. 판단하기 어려우면 비우고 comment에 이유를 적습니다.",
        "항목마다 따로 채점하고, 한 항목의 점수를 다른 항목의 근거로 쓰지 않습니다.",
        "말솜씨나 문장의 매끄러움이 아니라 기준에 적힌 행동이 답변에서 관찰되는 정도로 판단합니다.",
        "결과가 좋았다는 말만으로는 '결과와 학습'에서 높은 등급을 주지 않습니다.",
        "",
        "등급 정의",
        *[f"  {g}: {GRADE_DEFINITIONS[g]}" for g in sorted(GRADE_DEFINITIONS, reverse=True)],
        "",
        "항목별 기준",
    ]
    for item in ITEM_ORDER:
        c = RUBRIC[item]
        lines += [
            f"[grade_{item.value}] {c.label}",
            f"  확인할 것: {c.observe}",
            f"  낮은 수준: {c.low}",
            f"  중간 수준: {c.mid}",
            f"  높은 수준: {c.high}",
            "",
        ]
    return "\n".join(lines)


def form_row(sample_id: str, question: dict[str, Any], answer: str) -> dict[str, Any]:
    """A form row with what the model's prompt sees (question, intent, source sentence)."""
    return {
        "sample_id": sample_id,
        "question": question["text"],
        "intent": question["intent"],
        "source_quote": question["source_quote"],
        "applicable_items": " ".join(question["rubric_items"]),
        "answer": answer,
        **{f"grade_{name}": "" for name in ITEM_NAMES},
    }


def prepare(
    samples: list[AnswerSample], out_dir: Path, count: int, seed: int, force: bool = False
) -> list[dict[str, Any]]:
    existing = [
        name for name in ("rater_A.csv", "rater_B.csv", "key.json") if (out_dir / name).exists()
    ]
    if existing and not force:
        raise FileExistsError(
            f"{', '.join(existing)} already exist in {out_dir}; filled forms would be lost. "
            "Use --force to overwrite."
        )
    rng = random.Random(seed)
    chosen = samples if len(samples) <= count else rng.sample(samples, count)
    shuffled = list(chosen)
    rng.shuffle(shuffled)  # opaque ids: the id order carries no information about the level
    key: list[dict[str, Any]] = []
    for number, sample in enumerate(shuffled, 1):
        q = sample.question
        key.append(
            {
                "sample_id": f"S{number:02d}",
                "source_id": sample.id,
                "level": sample.level,
                "question": {
                    "text": q.text,
                    "intent": q.intent,
                    "kind": q.kind,
                    "subtype": q.subtype,
                    "source_quote": q.source_quote,
                    "rubric_items": [i.value for i in q.rubric_items],
                },
                "answer": sample.answer,
            }
        )
    for label, offset in (("A", 1), ("B", 2)):
        order = list(key)
        random.Random(seed + offset).shuffle(order)
        rows = [form_row(k["sample_id"], k["question"], k["answer"]) for k in order]
        write_csv(out_dir / f"rater_{label}.csv", FORM_FIELDS, rows)
    write_json(out_dir / "key.json", key)
    (out_dir / "rubric_guide.txt").write_text(rubric_guide(), encoding="utf-8")
    return key


async def grade_with_model(
    key: list[dict[str, Any]], llm: Any, interview: Any
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Model grade rows plus `{"warnings": evaluation warnings, "samples": per-sample detail}`.

    One `evaluate` call grades all samples; a warning such as evaluation_timeout means the
    samples with status "failed" have no grades because of the time budget, not the model."""
    from app.modules.interview.questions import PlannedQuestion, RubricItem

    items, clock = [], 0
    for k in key:
        q = k["question"]
        question = PlannedQuestion(
            id=k["sample_id"],
            kind=q["kind"],
            subtype=q["subtype"],
            text=q["text"],
            intent=q["intent"],
            source_quote=q["source_quote"],
            rubric_items=[RubricItem(v) for v in q["rubric_items"]],
        )
        item = answer_item(question, k["answer"], clock)
        items.append(item)
        clock = item.ended_ms + 1000
    async with llm.loaded() as session:
        evaluation = await interview.evaluate(items, session)
    by_id = {e.question_id: e for e in evaluation.items}
    rows, detail = [], []
    for k in key:
        e = by_id[k["sample_id"]]
        row = form_row(k["sample_id"], k["question"], k["answer"])
        for item, grade in e.grades.items():
            row[f"grade_{item.value}"] = grade.grade
        rows.append(row)
        detail.append(
            {
                "sample_id": k["sample_id"],
                "status": e.status,
                "excluded_items": [i.value for i in e.excluded_items],
                "grades": {
                    i.value: {
                        "grade": g.grade,
                        "evidence_quote": g.evidence_quote,
                        "reason": g.reason,
                    }
                    for i, g in e.grades.items()
                },
            }
        )
    return rows, {"warnings": list(evaluation.warnings), "samples": detail}


# ------------------------------------------------------------------ CLI


async def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--samples", type=Path, default=None)
    p.add_argument("--count", type=int, default=20)
    p.add_argument("--seed", type=int, default=2026)
    p.add_argument("--out-dir", type=Path, default=DEFAULT_OUT / "agreement")
    p.add_argument("--force", action="store_true", help="overwrite existing forms and key")
    m = sub.add_parser("model")
    m.add_argument("--key", type=Path, default=DEFAULT_OUT / "agreement/key.json")
    m.add_argument("--out-dir", type=Path, default=DEFAULT_OUT / "agreement")
    add_evaluation_timeout_argument(m)
    add_llm_arguments(m)
    a = sub.add_parser("analyze")
    a.add_argument("--rater-a", type=Path, required=True)
    a.add_argument("--rater-b", type=Path, required=True)
    a.add_argument("--model-grades", type=Path, default=None)
    a.add_argument("--out-dir", type=Path, default=DEFAULT_OUT / "agreement")
    args = parser.parse_args(argv)

    if args.command == "prepare":
        try:
            key = prepare(
                load_samples(args.samples), args.out_dir, args.count, args.seed, args.force
            )
        except FileExistsError as exc:
            parser.error(str(exc))
        print(f"wrote forms for {len(key)} samples to {args.out_dir}")
    elif args.command == "model":
        key = json.loads(args.key.read_text(encoding="utf-8"))
        llm, label, settings = build_llm(args)
        timeout = evaluation_timeout_for(args.evaluation_timeout, len(key))
        interview = make_interview(llm, settings, timeout, rng=random.Random(0))
        rows, detail = await grade_with_model(key, llm, interview)
        write_csv(args.out_dir / "model_grades.csv", FORM_FIELDS, rows)
        write_json(
            args.out_dir / "model_detail.json",
            {"model": label, "evaluation_timeout_seconds": timeout, **detail},
        )
        if detail["warnings"]:
            print(f"warnings: {detail['warnings']} (see model_detail.json)")
        print(f"wrote {args.out_dir / 'model_grades.csv'}")
    else:
        paths = {"A": args.rater_a, "B": args.rater_b}
        model_path = args.model_grades or args.out_dir / "model_grades.csv"
        if model_path.is_file():
            paths["model"] = model_path
        result = analyze(paths)
        write_json(args.out_dir / "agreement.json", result)
        write_csv(args.out_dir / "agreement.csv", AGREEMENT_FIELDS, csv_rows(result))
        print(json.dumps(result["pairs"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
