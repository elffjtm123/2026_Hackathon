"""Shared helpers for the interview quality experiments (plan stage 8).

- LLM setup that can be switched by CLI options (a different model file, or an already running
  llama-server / OpenAI-compatible endpoint) without code changes.
- Seed handling: `InterviewLlm` sends a fixed seed (42, retry 43) with temperature 0.2, so
  repeating a call returns the same text. The wrappers here add an explicit per-run offset to the
  seed so N repeats are N different samples. Run 0 has offset 0 and reproduces production.
- CSV helpers (UTF-8 with BOM so Excel shows Korean correctly) and the answer samples used by
  the grading stability and human agreement experiments.
"""

from __future__ import annotations

import argparse
import csv
import dataclasses
import json
import sys
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.ai.interview_llm import InterviewLlm  # noqa: E402
from app.ai.local_llm import LlmSession, LocalLlm  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.modules.interview.question_bank import BANK_BY_ID, to_planned  # noqa: E402
from app.modules.interview.questions import (  # noqa: E402
    FinalUtterance,
    ItemRecord,
    PlannedQuestion,
    RubricItem,
)

DEFAULT_OUT = ROOT / "experiments/interview/quality"
DEFAULT_SETS = ["a_ai_engineer", "b_backend", "c_frontend"]
# Seeds of run r are the production seeds (42, 43) + r * SEED_STRIDE. The stride keeps the
# retry seed of one run (43 + offset) from colliding with the first seed of another run.
SEED_STRIDE = 100
ITEM_ORDER = list(RubricItem)


# ------------------------------------------------------------------ seeds


class SeedOffsetSession:
    """A ready llama-server session whose every call uses `seed + offset`."""

    def __init__(self, session: Any, offset: int) -> None:
        self._session = session
        self.offset = offset

    async def count_tokens(self, prompt: str) -> int:
        return int(await self._session.count_tokens(prompt))

    async def complete_json(self, prompt: str, schema: dict[str, Any], **kwargs: Any) -> Any:
        kwargs["seed"] = kwargs.get("seed", 42) + self.offset
        return await self._session.complete_json(prompt, schema, **kwargs)


class SeedOffsetLlm:
    """Wraps a `LocalLlm`-like object so that `loaded()` yields seed-offset sessions."""

    def __init__(self, llm: Any, offset: int) -> None:
        self._llm = llm
        self.offset = offset
        self.settings = getattr(llm, "settings", None)

    @asynccontextmanager
    async def loaded(self) -> AsyncIterator[SeedOffsetSession]:
        async with self._llm.loaded() as session:
            yield SeedOffsetSession(session, self.offset)


def run_offset(run_index: int) -> int:
    return run_index * SEED_STRIDE


# ------------------------------------------------------------------ LLM options


class RemoteLlm:
    """An already running llama-server (or compatible) endpoint; nothing is started or stopped.

    The endpoint must speak the llama-server API used by `LlmSession` (`/tokenize`,
    `/v1/chat/completions` with a json_schema response_format). Prompts contain the sample
    documents and answers, so point it at a server you control.
    """

    def __init__(self, endpoint: str, label: str) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.settings = SimpleNamespace(summary_model_path=label)

    @asynccontextmanager
    async def loaded(self) -> AsyncIterator[LlmSession]:
        async with httpx.AsyncClient(
            base_url=self.endpoint, timeout=120, trust_env=False
        ) as client:
            yield LlmSession(client)


def add_llm_arguments(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group("model (defaults come from app settings)")
    group.add_argument(
        "--server-path", help="llama-server executable (settings.summary_server_path)"
    )
    source = group.add_mutually_exclusive_group()
    source.add_argument("--model-path", help="GGUF model file, e.g. a Kanana-2-3B-Instruct GGUF")
    source.add_argument(
        "--endpoint",
        help="URL of a running llama-server; no server is launched (--server-path unused)",
    )
    group.add_argument(
        "--model-label", help="name recorded in the outputs (default: model file name)"
    )


def build_llm(args: argparse.Namespace) -> tuple[Any, str, Any]:
    """Return (llm, model label, settings) for the CLI options."""
    settings = get_settings()
    update = {
        key: value
        for key, value in (
            ("summary_server_path", args.server_path),
            ("summary_model_path", args.model_path),
        )
        if value
    }
    if update:
        settings = settings.model_copy(update=update)
    if args.endpoint:
        label = args.model_label or args.endpoint
        return RemoteLlm(args.endpoint, label), label, settings
    label = args.model_label or Path(settings.summary_model_path).name
    return LocalLlm(settings), label, settings


def add_evaluation_timeout_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--evaluation-timeout",
        type=float,
        default=None,
        help="seconds for one evaluate call (default: 60 per sample, at least 600)",
    )


def evaluation_timeout_for(requested: float | None, sample_count: int) -> float:
    """The experiments grade many answers in one call, so the production 600 s budget would
    silently cut off the last ones: scale it (60 s per sample) unless given explicitly."""
    if requested is not None:
        return requested
    return max(600.0, 60.0 * sample_count)


def make_interview(
    llm: Any, settings: Any, evaluation_timeout: float | None = None, **kwargs: Any
) -> InterviewLlm:
    return InterviewLlm(
        llm,
        timeout_seconds=settings.interview_plan_timeout_seconds,
        evaluation_timeout_seconds=(
            settings.interview_evaluation_timeout_seconds
            if evaluation_timeout is None
            else evaluation_timeout
        ),
        **kwargs,
    )


# ------------------------------------------------------------------ CSV / JSON


def write_csv(path: Path, fieldnames: Sequence[str], rows: Sequence[dict[str, Any]]) -> None:
    """UTF-8 with BOM (Excel opens Korean correctly); None becomes an empty cell."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(fieldnames), extrasaction="raise")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: ("" if row.get(k) is None else row[k]) for k in fieldnames})


def read_csv(path: Path) -> list[dict[str, str]]:
    try:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            return list(csv.DictReader(handle))
    except UnicodeDecodeError:
        raise ValueError(
            f"{path.name} is not UTF-8. In Excel use Save As > 'CSV UTF-8 (쉼표로 분리)'."
        ) from None


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


# ------------------------------------------------------------------ answer samples


@dataclass(frozen=True)
class AnswerSample:
    id: str
    question: PlannedQuestion
    level: str  # intended quality: high / mid / generic / off_topic (hidden from raters)
    answer: str


# Four answers per question, written to span the grade range. Bank questions are looked up by id.
_SAMPLE_TEXTS: dict[str, dict[str, str]] = {
    "beh-problem_solving-2": {
        "high": (
            "동아리에서 신입 부원을 모집할 때 지원서를 메신저로 받아 엑셀에 옮기다 보니 "
            "지난 학기에 "
            "접수 누락이 세 건 있었습니다. 제가 구글 폼과 시트 연동을 비교해 보고, 비용이 없고 "
            "부원들이 이미 쓰던 도구라서 폼을 골랐습니다. 직접 폼을 만들고 사용법을 한 장으로 "
            "정리해 공유했고, 이번 학기에는 접수 누락이 없었습니다. 도구를 바꾸기 전에 쓰는 사람이 "
            "편한지 먼저 확인해야 한다는 것을 배웠고, 그 뒤로는 두 명에게 먼저 써 보게 합니다."
        ),
        "mid": (
            "아르바이트하던 카페에서 재고 확인을 손으로 적다 보니 자주 빠졌습니다. 그래서 제가 "
            "엑셀 표를 만들어 마감할 때마다 적도록 했고 빠지는 일이 줄었습니다. "
            "사장님도 편해졌다고 "
            "하셨고, 앞으로도 불편한 점은 바로 고쳐 보려 합니다."
        ),
        "generic": (
            "저는 항상 더 나은 방법이 없는지 고민하는 편입니다. 일을 할 때 효율을 높이려고 "
            "노력했고 팀원들과 소통하며 좋은 결과를 얻었습니다. 이런 경험을 통해 개선의 중요성을 "
            "배웠습니다."
        ),
        "off_topic": (
            "저는 이번 학기에 전공 수업을 여섯 과목 들었고 학점 관리를 열심히 했습니다. 방학에는 "
            "여행을 다녀왔고 체력 관리를 위해 운동도 꾸준히 했습니다. 앞으로도 성실하게 "
            "생활하겠습니다."
        ),
    },
    "beh-collaboration-1": {
        "high": (
            "캡스톤 팀에서 회의마다 의견이 갈려 결정이 계속 미뤄졌습니다. 저는 각자 안의 장단점을 "
            "표로 정리해 먼저 돌렸고, 반대가 많았던 팀원에게는 따로 이유를 물어 그 우려를 일정 "
            "계획에 반영했습니다. 그 결과 다음 회의에서 방향이 한 번에 정해졌고 마감도 지켰습니다. "
            "의견이 갈릴 때는 판단 기준부터 맞춰야 한다는 것을 배웠고, 이후 회의 전에 기준을 먼저 "
            "적어 둡니다."
        ),
        "mid": (
            "팀 프로젝트에서 발표 자료를 맡았는데 팀원들이 바빠서 제가 자료를 먼저 만들어 "
            "공유했고, 팀원들이 의견을 주면 반영했습니다. 덕분에 발표를 무사히 마쳤고 팀 분위기도 "
            "좋았습니다."
        ),
        "generic": (
            "저는 팀워크를 가장 중요하게 생각합니다. 팀원들과 항상 소통하며 서로 도왔고 그 결과 "
            "팀이 좋은 성과를 냈습니다. 협업의 중요성을 다시 느꼈습니다."
        ),
        "off_topic": (
            "저는 혼자 집중해서 일하는 것을 좋아해서 팀 활동보다는 개인 과제에서 성과가 "
            "좋았습니다. 개인 프로젝트로 앱을 만들어 본 경험이 있고 코딩을 좋아합니다."
        ),
    },
    "sit-collaboration-1": {
        "high": (
            "먼저 그 팀원과 따로 이야기해서 어떤 부분이 막혔는지, 시간이 부족한 것인지 방법을 "
            "모르는 것인지 확인하겠습니다. 그다음 남은 이틀 동안 꼭 필요한 부분과 줄일 수 있는 "
            "부분을 나눠 팀원들에게 공유하고, 제 일정에서 도울 수 있는 부분을 먼저 제안하겠습니다. "
            "다른 팀원들도 바쁘니 부담이 한 사람에게 몰리지 않게 역할을 다시 나누고, 발표 전날 "
            "한 번 점검하는 시간을 잡겠습니다."
        ),
        "mid": (
            "그 팀원에게 사정을 물어보고 제가 할 수 있는 부분은 도와주겠습니다. 다른 팀원들에게도 "
            "상황을 알려서 같이 해결하자고 말하겠습니다."
        ),
        "generic": (
            "팀 프로젝트에서는 책임감이 중요하다고 생각합니다. 최선을 다해 문제를 해결하고 서로 "
            "소통하면서 좋은 결과를 내도록 하겠습니다."
        ),
        "off_topic": (
            "저라면 발표 자료의 디자인을 더 예쁘게 만드는 데 시간을 쓰겠습니다. 발표 연습도 여러 "
            "번 해서 떨지 않도록 준비하겠습니다."
        ),
    },
    "basic-strength-2": {
        "high": (
            "저는 발표할 때 말이 빨라지는 약점이 있었습니다. 작년 과제 발표에서 친구들이 내용을 "
            "따라오지 못했다는 피드백을 받았고, 연습을 녹음해 속도를 재 보니 다른 사람보다 훨씬 "
            "빨랐습니다. 문장마다 숨을 쉬는 위치를 표시해 연습했고, 다음 발표에서는 "
            "같은 친구들에게 "
            "이해가 잘 됐다는 말을 들었습니다. 약점은 느낌이 아니라 기록으로 확인해야 고칠 수 "
            "있다는 것을 배웠습니다."
        ),
        "mid": (
            "저는 마감 직전에 일을 몰아서 하는 편이었습니다. 그래서 할 일을 날짜별로 나누어 적는 "
            "습관을 들였고 지난 학기에는 과제를 미리 끝낼 수 있었습니다. 계획의 중요성을 "
            "배웠습니다."
        ),
        "generic": (
            "제 약점은 완벽주의라고 생각합니다. 이를 고치려고 항상 노력하고 있고 "
            "많이 나아졌습니다. "
            "앞으로도 계속 노력하겠습니다."
        ),
        "off_topic": (
            "저는 책 읽기를 좋아해서 지금도 주말에는 도서관에 갑니다. 최근에는 소설을 많이 "
            "읽었고 영화도 자주 봅니다."
        ),
    },
    "basic-values-1": {
        "high": (
            "저는 일을 잘하는 사람은 맡은 일의 목적을 먼저 이해하고 그에 맞게 우선순위를 정하는 "
            "사람이라고 생각합니다. 같은 보고서라도 읽는 사람이 결정에 쓸 자료인지 참고용인지에 "
            "따라 깊이가 달라져야 합니다. 또 혼자 끝내기보다 중간에 진행 상황을 공유해 팀이 방향을 "
            "맞출 수 있게 하는 것도 기준이라고 봅니다. 저도 프로젝트에서 매주 진행 상황을 짧게 "
            "공유하는 것으로 이 기준을 실천하고 있습니다."
        ),
        "mid": (
            "일을 잘하는 사람은 책임감이 있고 팀원들과 잘 소통하는 사람이라고 생각합니다. 맡은 "
            "일을 끝까지 하고 모르는 것은 물어보면서 같이 일하는 것이 중요합니다."
        ),
        "generic": (
            "일을 잘하는 사람은 열심히 하는 사람이라고 생각합니다. 성실하고 긍정적인 태도로 "
            "최선을 다하면 좋은 결과가 나온다고 믿습니다."
        ),
        "off_topic": (
            "저는 이 회사의 제품을 평소에도 자주 사용했고 매장도 몇 번 방문했습니다. 제품 "
            "디자인이 인상적이어서 관심을 갖게 되었습니다."
        ),
    },
}
_QUESTION_KEYS = {
    "beh-problem_solving-2": "problem_solving",
    "beh-collaboration-1": "collaboration",
    "sit-collaboration-1": "situational",
    "basic-strength-2": "weakness",
    "basic-values-1": "values",
}


def builtin_samples() -> list[AnswerSample]:
    samples = []
    for bank_id, levels in _SAMPLE_TEXTS.items():
        bank_question = to_planned(BANK_BY_ID[bank_id], "백엔드 개발자")
        for level, text in levels.items():
            sample_id = f"{_QUESTION_KEYS[bank_id]}-{level}"
            question = dataclasses.replace(bank_question, id=sample_id)  # ids must be unique
            samples.append(AnswerSample(sample_id, question, level, text))
    return samples


def load_samples(path: Path | None) -> list[AnswerSample]:
    """Built-in samples, or a JSON list of {id, answer, level?} plus either `question_id` (a
    common-bank id) or `question` + `rubric_items` (item names) for a custom question."""
    if path is None:
        return builtin_samples()
    raw = json.loads(path.read_text(encoding="utf-8"))
    samples = []
    for entry in raw:
        if "question_id" in entry:
            question = dataclasses.replace(
                to_planned(BANK_BY_ID[entry["question_id"]], entry.get("job")), id=entry["id"]
            )
        else:
            question = PlannedQuestion(
                id=entry["id"],
                kind="document" if entry.get("source_quote") else "common",
                subtype=entry.get("subtype", "experience"),
                text=entry["question"],
                intent=entry.get("intent", ""),
                source_quote=entry.get("source_quote"),
                rubric_items=[RubricItem(v) for v in entry["rubric_items"]],
            )
        samples.append(AnswerSample(entry["id"], question, entry.get("level", ""), entry["answer"]))
    return samples


def answer_item(question: PlannedQuestion, text: str, start_ms: int = 0) -> ItemRecord:
    """A finished answer as the evaluator expects it (spoken length assumed from the text)."""
    utterances = []
    if text:
        duration = max(2000, len(text) * 150)
        utterances = [
            FinalUtterance(
                "u-" + question.id,
                start_ms + 3000,
                start_ms + 3000 + duration,
                text,
                int(duration * 0.8),
            )
        ]
    return ItemRecord(
        question=question,
        shown_ms=start_ms,
        answer_started_ms=utterances[0].start_ms if utterances else None,
        ended_ms=utterances[-1].end_ms + 4000 if utterances else start_ms + 20000,
        advance_reason="silence" if text else "no_response",
        replay_used=False,
        utterances=utterances,
        transcript=text,
    )
