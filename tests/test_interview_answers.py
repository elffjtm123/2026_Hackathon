"""Manifest format and clip assembly of the demo answer audio (no `say`, no server)."""

from __future__ import annotations

import json
import math
import struct
import wave
from pathlib import Path

import pytest

from scripts.interview_answers import (
    SAMPLE_RATE,
    Clip,
    detect_segments,
    load_manifest,
    parse_manifest,
)
from scripts.make_interview_answers import PERSONAS, Part, assemble_clip, clip_plan, trim_silence


def tone(ms: int, amplitude: int = 8000) -> bytes:
    n = SAMPLE_RATE * ms // 1000
    return b"".join(
        struct.pack("<h", int(amplitude * math.sin(2 * math.pi * 220 * i / SAMPLE_RATE)))
        for i in range(n)
    )


def silence(ms: int) -> bytes:
    return bytes(SAMPLE_RATE * ms // 1000 * 2)


def manifest_data() -> dict:
    return {
        "version": 1,
        "clips": [
            {
                "id": "good",
                "kind": "good",
                "file": "good.wav",
                "slot": 0,
                "expected_reason": "silence",
                "text": "안녕하세요",
                "speech_segments_ms": [[300, 4000], [7000, 9000]],
            },
            {
                "id": "none",
                "kind": "none",
                "file": None,
                "slot": 1,
                "expected_reason": "no_response",
            },
            {
                "id": "fu",
                "kind": "good",
                "file": "fu.wav",
                "slot": None,
                "role": "follow_up",
                "expected_reason": "silence",
                "speech_segments_ms": [[0, 1000]],
            },
        ],
    }


def test_parse_manifest_reads_clips_and_orders_main_by_slot(tmp_path: Path) -> None:
    data = manifest_data()
    data["clips"].reverse()
    manifest = parse_manifest(data, tmp_path)
    assert [c.id for c in manifest.main_clips()] == ["good", "none"]
    assert [c.id for c in manifest.follow_up_clips()] == ["fu"]
    good = manifest.main_clips()[0]
    assert good.speech_segments_ms == [(300, 4000), (7000, 9000)]
    assert (good.speech_start_ms, good.speech_end_ms) == (300, 9000)
    none = manifest.main_clips()[1]
    assert none.file is None and none.speech_end_ms is None


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d["clips"].append(dict(d["clips"][0])),  # duplicate id
        lambda d: d["clips"][0].update(expected_reason="boom"),
        lambda d: d["clips"][0].update(speech_segments_ms=[[500, 100]]),
        lambda d: d["clips"][0].update(speech_segments_ms=[[0, 500], [400, 900]]),
        lambda d: d["clips"][0].update(slot=None),  # main clip needs a slot
        lambda d: d.update(version=2),
    ],
)
def test_parse_manifest_rejects_bad_data(tmp_path: Path, change) -> None:
    data = manifest_data()
    change(data)
    with pytest.raises(ValueError):
        parse_manifest(data, tmp_path)


def write_wav(path: Path, pcm: bytes) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm)


def test_load_manifest_detects_segments_for_real_recordings(tmp_path: Path) -> None:
    pcm = silence(500) + tone(2000) + silence(3000) + tone(1000) + silence(500)
    write_wav(tmp_path / "real.wav", pcm)
    (tmp_path / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "clips": [
                    {
                        "id": "real",
                        "kind": "pause",
                        "file": "real.wav",
                        "slot": 0,
                        "expected_reason": "silence",
                    }
                ],
            }
        )
    )
    clip = load_manifest(tmp_path / "manifest.json").main_clips()[0]
    assert clip.speech_segments_ms is not None
    (s1, e1), (s2, e2) = clip.speech_segments_ms
    assert abs(s1 - 500) <= 40 and abs(e1 - 2500) <= 40
    assert abs(s2 - 5500) <= 40 and abs(e2 - 6500) <= 40
    assert clip.duration_ms == 7000


def test_detect_segments_merges_short_gaps_and_drops_blips() -> None:
    pcm = (
        silence(300)
        + tone(1000)
        + silence(400)
        + tone(1000)  # one segment (gap < 1 s)
        + silence(2000)
        + tone(60)  # blip, dropped
        + silence(1000)
    )
    segments = detect_segments(pcm)
    assert len(segments) == 1
    start, end = segments[0]
    assert abs(start - 300) <= 40 and abs(end - 2700) <= 40


def test_trim_silence_keeps_only_the_voiced_part() -> None:
    trimmed = trim_silence(silence(700) + tone(1000) + silence(900))
    assert 1000 <= len(trimmed) * 1000 // (2 * SAMPLE_RATE) <= 1100


def test_assemble_clip_places_segments_around_pauses() -> None:
    def synth(text: str) -> bytes:  # padded like `say` output
        return silence(200) + tone(1000 if text == "a" else 500) + silence(200)

    clip = assemble_clip(
        [Part.speech("a"), Part.pause(3000), Part.speech("b")], synth, lead_ms=300, tail_ms=500
    )
    (s1, e1), (s2, e2) = clip.segments_ms
    assert s1 == 300 and 1000 <= e1 - s1 <= 1100
    assert s2 - e1 == 3000 and 500 <= e2 - s2 <= 600
    assert clip.duration_ms == e2 + 500
    assert len(clip.pcm) == clip.duration_ms * SAMPLE_RATE // 1000 * 2


def test_clip_helpers() -> None:
    clip = Clip(
        id="x",
        kind="pause",
        file="x.wav",
        slot=0,
        role="main",
        expected_reason="silence",
        speech_segments_ms=[(0, 1000), (4000, 5000)],
    )
    assert clip.pauses_ms() == [(1000, 4000)]


def test_no_answer_comes_before_the_early_advance_clip() -> None:
    plan = clip_plan(PERSONAS["b_backend"])
    mains = [
        c["id"] for c in sorted((c for c in plan if c["slot"] is not None), key=lambda c: c["slot"])
    ]
    assert mains.index("none") < mains.index("pause_long")
    # the answer carried over after the early advance must meet a question with a real answer
    assert mains[-1] == "pause_long"
