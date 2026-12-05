"""Pure parts of the interview replay script: pacing, packet format, the simulated speaker and
the metrics computed from an event log. No server, no models."""

from __future__ import annotations

import json
import struct
from uuid import uuid4

import httpx
import pytest

from app.realtime.media import decode_media_v2
from scripts.interview_answers import Clip
from scripts.replay_interview import (
    CHUNK_SAMPLES,
    NOTES,
    AnswerSpeaker,
    ClipAudio,
    ClipPlay,
    Event,
    chunk_deadline,
    compute_clip_results,
    compute_round_break,
    create_plan,
    encode_audio_packet,
    make_http_client,
    measure_sets,
    run_evaluation,
    summarize,
)


def test_chunk_deadline_paces_at_real_time() -> None:
    assert chunk_deadline(10.0, 0) == pytest.approx(10.2)
    assert chunk_deadline(10.0, 4) == pytest.approx(11.0)
    assert chunk_deadline(0.0, 49) == pytest.approx(10.0)


def test_audio_packet_follows_the_servers_timeline_rules() -> None:
    pcm = bytes(CHUNK_SAMPLES * 2)
    raw = encode_audio_packet(3, origin_ms=1234, start_sample=6400, pcm=pcm)
    media = decode_media_v2(raw, uuid4(), 1234)  # raises on a wrong timestamp or length
    assert (media.sequence, media.start_sample, media.sample_count) == (3, 6400, CHUNK_SAMPLES)
    assert media.timestamp_ms == 1234 + 400
    assert media.format == "pcm16"


# -- speaker -------------------------------------------------------------------------------


def clip(clip_id: str, segments: list[tuple[int, int]] | None, **kw) -> Clip:
    return Clip(
        id=clip_id,
        kind=kw.pop("kind", "good"),
        file=f"{clip_id}.wav" if segments else None,
        slot=kw.pop("slot", 0),
        role=kw.pop("role", "main"),
        expected_reason="silence" if segments else "no_response",
        speech_segments_ms=segments,
        **kw,
    )


def audio(clip_id: str, samples: int, value: int = 1000, **kw) -> ClipAudio:
    segments = [(0, samples // 16)] if samples else None
    return ClipAudio(clip(clip_id, segments, **kw), struct.pack("<h", value) * samples)


def nonzero(chunk: bytes) -> int:
    return sum(1 for (v,) in struct.iter_unpack("<h", chunk) if v)


def test_speaker_stays_silent_until_a_question_plus_delay() -> None:
    speaker = AnswerSpeaker([audio("a", 8000)], [], answer_delay_ms=500)
    assert nonzero(speaker.next_chunk(0, CHUNK_SAMPLES)) == 0
    speaker.question_shown("q1", 1, at_ms=1000)  # ready at 1500 ms = sample 24000
    chunk = speaker.next_chunk(22400, CHUNK_SAMPLES)  # covers samples 22400..25600
    assert nonzero(chunk) == 1600  # silent for 1600 samples, then 1600 samples of the clip
    assert speaker.plays[0].start_sample == 24000
    assert speaker.plays[0].question_id == "q1" and speaker.plays[0].clip_id == "a"
    assert nonzero(speaker.next_chunk(25600, CHUNK_SAMPLES)) == 3200
    assert nonzero(speaker.next_chunk(28800, CHUNK_SAMPLES)) == 3200
    tail = speaker.next_chunk(32000, CHUNK_SAMPLES)  # clip has 8000 samples: ends at 32000
    assert nonzero(tail) == 0
    assert speaker.plays[0].end_sample == 32000


def test_next_question_waits_for_the_clip_still_playing() -> None:
    speaker = AnswerSpeaker([audio("a", 6400), audio("b", 3200, slot=1)], [], answer_delay_ms=0)
    speaker.question_shown("q1", 1, at_ms=0)
    speaker.question_shown("q2", 1, at_ms=100)  # shown while q1's clip is still being spoken
    for start in range(0, 16000, CHUNK_SAMPLES):
        speaker.next_chunk(start, CHUNK_SAMPLES)
    first, second = speaker.plays
    assert (first.start_sample, first.end_sample) == (0, 6400)
    assert second.question_id == "q2" and second.start_sample == 6400


def test_no_answer_clip_is_recorded_without_sound() -> None:
    speaker = AnswerSpeaker([audio("none", 0, kind="none")], [], answer_delay_ms=200)
    speaker.question_shown("q1", 1, at_ms=0)
    assert nonzero(speaker.next_chunk(0, CHUNK_SAMPLES)) == 0
    assert speaker.plays == []  # the user would answer from sample 3200 on
    assert nonzero(speaker.next_chunk(3200, CHUNK_SAMPLES)) == 0
    play = speaker.plays[0]
    assert play.clip_id == "none" and play.start_sample == play.end_sample == 3200


def test_clip_choice_cycles_main_clips_and_uses_follow_ups_in_round_two() -> None:
    mains = [audio("a", 160), audio("b", 160, slot=1)]
    follow = audio("f", 160, role="follow_up", slot=None)
    speaker = AnswerSpeaker(mains, [follow], answer_delay_ms=0)
    for i, (qid, rnd) in enumerate([("q1", 1), ("q2", 1), ("q3", 1), ("f1", 2)]):
        speaker.question_shown(qid, rnd, at_ms=i * 1000)
        speaker.question_shown(qid, rnd, at_ms=i * 1000 + 50)  # a replay shows it again
        speaker.next_chunk(i * 16000, 3200)
    assert [p.clip_id for p in speaker.plays] == ["a", "b", "a", "f"]


def test_round_two_falls_back_to_the_first_main_clip() -> None:
    speaker = AnswerSpeaker([audio("a", 160), audio("b", 160, slot=1)], [], answer_delay_ms=0)
    speaker.question_shown("f1", 2, at_ms=0)
    speaker.next_chunk(0, 3200)
    assert speaker.plays[0].clip_id == "a"


def samples(chunk: bytes) -> list[int]:
    return [v for (v,) in struct.iter_unpack("<h", chunk)]


def test_room_noise_fills_the_gaps_and_loops_without_a_jump() -> None:
    noise = struct.pack("<3h", 5, 6, 7)
    speaker = AnswerSpeaker([audio("a", 4, value=1000)], [], answer_delay_ms=0, room_noise=noise)
    assert samples(speaker.next_chunk(0, 8)) == [5, 6, 7, 7, 6, 5, 5, 6]  # mirrored loop
    speaker.question_shown("q1", 1, at_ms=0)  # ready at sample 0, starts at the next chunk
    assert samples(speaker.next_chunk(8, 8)) == [1000] * 4 + [5, 6, 7, 7]


def test_without_room_noise_the_gaps_stay_digital_silence() -> None:
    speaker = AnswerSpeaker([audio("a", 4)], [], answer_delay_ms=0)
    assert samples(speaker.next_chunk(0, 8)) == [0] * 8


# -- metrics -------------------------------------------------------------------------------

ORIGIN = 1000


def ev(name: str, ts: int, recv: int | None = None, **data) -> Event:
    return Event(name, ts, ts if recv is None else recv, data)


def utt(utterance_id: str, start: int, end: int) -> dict:
    return {
        "utterance_id": utterance_id,
        "start_ms": start,
        "end_ms": end,
        "text": "x",
        "voiced_ms": end - start,
    }


def item(qid: str, *, ended: int, started: int | None, utterances: list[dict]) -> dict:
    return {
        "question_id": qid,
        "ended_ms": ended,
        "answer_started_ms": started,
        "advance_reason": "silence",
        "utterances": utterances,
        "transcript": "x",
    }


def test_clip_metrics_for_a_normal_answer() -> None:
    clips = {"good": clip("good", [(300, 5300)])}
    plays = [ClipPlay("q1", "good", start_sample=32000, end_sample=32000 + 5800 * 16)]
    # clip starts at 1000 + 2000 = 3000 ms, speech 3300..8300
    events = [
        ev("interview.question", 2000, question_id="q1", round=1),
        ev("transcript.final", 8300, recv=8900, utterance_id="u1", start_ms=3400, end_ms=8200),
        ev("interview.advanced", 12500, question_id="q1", reason="silence"),
    ]
    items = [item("q1", ended=12400, started=3350, utterances=[utt("u1", 3400, 8200)])]
    (result,) = compute_clip_results(events, plays, items, ORIGIN, clips)
    assert result.advance_reason == "silence" and result.reason_ok
    assert result.advance_after_end_ms == 4200  # 12500 - 8300
    assert result.advance_audio_after_end_ms == 4100  # 12400 - 8300
    assert result.premature is False
    assert result.answer_start_error_ms == 50
    assert result.stt_latencies_ms == [700]
    assert result.misattributed_utterances == 0


def test_advancing_inside_a_pause_is_premature_and_splits_the_clip() -> None:
    clips = {
        "p": clip("p", [(0, 3000), (7600, 9000)], kind="pause_long", expect_premature=True),
        "n": clip("n", None, kind="none", slot=1),
    }
    # clip starts at 1000 + 1000 = 2000 ms: speech 2000..5000 and 9600..11000
    plays = [
        ClipPlay("q1", "p", start_sample=16000, end_sample=16000 + 9000 * 16),
        ClipPlay("q2", "n", start_sample=200000, end_sample=200000),
    ]
    events = [
        ev("interview.advanced", 9100, question_id="q1", reason="silence"),
        ev("interview.advanced", 40000, question_id="q2", reason="no_response"),
    ]
    items = [
        item("q1", ended=9000, started=2000, utterances=[utt("u1", 2000, 5000)]),
        # the second half of q1's answer arrives after the advance and lands on q2
        item("q2", ended=40000, started=None, utterances=[utt("u2", 9600, 11000)]),
    ]
    first, second = compute_clip_results(events, plays, items, ORIGIN, clips)
    assert first.premature is True and first.expected_premature is True
    assert first.misattributed_utterances == 0
    assert second.misattributed_utterances == 1
    assert second.advance_reason == "no_response" and second.reason_ok
    assert second.advance_after_end_ms is None and second.premature is False


def test_missing_item_and_wrong_reason_are_reported() -> None:
    clips = {"good": clip("good", [(0, 1000)])}
    plays = [ClipPlay("q1", "good", start_sample=0, end_sample=16000)]
    events = [ev("interview.advanced", 3000, question_id="q1", reason="time_limit")]
    (result,) = compute_clip_results(events, plays, [], ORIGIN, clips)
    assert result.reason_ok is False
    assert result.stt_latencies_ms == [] and result.stt_missing is True


def test_summary_separates_short_answers_kinds_and_designed_outcomes() -> None:
    clips = {
        "long": clip("long", [(0, 8000)], kind="good"),
        "short": clip("short", [(0, 2000)], kind="short"),
        "early": clip("early", [(0, 3000), (7600, 9000)], kind="pause_long", expect_premature=True),
    }
    gap = 320000  # 20 s apart on the audio timeline
    plays = [
        ClipPlay("q1", "long", start_sample=0, end_sample=16000),  # speech 1000..9000
        ClipPlay("q2", "short", start_sample=gap, end_sample=gap + 16000),  # 21000..23000
        ClipPlay("q3", "early", start_sample=2 * gap, end_sample=2 * gap + 16000),
        # q3: speech 41000..44000 and 48600..50000
        ClipPlay("q4", "long", start_sample=3 * gap, end_sample=3 * gap + 16000),  # 61000..69000
    ]
    events = [
        ev("interview.advanced", 13000, question_id="q1", reason="silence"),
        ev("interview.advanced", 31000, question_id="q2", reason="silence"),  # min answer time
        ev("interview.advanced", 48100, question_id="q3", reason="silence"),
        ev("interview.advanced", 73000, question_id="q4", reason="silence"),
    ]
    items = [
        item("q1", ended=12900, started=1000, utterances=[utt("u1", 1000, 9000)]),
        item("q2", ended=30900, started=21000, utterances=[utt("u2", 21000, 23000)]),
        item("q3", ended=48000, started=41000, utterances=[utt("u3", 41000, 44000)]),
        # the rest of q3's answer (from 48600) lands on q4, by design
        item(
            "q4",
            ended=72900,
            started=48600,
            utterances=[utt("u4", 48600, 50000), utt("u5", 61000, 69000)],
        ),
    ]
    results = compute_clip_results(events, plays, items, ORIGIN, clips)
    assert [r.after_expected_premature for r in results] == [False, False, False, True]
    summary = summarize(results)
    assert summary["advance_after_end_ms"]["n"] == 2  # q1 (4000) and q4 (4000)
    assert summary["advance_after_end_ms"]["max"] == 4000
    assert summary["advance_after_end_short_answers_ms"] == {
        "n": 1,
        "mean": 8000,
        "median": 8000,
        "p95": 8000,
        "max": 8000,
    }
    assert summary["advance_after_end_by_kind_ms"]["good"]["n"] == 2
    assert summary["premature_expected"] == 1 and summary["premature_unexpected"] == 0
    assert summary["misattributed_utterances"] == 1
    assert summary["misattributed_utterances_designed"] == 1
    assert summary["misattributed_utterances_unexpected"] == 0
    assert summary["notes"] == NOTES


def test_round_break_phases_from_server_timestamps() -> None:
    events = [
        ev("interview.advanced", 100000, question_id="q6", reason="silence"),
        ev("interview.round_break", 101000, stage="suspending"),
        ev("session.suspended", 101100),
        ev("interview.round_break", 101200, stage="generating"),
        ev("interview.round_break", 110200, stage="resuming", follow_up_count=2),
        ev("session.resumed", 114200),
        ev("interview.question", 114300, question_id="f1", round=2),
    ]
    assert compute_round_break(events) == {
        "skipped": False,
        "follow_up_count": 2,
        "pre_break_wait_ms": 1000,
        "teardown_ms": 200,
        "follow_up_generation_ms": 9000,
        "restart_ms": 4000,
        "total_ms": 13200,
        "to_first_round_two_question_ms": 100,
    }


def test_round_break_skipped_or_absent() -> None:
    assert compute_round_break([ev("interview.finished", 5)]) is None
    skipped = [
        ev("interview.advanced", 1000, question_id="q1", reason="silence"),
        ev("interview.round_break", 1100, stage="skipped", follow_up_count=0),
    ]
    assert compute_round_break(skipped) == {"skipped": True, "follow_up_count": 0}


# -- REST client and runner robustness -----------------------------------------------------


def mock_client(handler, **kw) -> httpx.AsyncClient:
    return make_http_client(
        "http://test", "http://127.0.0.1:5173", transport=httpx.MockTransport(handler), **kw
    )


async def test_rest_calls_carry_the_browser_origin() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"interview_id": "iv", "questions": []})

    async with mock_client(handler) as http:
        plan, _ = await create_plan(http, "/api/v1", "a_ai_engineer")
    assert plan["interview_id"] == "iv"
    assert seen[0].url.path == "/api/v1/interview/plans"
    assert seen[0].headers["origin"] == "http://127.0.0.1:5173"
    assert json.loads(seen[0].content)["documents"]


def ndjson(*frames: dict) -> httpx.Response:
    return httpx.Response(200, text="".join(json.dumps(f) + "\n" for f in frames))


def busy(code: str) -> httpx.Response:
    return httpx.Response(409, json={"error": {"code": code, "message": "m"}})


async def test_evaluation_retries_only_while_models_are_busy() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return busy("PRACTICE_ACTIVE")
        return ndjson(
            {"event": "progress", "data": {"stage": "loading"}},
            {"event": "complete", "data": {"items": [{}, {}]}},
        )

    async with mock_client(handler) as http:
        result = await run_evaluation(http, "/api/v1", "iv", retry_delay=0)
    assert result["items"] == 2 and result["stages"][0]["stage"] == "loading"
    assert len(calls) == 2


async def test_evaluation_fails_fast_on_other_errors() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return busy("LOCAL_MODE_REQUIRED")

    async with mock_client(handler) as http:
        result = await run_evaluation(http, "/api/v1", "iv", retry_delay=0)
    assert result["error"] == "LOCAL_MODE_REQUIRED" and len(calls) == 1


async def test_evaluation_stream_without_final_frame_is_incomplete_and_not_repeated() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return ndjson({"event": "progress", "data": {"stage": "loading"}})

    async with mock_client(handler) as http:
        result = await run_evaluation(http, "/api/v1", "iv", retry_delay=0)
    assert result["incomplete"] is True and len(calls) == 1


async def test_a_failing_set_does_not_lose_finished_sets() -> None:
    written: list[list[dict]] = []

    async def run_one(name: str) -> dict:
        if name == "b":
            raise RuntimeError("socket closed")
        return {"set": name, "clips": []}

    results = await measure_sets(["a", "b", "c"], run_one, lambda r: written.append(list(r)))
    assert [r["set"] for r in results] == ["a", "b", "c"]
    assert results[1] == {"set": "b", "error": "RuntimeError: socket closed"}
    assert [len(w) for w in written] == [1, 2, 3]
    assert written[0][0]["set"] == "a"
