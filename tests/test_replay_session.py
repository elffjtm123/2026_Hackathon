"""run_session against an in-process fake of the interview socket (protocol 2)."""

from __future__ import annotations

import json
import struct
import time
from uuid import uuid4

from websockets.asyncio.server import serve

from app.realtime.media import decode_media_v2
from scripts.interview_answers import Clip
from scripts.replay_interview import AnswerSpeaker, ClipAudio, compute_round_break, run_session

SESSION_ID = uuid4()


def clip(clip_id: str, role: str = "main", slot: int | None = 0, voiced: bool = True) -> ClipAudio:
    samples = 4800 if voiced else 0
    return ClipAudio(
        Clip(
            clip_id,
            "good",
            f"{clip_id}.wav" if voiced else None,
            slot,
            role,
            "silence" if voiced else "no_response",
            [(0, 300)] if voiced else None,
        ),
        struct.pack("<h", 900) * samples,
    )


async def test_run_session_follows_the_protocol_and_records_the_flow() -> None:
    started = time.monotonic()
    sequence = 0
    problems: list[str] = []

    def now_ms() -> int:
        return int((time.monotonic() - started) * 1000)

    async def handler(ws) -> None:
        nonlocal sequence
        origin = 0
        chunks = 0

        async def send(event: str, data: dict | None = None) -> None:
            nonlocal sequence
            sequence += 1
            await ws.send(
                json.dumps(
                    {
                        "event": event,
                        "version": 2,
                        "session_id": str(SESSION_ID),
                        "sequence": sequence,
                        "timestamp_ms": now_ms(),
                        "module": "system",
                        "level": "info",
                        "data": data or {},
                    }
                )
            )

        async for message in ws:
            if isinstance(message, bytes):
                try:
                    decode_media_v2(message, SESSION_ID, origin)
                except ValueError as exc:
                    problems.append(str(exc))
                chunks += 1
                if chunks == 10:
                    await send(
                        "transcript.final",
                        {"utterance_id": "u1", "start_ms": origin + 100, "end_ms": origin + 400},
                    )
                    await send("interview.advanced", {"question_id": "q1", "reason": "silence"})
                    await send("interview.question", {"question_id": "q2", "round": 1})
                elif chunks == 20:
                    await send("interview.advanced", {"question_id": "q2", "reason": "no_response"})
                    await send("interview.round_break", {"stage": "suspending"})
                    await send("interview.round_break", {"stage": "generating"})
                    await send("interview.round_break", {"stage": "resuming", "follow_up_count": 1})
                    await send("session.resumed", {"audio_origin_ms": origin})
                    await send("interview.question", {"question_id": "f1", "round": 2})
                elif chunks == 30:
                    await send("interview.advanced", {"question_id": "f1", "reason": "silence"})
                    await send("interview.finished")
                continue
            event = json.loads(message)
            if event["event"] == "session.start":
                interview = event["data"]["interview"]
                if (interview["question_ids"], event["data"]["settings"]["gaze_enabled"]) != (
                    ["q1", "q2"],
                    False,
                ):
                    problems.append("bad session.start")
                await send("session.ready", {"modules": {}})
            elif event["event"] == "calibration.start":
                origin = now_ms()
                await send(
                    "session.running", {"audio_origin_ms": origin, "running_started_ms": origin}
                )
                await send("interview.question", {"question_id": "q1", "round": 1})
            elif event["event"] == "session.end":
                await send(
                    "session.completed",
                    {"report": {"interview_items": [{"question_id": "q1", "utterances": []}]}},
                )

    speaker = AnswerSpeaker(
        [clip("good"), clip("none", slot=1, voiced=False)],
        [clip("fu", role="follow_up", slot=None)],
        answer_delay_ms=20,
    )
    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        log = await run_session(
            f"ws://127.0.0.1:{port}/",
            "iv-1",
            ["q1", "q2"],
            speaker,
            timeout=20,
            speed=10.0,
            allow_fast=True,
        )

    assert problems == []
    assert [p.clip_id for p in speaker.plays] == ["good", "none", "fu"]
    names = [e.name for e in log.events]
    assert names[0] == "session.ready" and names[-1] == "session.completed"
    assert "interview.finished" in names
    assert log.report["interview_items"][0]["question_id"] == "q1"
    assert log.origin_ms > 0 and log.errors == []
    final = next(e for e in log.events if e.name == "transcript.final")
    assert final.recv_ms >= final.ts_ms - 50
    break_ = compute_round_break(log.events)
    assert break_ is not None and break_["follow_up_count"] == 1 and break_["skipped"] is False


async def test_fast_pacing_is_refused_without_the_test_flag() -> None:
    import pytest

    speaker = AnswerSpeaker([clip("good")], [], answer_delay_ms=0)
    with pytest.raises(ValueError):
        await run_session("ws://127.0.0.1:1/", "iv", ["q1"], speaker, speed=2.0)
