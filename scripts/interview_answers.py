"""Manifest format of the demo answer audio, shared by the generator and the replay script.

A folder `tests/fixtures/interview/answers/<set>/` holds 16 kHz mono PCM16 WAV files and a
`manifest.json`; real recorded voices use the same layout in a separate root (pass it to
`replay_interview.py --answers`; do not put them in the fixtures folder, the generator rewrites
it). Per clip: `id`, `kind`, `file` (null = no answer, silence only), `slot` (index of the
round-1 question it answers; follow-up clips have `role: "follow_up"` and no slot),
`expected_reason` (`silence`, `no_response` or `time_limit`), optional `text`, optional
`expect_premature` (the clip pauses longer than the silence rule on purpose) and
`speech_segments_ms` (ground-truth `[start, end]` pairs; when missing they are detected from the
audio with a simple energy rule, so annotate real recordings by hand if the rule is too rough).
"""

from __future__ import annotations

import json
import wave
from array import array
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SAMPLE_RATE = 16000
MANIFEST_VERSION = 1
REASONS = {"silence", "no_response", "time_limit"}
ROLES = {"main", "follow_up"}


@dataclass(frozen=True)
class Clip:
    id: str
    kind: str
    file: str | None
    slot: int | None
    role: str
    expected_reason: str
    speech_segments_ms: list[tuple[int, int]] | None = None
    text: str = ""
    expect_premature: bool = False
    duration_ms: int = 0

    @property
    def speech_start_ms(self) -> int | None:
        return self.speech_segments_ms[0][0] if self.speech_segments_ms else None

    @property
    def speech_end_ms(self) -> int | None:
        return self.speech_segments_ms[-1][1] if self.speech_segments_ms else None

    def pauses_ms(self) -> list[tuple[int, int]]:
        segments = self.speech_segments_ms or []
        return [(a[1], b[0]) for a, b in zip(segments, segments[1:], strict=False)]


@dataclass
class Manifest:
    root: Path
    clips: list[Clip] = field(default_factory=list)

    def main_clips(self) -> list[Clip]:
        return sorted((c for c in self.clips if c.role == "main"), key=lambda c: c.slot or 0)

    def follow_up_clips(self) -> list[Clip]:
        return [c for c in self.clips if c.role == "follow_up"]


def _segments(raw: Any, clip_id: str) -> list[tuple[int, int]] | None:
    if raw is None:
        return None
    segments = [(int(a), int(b)) for a, b in raw]
    previous_end = 0
    for start, end in segments:
        if start < 0 or end <= start or start < previous_end:
            raise ValueError(f"clip {clip_id}: speech_segments_ms must be ordered, non-empty")
        previous_end = end
    return segments


def parse_manifest(data: dict[str, Any], root: Path) -> Manifest:
    if data.get("version") != MANIFEST_VERSION:
        raise ValueError(f"unsupported manifest version: {data.get('version')!r}")
    clips: list[Clip] = []
    for raw in data.get("clips", []):
        clip_id = str(raw["id"])
        role = raw.get("role", "main")
        if role not in ROLES:
            raise ValueError(f"clip {clip_id}: unknown role {role!r}")
        reason = raw.get("expected_reason", "silence")
        if reason not in REASONS:
            raise ValueError(f"clip {clip_id}: unknown expected_reason {reason!r}")
        slot = raw.get("slot")
        if role == "main" and not isinstance(slot, int):
            raise ValueError(f"clip {clip_id}: a main clip needs an integer slot")
        if any(c.id == clip_id for c in clips):
            raise ValueError(f"duplicate clip id {clip_id}")
        clips.append(
            Clip(
                id=clip_id,
                kind=str(raw.get("kind", "good")),
                file=raw.get("file"),
                slot=slot,
                role=role,
                expected_reason=reason,
                speech_segments_ms=_segments(raw.get("speech_segments_ms"), clip_id),
                text=str(raw.get("text", "")),
                expect_premature=bool(raw.get("expect_premature", False)),
                duration_ms=int(raw.get("duration_ms", 0)),
            )
        )
    return Manifest(root=root, clips=clips)


def read_pcm16(path: Path) -> bytes:
    with wave.open(str(path), "rb") as w:
        if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (1, 2, SAMPLE_RATE):
            raise ValueError(f"{path}: need 16 kHz mono PCM16 WAV")
        return w.readframes(w.getnframes())


def duration_ms(pcm: bytes) -> int:
    return len(pcm) * 1000 // (2 * SAMPLE_RATE)


def detect_segments(
    pcm: bytes,
    *,
    frame_ms: int = 20,
    threshold_ratio: float = 0.08,
    floor: float = 150.0,
    gap_ms: int = 1000,
    min_ms: int = 200,
) -> list[tuple[int, int]]:
    """Speech segments by frame RMS (relative to the loudest frame); silence shorter than
    `gap_ms` stays inside a segment, segments shorter than `min_ms` are dropped."""
    samples = array("h")
    samples.frombytes(pcm[: len(pcm) // 2 * 2])
    size = SAMPLE_RATE * frame_ms // 1000
    rms = []
    for i in range(0, len(samples) - size + 1, size):
        frame = samples[i : i + size]
        rms.append((sum(s * s for s in frame) / size) ** 0.5)
    if not rms:
        return []
    threshold = max(floor, max(rms) * threshold_ratio)
    segments: list[list[int]] = []
    for index, value in enumerate(rms):
        if value < threshold:
            continue
        start, end = index * frame_ms, (index + 1) * frame_ms
        if segments and start - segments[-1][1] < gap_ms:
            segments[-1][1] = end
        else:
            segments.append([start, end])
    return [(a, b) for a, b in segments if b - a >= min_ms]


def load_manifest(path: Path) -> Manifest:
    """Read the manifest and fill what a hand-made one may leave out (durations, segments)."""
    manifest = parse_manifest(json.loads(path.read_text()), path.parent)
    filled: list[Clip] = []
    for clip in manifest.clips:
        if clip.file is None:
            filled.append(clip)
            continue
        pcm = read_pcm16(manifest.root / clip.file)
        segments = clip.speech_segments_ms
        if segments is None:
            segments = detect_segments(pcm)
        length = duration_ms(pcm)
        fields = {**clip.__dict__, "speech_segments_ms": segments, "duration_ms": length}
        filled.append(Clip(**fields))
    manifest.clips = filled
    return manifest
