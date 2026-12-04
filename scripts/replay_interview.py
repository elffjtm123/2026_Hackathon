"""Replay recorded answers through the real interview pipeline and measure it (plan stage 7).

Drives one interview per sample set the way the browser does: create a plan over the REST API,
open `/api/v1/ws/practice-demo?protocol=2`, send `session.start` (interview mode, gaze analysis
off, no video) and `calibration.start`, then stream the answer clips as 16 kHz PCM16 packets at
real-time pace on the audio timeline the server announces (`audio_origin_ms`, sample-exact
timestamps). A simulated speaker starts the next clip a little after each `interview.question`;
between clips it sends silence (or looped room noise with `--room-noise`), also through the
round break (the server drops audio then).
After `interview.finished` it ends the session and fetches the evaluation.

Measured from the event log and the session report (all times in session milliseconds):
  - STT final latency: when a `transcript.final` reached the client minus the utterance end
  - advance time: `interview.advanced` (server timestamp) and `advance_audio_after_end_ms`
    (the report's `ended_ms`, the advance on the audio clock, i.e. after the conductor waited up
    to 3 s for pending finals) minus the end of the ground-truth answer; premature advances
    (advanced before the answer's last speech). Lateness is reported apart for short answers
    (their advance is bound by the 10 s minimum answer time, not by the silence rule) and per
    clip kind.
  - boundary misattribution: utterances that the server attached to another question than the
    one whose clip they came from. Limit: the clips cannot make an utterance span a question
    boundary mid-speech (that needs an advance during speech, which only happens at the 120 s
    answer limit); the only cross-boundary speech is the carry-over after an early advance, which
    is counted apart as "designed" (it follows a clip with `expect_premature`)
  - round break phases: wait for finals, realtime model teardown, follow-up generation, restart
  - evaluation time

Answer clips: tests/fixtures/interview/answers/<set>/manifest.json (see
scripts/interview_answers.py; create synthetic ones with scripts/make_interview_answers.py).
Real recordings go in a separate root with the same layout, passed as `--answers ROOT` (the
generator overwrites the fixtures folder). By default 8 questions are asked (the plan's
evaluation baseline); the 6 main clips cycle, so the answer carried over after the early advance
lands on an ordinary answered question.

Servers needed: the backend (`node scripts/run-backend.mjs` or uvicorn, local AI mode, with the
realtime STT model and the llama-server generation model available). Nothing else; the frontend
is not used.

The REST calls send a browser `Origin` (`--origin`, default http://127.0.0.1:5173): the
interview endpoints refuse requests without one (DEVELOPMENT_ONLY).

Usage: .venv310/bin/python scripts/replay_interview.py [--sets a_ai_engineer ...]
       [--base-url http://127.0.0.1:8000] [--out experiments/interview/replay.json]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import struct
import sys
import time
from array import array
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.interview_answers import (  # noqa: E402
    SAMPLE_RATE,
    Clip,
    load_manifest,
    read_pcm16,
)

ANSWERS_DIR = ROOT / "tests/fixtures/interview/answers"
FIXTURES = ROOT / "tests/fixtures/interview"
CHUNK_SAMPLES = 3200  # 200 ms, as the browser's capture worklet sends
HEADER = struct.Struct(">BBIQQI")
TOLERANCE_MS = 500  # an utterance counts as part of a speech segment this far outside it
MIN_ANSWER_MS = 10000  # TurnRules.min_answer_ms
SILENCE_MS = 4000  # TurnRules.silence_ms
# An answer shorter than this ends by the minimum answer time, not by the silence rule.
SHORT_ANSWER_MS = MIN_ANSWER_MS - SILENCE_MS
BUSY_CODES = {"PRACTICE_ACTIVE", "INTERVIEW_BUSY"}  # transient right after a session ends
NOTES = [
    "Clips cannot make an utterance span a question boundary mid-speech; boundary results cover "
    "only the carry-over after an early advance (misattributed_utterances_designed).",
    "advance_audio_after_end_ms is the advance on the audio clock (report ended_ms), after the "
    "conductor waited up to 3 s for pending finals.",
    "Synthetic (say) voices; real recordings may behave differently.",
]
SKIPPED_EVENTS = {"media.ack", "transcript.partial", "feedback", "script.progress", "pong"}


# -- pacing and packets --------------------------------------------------------------------


def chunk_deadline(t0: float, index: int, speed: float = 1.0) -> float:
    """Monotonic time at which chunk `index` has been 'recorded' and may be sent."""
    return t0 + (index + 1) * CHUNK_SAMPLES / SAMPLE_RATE / speed


def encode_audio_packet(sequence: int, origin_ms: int, start_sample: int, pcm: bytes) -> bytes:
    """Protocol-2 audio packet; the timestamp must equal origin + start_sample on the timeline."""
    count = len(pcm) // 2
    timestamp = origin_ms + start_sample * 1000 // SAMPLE_RATE
    return HEADER.pack(2, 2, sequence, timestamp, start_sample, count) + pcm


class SessionClock:
    """Session milliseconds at a local monotonic time, anchored on `session.ready` the way the
    frontend does (server timestamp plus local time since it arrived)."""

    def __init__(self) -> None:
        self._server_ms: int | None = None
        self._local = 0.0

    @property
    def synced(self) -> bool:
        return self._server_ms is not None

    def sync(self, server_ms: int, local: float) -> None:
        self._server_ms, self._local = server_ms, local

    def session_ms(self, local: float) -> int:
        assert self._server_ms is not None
        return int(self._server_ms + (local - self._local) * 1000)


# -- simulated speaker ---------------------------------------------------------------------


@dataclass
class ClipAudio:
    clip: Clip
    pcm: bytes


@dataclass
class ClipPlay:
    question_id: str
    clip_id: str
    start_sample: int
    end_sample: int  # exclusive; equal to start for a clip without sound


class AnswerSpeaker:
    """Decides what the microphone hears: silence, or the clip for the question on screen.

    A clip starts `answer_delay_ms` after its question was shown (stream time) and once the
    previous clip has been spoken to the end, even if the server already moved on (that is how
    an early advance puts the rest of an answer into the next question). Round-1 questions get
    the main clips in order (cycling); round-2 questions get the follow-up clips, or the first
    main clip when there are none.

    Between clips the microphone hears `room_noise` (16 kHz mono PCM16) looped by stream
    position, played forward then backward so the loop has no jump; without it, digital silence.
    """

    def __init__(
        self,
        main: list[ClipAudio],
        follow_ups: list[ClipAudio],
        *,
        answer_delay_ms: int,
        room_noise: bytes = b"",
    ) -> None:
        self._noise = room_noise + mirrored(room_noise)
        self._main = main
        self._follow_ups = follow_ups
        self._delay = answer_delay_ms
        self._seen: set[str] = set()
        self._counts = {1: 0, 2: 0}
        self._waiting: list[tuple[int, str, ClipAudio]] = []  # (ready sample, question, audio)
        self._current: tuple[ClipAudio, int, ClipPlay] | None = None  # audio, cursor, play
        self.plays: list[ClipPlay] = []

    def question_shown(self, question_id: str, round_: int, at_ms: float) -> None:
        if question_id in self._seen:
            return  # a replay shows the same question again
        self._seen.add(question_id)
        index = self._counts.setdefault(round_, 0)
        self._counts[round_] = index + 1
        if round_ >= 2:
            pool = self._follow_ups or self._main[:1]
        else:
            pool = self._main
        audio = pool[index % len(pool)]
        ready = int((at_ms + self._delay) * SAMPLE_RATE / 1000)
        self._waiting.append((ready, question_id, audio))

    def next_chunk(self, start_sample: int, count: int) -> bytes:
        out = self._noise_chunk(start_sample, count)
        position = start_sample
        end = start_sample + count
        while position < end:
            if self._current is None:
                if not self._waiting or self._waiting[0][0] >= end:
                    break
                ready, question_id, audio = self._waiting.pop(0)
                begin = max(position, ready)
                play = ClipPlay(question_id, audio.clip.id, begin, begin)
                self.plays.append(play)
                self._current = (audio, 0, play)
                position = begin
            audio, cursor, play = self._current
            take = min(end - position, len(audio.pcm) // 2 - cursor)
            if take > 0:
                out[(position - start_sample) * 2 : (position - start_sample + take) * 2] = (
                    audio.pcm[cursor * 2 : (cursor + take) * 2]
                )
            cursor += take
            position += take
            play.end_sample = play.start_sample + cursor
            if cursor >= len(audio.pcm) // 2:
                self._current = None
            else:
                self._current = (audio, cursor, play)
        return bytes(out)

    def _noise_chunk(self, start_sample: int, count: int) -> bytearray:
        period = len(self._noise) // 2
        if not period:
            return bytearray(count * 2)
        out = bytearray()
        position = start_sample
        while len(out) < count * 2:
            offset = position % period
            take = min(period - offset, count - len(out) // 2)
            out += self._noise[offset * 2 : (offset + take) * 2]
            position += take
        return out


def mirrored(pcm: bytes) -> bytes:
    """The samples of `pcm` in reverse order."""
    values = array("h", pcm)
    values.reverse()
    return values.tobytes()


# -- metrics -------------------------------------------------------------------------------


@dataclass
class Event:
    name: str
    ts_ms: int  # server timestamp (session clock)
    recv_ms: int  # when the client received it, on the session clock
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class ClipResult:
    question_id: str
    clip_id: str
    kind: str
    expected_reason: str
    advance_reason: str | None
    reason_ok: bool
    expected_premature: bool
    premature: bool
    truth_start_ms: int | None
    truth_end_ms: int | None
    advance_after_end_ms: int | None
    advance_audio_after_end_ms: int | None
    answer_start_error_ms: int | None
    stt_latencies_ms: list[int]
    stt_missing: bool
    utterances: int
    misattributed_utterances: int
    after_expected_premature: bool
    transcript: str


def _stats(values: list[int]) -> dict[str, Any]:
    if not values:
        return {"n": 0}
    ordered = sorted(values)
    p95 = ordered[min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))]
    return {
        "n": len(values),
        "mean": round(statistics.fmean(values)),
        "median": round(statistics.median(values)),
        "p95": p95,
        "max": ordered[-1],
    }


def compute_clip_results(
    events: list[Event],
    plays: list[ClipPlay],
    items: list[dict[str, Any]],
    origin_ms: int,
    clips: dict[str, Clip],
    *,
    tolerance_ms: int = TOLERANCE_MS,
) -> list[ClipResult]:
    finals = {e.data.get("utterance_id"): e for e in events if e.name == "transcript.final"}
    advanced = {e.data["question_id"]: e for e in events if e.name == "interview.advanced"}
    items_by_question = {i["question_id"]: i for i in items}

    def absolute(play: ClipPlay) -> int:
        return origin_ms + play.start_sample * 1000 // SAMPLE_RATE

    segments = {
        id(p): [
            (absolute(p) + a, absolute(p) + b)
            for a, b in (clips[p.clip_id].speech_segments_ms or [])
        ]
        for p in plays
    }

    def origin_play(start_ms: int) -> ClipPlay | None:
        best: tuple[int, ClipPlay] | None = None
        for play in plays:
            for a, b in segments[id(play)]:
                if a - tolerance_ms <= start_ms <= b + tolerance_ms:
                    inside = a <= start_ms <= b
                    distance = 0 if inside else min(abs(start_ms - a), abs(start_ms - b))
                    if best is None or distance < best[0]:
                        best = (distance, play)
        return best[1] if best else None

    latencies: dict[int, list[int]] = {id(p): [] for p in plays}
    counts: dict[int, int] = {id(p): 0 for p in plays}
    misattributed: dict[str, int] = {}
    for item in items:
        for utterance in item.get("utterances", []):
            origin = origin_play(int(utterance["start_ms"]))
            if origin is None:
                continue
            counts[id(origin)] += 1
            if origin.question_id != item["question_id"]:
                misattributed[item["question_id"]] = misattributed.get(item["question_id"], 0) + 1
            final = finals.get(utterance["utterance_id"])
            if final is not None and final.data.get("end_ms") is not None:
                latencies[id(origin)].append(final.recv_ms - int(final.data["end_ms"]))

    results = []
    for index, play in enumerate(plays):
        clip = clips[play.clip_id]
        segs = segments[id(play)]
        truth_start = segs[0][0] if segs else None
        truth_end = segs[-1][1] if segs else None
        recorded = items_by_question.get(play.question_id)
        event = advanced.get(play.question_id)
        reason = event.data.get("reason") if event else None
        ended = recorded.get("ended_ms") if recorded else None
        started = recorded.get("answer_started_ms") if recorded else None
        results.append(
            ClipResult(
                question_id=play.question_id,
                clip_id=clip.id,
                kind=clip.kind,
                expected_reason=clip.expected_reason,
                advance_reason=reason,
                reason_ok=reason == clip.expected_reason,
                expected_premature=clip.expect_premature,
                premature=bool(
                    reason in {"silence", "time_limit"}
                    and ended is not None
                    and truth_end is not None
                    and ended < truth_end
                ),
                truth_start_ms=truth_start,
                truth_end_ms=truth_end,
                advance_after_end_ms=event.ts_ms - truth_end if event and truth_end else None,
                advance_audio_after_end_ms=ended - truth_end
                if ended is not None and truth_end
                else None,
                answer_start_error_ms=started - truth_start
                if started is not None and truth_start is not None
                else None,
                stt_latencies_ms=latencies[id(play)],
                stt_missing=bool(segs) and counts[id(play)] == 0,
                utterances=counts[id(play)],
                misattributed_utterances=misattributed.get(play.question_id, 0),
                after_expected_premature=index > 0
                and clips[plays[index - 1].clip_id].expect_premature,
                transcript=str(recorded.get("transcript", "")) if recorded else "",
            )
        )
    return results


def _answer_ms(r: ClipResult) -> int:
    if r.truth_start_ms is None or r.truth_end_ms is None:
        return 0
    return r.truth_end_ms - r.truth_start_ms


def summarize(results: list[ClipResult]) -> dict[str, Any]:
    ended_by_silence = [
        r
        for r in results
        if r.advance_reason == "silence" and not r.premature and r.advance_after_end_ms is not None
    ]
    long_answers = [r for r in ended_by_silence if _answer_ms(r) >= SHORT_ANSWER_MS]
    short_answers = [r for r in ended_by_silence if _answer_ms(r) < SHORT_ANSWER_MS]
    by_kind: dict[str, list[int]] = {}
    for r in ended_by_silence:
        by_kind.setdefault(r.kind, []).append(r.advance_after_end_ms or 0)
    designed = sum(r.misattributed_utterances for r in results if r.after_expected_premature)
    total = sum(r.misattributed_utterances for r in results)
    return {
        "clips": len(results),
        "clips_with_speech": sum(r.truth_end_ms is not None for r in results),
        "premature": sum(r.premature for r in results),
        "premature_expected": sum(r.premature and r.expected_premature for r in results),
        "premature_unexpected": sum(r.premature and not r.expected_premature for r in results),
        "missed_expected_premature": sum(r.expected_premature and not r.premature for r in results),
        "reason_mismatch": sum(not r.reason_ok for r in results),
        "stt_missing": sum(r.stt_missing for r in results),
        "utterances": sum(r.utterances for r in results),
        "misattributed_utterances": total,
        "misattributed_utterances_designed": designed,
        "misattributed_utterances_unexpected": total - designed,
        "advance_after_end_ms": _stats([r.advance_after_end_ms or 0 for r in long_answers]),
        "advance_after_end_short_answers_ms": _stats(
            [r.advance_after_end_ms or 0 for r in short_answers]
        ),
        "advance_after_end_by_kind_ms": {k: _stats(v) for k, v in by_kind.items()},
        "stt_final_latency_ms": _stats([v for r in results for v in r.stt_latencies_ms]),
        "notes": NOTES,
    }


def compute_round_break(events: list[Event]) -> dict[str, Any] | None:
    stages: dict[str, Event] = {}
    for e in events:
        if e.name == "interview.round_break":
            stages.setdefault(str(e.data.get("stage")), e)
    if not stages:
        return None
    if "skipped" in stages:
        count = int(stages["skipped"].data.get("follow_up_count", 0))
        return {"skipped": True, "follow_up_count": count}

    def at(name: str, stage: str | None = None) -> int | None:
        if stage is not None:
            return stages[stage].ts_ms if stage in stages else None
        found = [e.ts_ms for e in events if e.name == name]
        return found[0] if found else None

    def diff(later: int | None, earlier: int | None) -> int | None:
        return None if later is None or earlier is None else later - earlier

    suspending = at("", "suspending")
    last_advance = next(
        (
            e.ts_ms
            for e in reversed(events)
            if e.name == "interview.advanced" and suspending is not None and e.ts_ms <= suspending
        ),
        None,
    )
    resumed = at("session.resumed")
    round_two = next(
        (
            e.ts_ms
            for e in events
            if e.name == "interview.question" and int(e.data.get("round", 1)) >= 2
        ),
        None,
    )
    resuming = stages.get("resuming")
    return {
        "skipped": False,
        "follow_up_count": int(resuming.data.get("follow_up_count", 0)) if resuming else 0,
        "pre_break_wait_ms": diff(suspending, last_advance),
        "teardown_ms": diff(at("", "generating"), suspending),
        "follow_up_generation_ms": diff(at("", "resuming"), at("", "generating")),
        "restart_ms": diff(resumed, at("", "resuming")),
        "total_ms": diff(resumed, suspending),
        "to_first_round_two_question_ms": diff(round_two, resumed),
    }


def format_table(
    set_name: str, results: list[ClipResult], round_break: dict[str, Any] | None
) -> str:
    def cell(value: Any) -> str:
        return "-" if value is None else str(value)

    lines = [
        f"== {set_name}",
        "clip         reason(exp/act)         adv-after-end  audio-adv  premature  "
        "stt-final(max)  misattr",
    ]
    for r in results:
        stt = max(r.stt_latencies_ms) if r.stt_latencies_ms else None
        flag = "yes" if r.premature else "no"
        if r.expected_premature:
            flag += "(expected)"
        marker = "*" if r.after_expected_premature else " "
        lines.append(
            f"{r.clip_id:<11}{marker} {r.expected_reason + '/' + cell(r.advance_reason):<23} "
            f"{cell(r.advance_after_end_ms):>13}  {cell(r.advance_audio_after_end_ms):>9}  "
            f"{flag:<9}  {cell(stt):>14}  {r.misattributed_utterances:>7}"
        )
    if any(r.after_expected_premature for r in results):
        lines.append(
            "* follows an expected early advance: carried-over speech lands here by design"
        )
    if round_break:
        phases = ", ".join(f"{k}={cell(v)}" for k, v in round_break.items())
        lines.append(f"round break (ms): {phases}")
    return "\n".join(lines)


# -- live session --------------------------------------------------------------------------


@dataclass
class SessionLog:
    events: list[Event] = field(default_factory=list)
    origin_ms: int = 0
    report: dict[str, Any] = field(default_factory=dict)
    errors: list[dict[str, Any]] = field(default_factory=list)
    seconds: float = 0.0


async def run_session(
    ws_url: str,
    interview_id: str,
    question_ids: list[str],
    speaker: AnswerSpeaker,
    *,
    delivery: bool = False,
    timeout: float = 900.0,
    speed: float = 1.0,
    allow_fast: bool = False,
) -> SessionLog:
    """Run one interview over the socket. `speed` > 1 sends audio faster than real time, which
    a real server cannot follow (its clock and the audio timeline drift apart); it exists only
    for tests against a fake server and needs `allow_fast=True`."""
    if speed != 1.0 and not allow_fast:
        raise ValueError("speed other than 1.0 is for tests only (allow_fast=True)")
    import websockets  # imported here so the pure parts need no network library

    log = SessionLog()
    clock = SessionClock()
    ready, running, finished, completed = (asyncio.Event() for _ in range(4))
    state: dict[str, Any] = {"t0": 0.0, "session_id": None, "sequence": 0}
    started = time.monotonic()

    async with websockets.connect(ws_url, max_size=None, ping_interval=None) as ws:

        async def control(event: str, data: dict[str, Any]) -> None:
            state["sequence"] += 1
            stamp = clock.session_ms(time.monotonic()) if clock.synced else 0
            await ws.send(
                json.dumps(
                    {
                        "event": event,
                        "version": 2,
                        "session_id": state["session_id"],
                        "sequence": state["sequence"],
                        "module": "system",
                        "level": "info",
                        "timestamp_ms": stamp,
                        "data": data,
                    }
                )
            )

        async def reader() -> None:
            async for raw in ws:
                now = time.monotonic()
                message = json.loads(raw)
                name, ts, data = message["event"], int(message["timestamp_ms"]), message["data"]
                if name == "session.ready":
                    clock.sync(ts, now)
                    state["session_id"] = message["session_id"]
                    ready.set()
                if name in SKIPPED_EVENTS:
                    continue
                if name == "session.completed":
                    log.report = data.get("report", {})
                    data = {k: v for k, v in data.items() if k != "report"}
                log.events.append(
                    Event(name, ts, clock.session_ms(now) if clock.synced else ts, data)
                )
                if name == "session.running":
                    log.origin_ms = int(data["audio_origin_ms"])
                    state["t0"] = now
                    running.set()
                elif name == "interview.question":
                    shown_at = (now - state["t0"]) * 1000
                    speaker.question_shown(
                        str(data["question_id"]), int(data.get("round", 1)), shown_at
                    )
                elif name == "interview.finished":
                    finished.set()
                elif name == "session.completed":
                    completed.set()
                elif name == "error":
                    log.errors.append({"ts_ms": ts, **data})

        async def stream() -> None:
            index = 0
            while True:
                delay = chunk_deadline(state["t0"], index, speed) - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
                start = index * CHUNK_SAMPLES
                pcm = speaker.next_chunk(start, CHUNK_SAMPLES)
                await ws.send(encode_audio_packet(index + 1, log.origin_ms, start, pcm))
                index += 1

        reading = asyncio.create_task(reader())
        streaming: asyncio.Task[None] | None = None

        async def wait_for(flag: asyncio.Event, seconds: float, what: str) -> None:
            waiter = asyncio.create_task(flag.wait())
            done, _ = await asyncio.wait(
                {waiter, reading}, timeout=seconds, return_when=asyncio.FIRST_COMPLETED
            )
            waiter.cancel()
            if waiter not in done:
                reason = "connection closed" if reading in done else "timed out"
                raise RuntimeError(f"{what}: {reason}; errors={log.errors}")

        try:
            await control(
                "session.start",
                {
                    "mode": "interview",
                    "interview": {"interview_id": interview_id, "question_ids": question_ids},
                    "settings": {
                        "gaze_enabled": False,
                        "karaoke_guide_enabled": False,
                        "delivery_enabled": delivery,
                    },
                },
            )
            await wait_for(ready, 130, "session.ready")
            await control("calibration.start", {})
            await wait_for(running, 30, "session.running")
            streaming = asyncio.create_task(stream())
            await wait_for(finished, timeout, "interview.finished")
            streaming.cancel()
            await asyncio.gather(streaming, return_exceptions=True)
            await control("session.end", {"incomplete": False})
            await wait_for(completed, 60, "session.completed")
        finally:
            if streaming is not None:
                streaming.cancel()
                await asyncio.gather(streaming, return_exceptions=True)
            reading.cancel()
            await asyncio.gather(reading, return_exceptions=True)
    log.seconds = round(time.monotonic() - started, 2)
    return log


# -- REST ----------------------------------------------------------------------------------


def load_documents(set_dir: Path) -> list[dict[str, str]]:
    from app.modules.interview.documents import DocumentExtractor, DocumentKind

    kinds = {
        "cover_letter": DocumentKind.COVER_LETTER,
        "resume": DocumentKind.RESUME,
        "portfolio": DocumentKind.PORTFOLIO,
    }
    files = [
        (kinds[p.stem], p.name, p.read_bytes())
        for p in sorted(set_dir.iterdir())
        if p.stem in kinds
    ]
    documents = DocumentExtractor().extract_many(files)
    return [{"kind": d.kind.value, "text": d.text} for d in documents]


async def create_plan(http: Any, api: str, set_name: str) -> tuple[dict[str, Any], float]:
    documents = await asyncio.to_thread(load_documents, FIXTURES / set_name)
    started = time.monotonic()
    response = await http.post(f"{api}/interview/plans", json={"documents": documents})
    response.raise_for_status()
    return response.json(), round(time.monotonic() - started, 2)


def make_http_client(base_url: str, origin: str, *, transport: Any = None) -> Any:
    """httpx client that sends a browser `Origin`, which the interview endpoints require."""
    import httpx

    return httpx.AsyncClient(
        base_url=base_url, timeout=900.0, headers={"Origin": origin}, transport=transport
    )


async def run_evaluation(
    http: Any, api: str, interview_id: str, *, retry_delay: float = 1.0
) -> dict[str, Any]:
    """Fetch the evaluation (ndjson) and time it. Only a busy-models 409 is retried (the models
    are released a moment after `session.completed`); a stream that ends without a final frame
    is reported as incomplete, not requested again (that could start a second evaluation)."""
    started = time.monotonic()
    stages: list[dict[str, Any]] = []
    for _ in range(10):
        async with http.stream(
            "GET",
            f"{api}/interview/{interview_id}/evaluation",
            headers={"accept": "application/x-ndjson"},
        ) as response:
            if response.status_code != 200:
                body = (await response.aread()).decode(errors="replace")
                try:
                    code = json.loads(body)["error"]["code"]
                except (ValueError, KeyError, TypeError):
                    code = f"HTTP {response.status_code}"
                if response.status_code == 409 and code in BUSY_CODES:
                    await asyncio.sleep(retry_delay)
                    continue
                return {"error": code}
            async for line in response.aiter_lines():
                if not line.strip():
                    continue
                frame = json.loads(line)
                elapsed = round(time.monotonic() - started, 2)
                if frame["event"] == "progress":
                    stages.append({**frame["data"], "t": elapsed})
                elif frame["event"] == "complete":
                    items = frame["data"].get("items", [])
                    return {"seconds": elapsed, "stages": stages, "items": len(items)}
                else:
                    code = frame["data"].get("code")
                    return {"error": code, "seconds": elapsed, "stages": stages}
            return {
                "error": "stream ended without a final frame",
                "incomplete": True,
                "seconds": round(time.monotonic() - started, 2),
                "stages": stages,
            }
    return {"error": "models stayed busy"}


async def measure_sets(
    names: list[str],
    run_one: Callable[[str], Awaitable[dict[str, Any]]],
    write: Callable[[list[dict[str, Any]]], None],
) -> list[dict[str, Any]]:
    """Run the sets one after another; a failing set is recorded and the report is written after
    every set, so finished sets are never lost."""
    results: list[dict[str, Any]] = []
    for name in names:
        try:
            results.append(await run_one(name))
        except Exception as exc:  # one broken set must not discard the others
            print(f"!! {name} failed: {exc}", flush=True)
            results.append({"set": name, "error": f"{type(exc).__name__}: {exc}"})
        write(results)
    return results


async def run_set(name: str, args: argparse.Namespace, http: Any) -> dict[str, Any]:
    root = Path(args.answers) / name
    manifest = load_manifest(root / "manifest.json")

    def audio(clip: Clip) -> ClipAudio:
        return ClipAudio(clip, read_pcm16(root / clip.file) if clip.file else b"")

    mains = [audio(c) for c in manifest.main_clips()]
    follow_ups = [audio(c) for c in manifest.follow_up_clips()]
    clips = {c.id: c for c in manifest.clips}
    api = args.api_prefix
    plan, plan_seconds = await create_plan(http, api, name)
    round_one = [q["id"] for q in plan["questions"] if q.get("round", 1) == 1]
    question_ids = round_one[: args.max_questions]
    noise = read_pcm16(Path(args.room_noise)) if args.room_noise else b""
    speaker = AnswerSpeaker(
        mains, follow_ups, answer_delay_ms=args.answer_delay_ms, room_noise=noise
    )
    ws_url = args.base_url.replace("http", "ws", 1) + f"{api}/ws/practice-demo?protocol=2"
    print(f"== {name}: {len(question_ids)} questions, streaming at real-time pace", flush=True)
    log = await run_session(
        ws_url,
        plan["interview_id"],
        question_ids,
        speaker,
        delivery=args.delivery,
        timeout=args.timeout,
    )
    items = log.report.get("interview_items", [])
    results = compute_clip_results(log.events, speaker.plays, items, log.origin_ms, clips)
    round_break = compute_round_break(log.events)
    print(format_table(name, results, round_break), flush=True)
    evaluation = None
    if not args.skip_evaluation:
        evaluation = await run_evaluation(http, api, plan["interview_id"])
        print(f"evaluation: {json.dumps(evaluation.get('seconds', evaluation))}", flush=True)
    return {
        "set": name,
        "interview_id": plan["interview_id"],
        "plan_seconds": plan_seconds,
        "question_ids": question_ids,
        "session_seconds": log.seconds,
        "audio_origin_ms": log.origin_ms,
        "clips": [asdict(r) for r in results],
        "plays": [asdict(p) for p in speaker.plays],
        "summary": summarize(results),
        "round_break": round_break,
        "evaluation": evaluation,
        "errors": log.errors,
        "events": [asdict(e) for e in log.events],
    }


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sets", nargs="*", default=["a_ai_engineer", "b_backend", "c_frontend"])
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--origin", default="http://127.0.0.1:5173", help="browser Origin to send")
    parser.add_argument("--api-prefix", default="/api/v1")
    parser.add_argument(
        "--answers",
        default=str(ANSWERS_DIR),
        help="answer root; use a separate folder for real recordings",
    )
    parser.add_argument("--out", default=str(ROOT / "experiments/interview/replay.json"))
    parser.add_argument(
        "--max-questions",
        type=int,
        default=8,
        help="round-1 questions to ask (default 8: the plan's evaluation baseline; clips cycle)",
    )
    parser.add_argument("--answer-delay-ms", type=int, default=1500)
    parser.add_argument(
        "--room-noise",
        help="16 kHz mono WAV of room noise to send between clips instead of digital silence",
    )
    parser.add_argument("--delivery", action="store_true", help="keep delivery analysis on")
    parser.add_argument("--skip-evaluation", action="store_true")
    parser.add_argument("--timeout", type=float, default=900.0, help="seconds per interview")
    args = parser.parse_args()
    out = Path(args.out)

    def write(results: list[dict[str, Any]]) -> None:
        done = [ClipResult(**c) for r in results for c in r.get("clips", [])]
        report = {
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "base_url": args.base_url,
            "answer_delay_ms": args.answer_delay_ms,
            "max_questions": args.max_questions,
            "sets": results,
            "summary": summarize(done),
        }
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2))

    async with make_http_client(args.base_url, args.origin) as http:
        results = await measure_sets(args.sets, lambda name: run_set(name, args, http), write)
    overall = summarize([ClipResult(**c) for r in results for c in r.get("clips", [])])
    print("== overall:", json.dumps(overall, ensure_ascii=False))
    print(f"wrote {out}")


if __name__ == "__main__":
    asyncio.run(main())
