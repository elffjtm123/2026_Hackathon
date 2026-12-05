# ruff: noqa: E501  (the Korean answer texts below are data)
"""Generate the demo answer audio with macOS `say -v Yuna` (plan stage 7).

Per sample persona (tests/fixtures/interview/{a_ai_engineer,b_backend,c_frontend}) this writes
16 kHz mono WAV clips and a `manifest.json` (format: scripts/interview_answers.py) into
`tests/fixtures/interview/answers/<set>/`: a good answer, a short answer, a generic answer, an
answer with a 3 s mid-answer pause, no answer, and last one with a 5.6 s pause (longer than the
5 s silence rule, so the server is expected to advance too early; the rest of that answer is then
spoken during the next question, which is why this clip comes last, after the no-answer one, and
the next question should be an ordinary answered one: ask 8 questions so the clips cycle). A
follow-up answer is added for round 2. Ground-truth speech segments come from how the clips are assembled, not from detection.

The WAV files are not committed (see answers/.gitignore); the manifests are. Running this
overwrites the folder, so real recorded voices belong in a separate root (same layout and manifest
format) that you pass to `replay_interview.py --answers`.

Usage: .venv310/bin/python scripts/make_interview_answers.py [--sets a_ai_engineer ...]
       [--voice Yuna] [--out DIR]
Needs macOS `say` and `afconvert`.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import wave
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.interview_answers import (  # noqa: E402
    MANIFEST_VERSION,
    SAMPLE_RATE,
    detect_segments,
    duration_ms,
    read_pcm16,
)

ANSWERS_DIR = ROOT / "tests/fixtures/interview/answers"
LEAD_MS = 300
TAIL_MS = 500
SHORT_PAUSE_MS = 3000
LONG_PAUSE_MS = 5600


@dataclass(frozen=True)
class Part:
    kind: str  # "speech" or "pause"
    text: str = ""
    ms: int = 0

    @classmethod
    def speech(cls, text: str) -> Part:
        return cls("speech", text=text)

    @classmethod
    def pause(cls, ms: int) -> Part:
        return cls("pause", ms=ms)


@dataclass
class AssembledClip:
    pcm: bytes
    segments_ms: list[tuple[int, int]]
    duration_ms: int


def _silence(ms: int) -> bytes:
    return bytes(SAMPLE_RATE * ms // 1000 * 2)


def trim_silence(pcm: bytes, pad_ms: int = 0) -> bytes:
    """Cut leading and trailing silence (what `say` leaves around its output)."""
    segments = detect_segments(pcm, gap_ms=10**9, min_ms=1)
    if not segments:
        return b""
    start = max(0, segments[0][0] - pad_ms)
    end = segments[-1][1] + pad_ms
    return pcm[SAMPLE_RATE * start // 1000 * 2 : SAMPLE_RATE * end // 1000 * 2]


def assemble_clip(
    parts: list[Part],
    synth: Callable[[str], bytes],
    *,
    lead_ms: int = LEAD_MS,
    tail_ms: int = TAIL_MS,
) -> AssembledClip:
    pcm = _silence(lead_ms)
    segments: list[tuple[int, int]] = []
    for part in parts:
        if part.kind == "pause":
            pcm += _silence(part.ms)
            continue
        speech = trim_silence(synth(part.text))
        start = duration_ms(pcm)
        pcm += speech
        segments.append((start, duration_ms(pcm)))
    pcm += _silence(tail_ms)
    return AssembledClip(pcm, segments, duration_ms(pcm))


# -- content: one persona per sample document set --------------------------------------------

PERSONAS: dict[str, dict[str, Any]] = {
    "a_ai_engineer": {
        "good": (
            "대학원 연구실에서 음성 인식 모델을 개선하는 프로젝트를 맡았습니다. "
            "학습 데이터에 잡음이 많아 인식 오류가 높았는데, 제가 오류 사례를 직접 분류해서 "
            "잡음 유형별로 데이터를 다시 모았습니다. 그 결과 오류율을 열두 퍼센트에서 아홉 퍼센트로 "
            "줄였고, 이 일로 모델을 바꾸기 전에 데이터부터 살펴봐야 한다는 것을 배웠습니다."
        ),
        "pause": (
            [
                "추천 모델의 응답이 느려지는 문제를 맡았습니다. 병목이 어디인지 먼저 측정해 보았습니다.",
                "측정해 보니 전처리 단계가 전체 시간의 절반이었고, 이 부분을 미리 계산해 두는 방식으로 "
                "바꿔서 응답 시간을 반으로 줄였습니다.",
            ]
        ),
        "short": "네, 열심히 하겠습니다.",
        "generic": (
            "저는 항상 책임감을 가지고 열심히 하는 편입니다. 팀 프로젝트에서도 서로 소통을 많이 했고 "
            "좋은 결과를 얻었습니다. 앞으로도 성실하게 배우면서 일하고 싶습니다."
        ),
        "follow_up": (
            "그 프로젝트에서 평가는 검증 데이터 이천 건으로 했고, 이전 모델과 같은 기준으로 비교해서 "
            "오류율이 줄어든 것을 확인했습니다."
        ),
    },
    "b_backend": {
        "good": (
            "작년 캡스톤 프로젝트에서 저는 네 명 중 백엔드를 맡았습니다. 배포 직전에 응답 시간이 "
            "삼 초까지 늘어나는 문제가 생겼고, 제가 로그를 보고 같은 쿼리가 반복 호출되는 것을 찾았습니다. "
            "인덱스를 추가해서 응답 시간을 영점 사 초로 줄였고, 추측보다 측정을 먼저 해야 한다는 것을 "
            "배웠습니다."
        ),
        "pause": (
            [
                "주문 서비스에서 결제가 두 번 처리되는 문제를 맡았습니다. 먼저 어떤 상황에서 반복되는지 "
                "재현해 보았습니다.",
                "재현해 보니 네트워크 재시도 때문이었고, 요청마다 고유한 키를 두어 같은 요청은 한 번만 "
                "처리되게 바꿨습니다.",
            ]
        ),
        "short": "네, 잘 모르겠지만 열심히 하겠습니다.",
        "generic": (
            "저는 책임감이 강하고 성실한 사람입니다. 어떤 일이든 최선을 다하고, 팀원들과 협력해서 "
            "좋은 결과를 만들려고 노력합니다. 앞으로도 꾸준히 성장하고 싶습니다."
        ),
        "follow_up": (
            "인덱스를 추가한 뒤에는 같은 요청을 백 번 보내서 평균 응답 시간을 다시 쟀고, "
            "배포 후에도 응답 시간을 기록해서 확인했습니다."
        ),
    },
    "c_frontend": {
        "good": (
            "학교 동아리에서 학사 안내 웹 서비스의 화면을 맡아 만들었습니다. 첫 화면이 느리다는 "
            "의견이 많아서 제가 번들 크기를 분석해 보니 쓰지 않는 라이브러리가 절반이었습니다. "
            "필요한 부분만 나눠서 불러오게 바꿔 첫 화면이 이 초 빨라졌고, 이 일로 사용자가 느끼는 "
            "속도를 숫자로 확인하는 습관을 갖게 되었습니다."
        ),
        "pause": (
            [
                "접근성 점검에서 키보드로 쓸 수 없는 화면이 많다는 것을 알게 되었습니다. 우선 문제가 있는 "
                "화면을 하나씩 목록으로 만들었습니다.",
                "그다음 버튼과 입력 칸에 순서와 이름을 붙이고, 팀원들과 점검 기준표를 만들어 새 화면에도 "
                "적용하게 했습니다.",
            ]
        ),
        "short": "네, 배우면서 열심히 하겠습니다.",
        "generic": (
            "저는 새로운 것을 배우는 것을 좋아하고 항상 최선을 다합니다. 팀 안에서도 소통을 중요하게 "
            "생각하며, 맡은 일에 책임을 다하려고 합니다."
        ),
        "follow_up": (
            "번들 크기는 분석 도구로 전후를 비교했고, 첫 화면이 뜨는 시간은 브라우저 개발자 도구로 "
            "다섯 번 재서 평균을 냈습니다."
        ),
    },
}


def clip_plan(persona: dict[str, Any]) -> list[dict[str, Any]]:
    """Clip specs in slot order (a `parts` list; empty means no answer)."""
    first, second = persona["pause"]
    return [
        {
            "id": "good",
            "kind": "good",
            "slot": 0,
            "reason": "silence",
            "parts": [Part.speech(persona["good"])],
            "text": persona["good"],
        },
        {
            "id": "short",
            "kind": "short",
            "slot": 1,
            "reason": "silence",
            "parts": [Part.speech(persona["short"])],
            "text": persona["short"],
        },
        {
            "id": "generic",
            "kind": "generic",
            "slot": 2,
            "reason": "silence",
            "parts": [Part.speech(persona["generic"])],
            "text": persona["generic"],
        },
        {
            "id": "pause",
            "kind": "pause",
            "slot": 3,
            "reason": "silence",
            "parts": [Part.speech(first), Part.pause(SHORT_PAUSE_MS), Part.speech(second)],
            "text": first + " " + second,
        },
        {"id": "none", "kind": "none", "slot": 4, "reason": "no_response", "parts": [], "text": ""},
        {
            "id": "pause_long",
            "kind": "pause_long",
            "slot": 5,
            "reason": "silence",
            "parts": [Part.speech(first), Part.pause(LONG_PAUSE_MS), Part.speech(second)],
            "text": first + " " + second,
            "expect_premature": True,
        },
        {
            "id": "follow_up",
            "kind": "good",
            "slot": None,
            "role": "follow_up",
            "reason": "silence",
            "parts": [Part.speech(persona["follow_up"])],
            "text": persona["follow_up"],
        },
    ]


def write_wav(path: Path, pcm: bytes) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm)


def say_synth(voice: str) -> Callable[[str], bytes]:
    def synth(text: str) -> bytes:
        with tempfile.TemporaryDirectory() as tmp:
            aiff, wav = Path(tmp) / "a.aiff", Path(tmp) / "a.wav"
            subprocess.run(["say", "-v", voice, "-o", str(aiff), text], check=True)
            subprocess.run(
                [
                    "afconvert",
                    "-f",
                    "WAVE",
                    "-d",
                    f"LEI16@{SAMPLE_RATE}",
                    "-c",
                    "1",
                    str(aiff),
                    str(wav),
                ],
                check=True,
            )
            return read_pcm16(wav)

    return synth


def generate_set(name: str, out_dir: Path, synth: Callable[[str], bytes]) -> dict[str, Any]:
    set_dir = out_dir / name
    set_dir.mkdir(parents=True, exist_ok=True)
    clips: list[dict[str, Any]] = []
    for spec in clip_plan(PERSONAS[name]):
        entry: dict[str, Any] = {
            "id": spec["id"],
            "kind": spec["kind"],
            "file": None,
            "slot": spec["slot"],
            "role": spec.get("role", "main"),
            "expected_reason": spec["reason"],
            "text": spec["text"],
        }
        if spec.get("expect_premature"):
            entry["expect_premature"] = True
        if spec["parts"]:
            clip = assemble_clip(spec["parts"], synth)
            write_wav(set_dir / f"{spec['id']}.wav", clip.pcm)
            entry["file"] = f"{spec['id']}.wav"
            entry["duration_ms"] = clip.duration_ms
            entry["speech_segments_ms"] = [list(s) for s in clip.segments_ms]
        clips.append(entry)
    manifest = {"version": MANIFEST_VERSION, "clips": clips}
    (set_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    )
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sets", nargs="*", default=list(PERSONAS))
    parser.add_argument("--voice", default="Yuna")
    parser.add_argument("--out", default=str(ANSWERS_DIR))
    args = parser.parse_args()
    synth = say_synth(args.voice)
    for name in args.sets:
        manifest = generate_set(name, Path(args.out), synth)
        total = sum(c.get("duration_ms", 0) for c in manifest["clips"])
        print(f"{name}: {len(manifest['clips'])} clips, {total / 1000:.1f} s of audio")


if __name__ == "__main__":
    main()
