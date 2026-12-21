"""Turn-to-audio map on the actual native pipeline with synthetic PCM only.

The recorder, system writer, AEC lifecycle, batch coordinator, segment rotation
and Stop run unreplaced; only the hardware stream and the speech daemon are
synthetic. The oracle is the fed PCM itself: the frames the map locates must
equal what was fed, so a field that is merely present cannot pass.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import time
from unittest.mock import patch

import numpy as np
import pytest

from scarecrow.batch_jobs.dropped_intervals import SIDECAR_NAME
from scarecrow.session.archive_spans import ArchiveSpanError
from scarecrow.session.archive_turn_spans import load_archive_turn_spans
from scarecrow.turn_audio_map import SCHEMA, build_turn_audio_map
from tests.native_pipeline_harness import (
    _settle_aec,
    inject_mic_burst,
    is_transcript,
    native_pipeline,
    wait_for_event,
    wait_for_sys_archive_acks,
)

CHUNKS_LOUD, CHUNKS_QUIET = 10, 13


def _stt(audio, **_kwargs):
    """Daemon stand-in: the text names the burst by its exact peak amplitude."""
    if audio is None or len(audio) == 0:
        return {"text": ""}
    return {"text": f"burst {round(float(np.max(np.abs(audio))) * 32768)}"}


class _SysFeeder:
    """Feeds seeded random speech-like bursts through the aggregate far channel."""

    def __init__(self, owner, seed: int = 7) -> None:
        self.owner, self.rng = owner, np.random.default_rng(seed)
        self.fed: list[np.ndarray] = []  # every sys frame fed, in order

    def burst(
        self,
        amplitude: int,
        sign: int = 1,
        loud_chunks: int = CHUNKS_LOUD,
        quiet_chunks: int = CHUNKS_QUIET,
    ) -> np.ndarray:
        aec = self.owner.aec_capture
        frames = int(aec._handle.sample_rate) // 10
        start = sum(len(c) for c in self.fed)
        for level in [amplitude] * loud_chunks + [0] * quiet_chunks:
            pcm = np.zeros((frames, 2), np.float32)
            if level:
                # One-signed noise: the sign is the synthetic voice's identity.
                v = (sign * self.rng.integers(0, level + 1, frames)).astype(np.int16)
                v[0] = sign * level  # exact, known peak
            else:
                v = np.zeros(frames, np.int16)
            pcm[:, 1] = v / 32768.0
            self.fed.append(v)
            aec._stream.feed(pcm)
            _settle_aec(self.owner)
        return np.concatenate(self.fed)[start:]


async def _until(owner, condition, timeout: float = 8.0) -> bool:
    """Poll the real owner until ``condition`` holds (no fixed sleeps)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        owner.poll()
        if condition():
            return True
        await asyncio.sleep(0.01)
    return False


async def _wait_for_support_writes(owner, timeout: float = 8.0) -> None:
    """Wait until every queued AEC support write has been acknowledged."""
    support = owner.aec_capture._support_archive
    assert support is not None
    deadline = time.monotonic() + timeout
    while support._queue.unfinished_tasks and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert support._queue.unfinished_tasks == 0, "AEC support writes did not settle"


def _text_event(amplitude: int):
    return lambda e: (
        e.get("type") == "transcript" and e.get("text") == f"burst {amplitude}"
    )


async def test_rotation_drop_and_mic_limit_on_the_real_pipeline(tmp_path):
    """Two segments, a refused (dropped) burst, an AEC-cleaned mic turn."""
    async with native_pipeline(
        sys_audio=True, with_runtime=True, recordings_dir=tmp_path
    ) as owner:
        with patch("scarecrow.transcriber.client.stt_pcm", side_effect=_stt):
            feeder = _SysFeeder(owner)
            first = feeder.burst(10000)
            # A poll drains the burst and freezes only the archive writes the
            # sys writer has acknowledged by then. Synthetic input outruns the
            # writer under load, so every burst waits for its acks first.
            await wait_for_sys_archive_acks(owner)
            assert await wait_for_event(owner, _text_event(10000))
            inject_mic_burst(owner, amplitude=8000)
            # Synthetic input advances faster than real time. Let the separate
            # support writer acknowledge these frames before the poll drains
            # their provisional spans for the turn journal.
            await _wait_for_support_writes(owner)
            assert await wait_for_event(owner, is_transcript("mic"))
            owner._default_cfg().SEGMENT_DURATION_SECONDS = 2
            owner.poll(elapsed=2)
            assert owner._segment == 2
            owner._default_cfg().SEGMENT_DURATION_SECONDS = 3600  # no more rotations
            # A transcriber that frees up for the drain check and is busy again
            # at submit refuses the already-drained window (a real drop).
            impl = owner._batch._impl
            real_reap, sys_reaps = impl._reap_source_future, iter(range(10**6))

            def reap(source):
                if source != "sys":  # only the system source is refused
                    return real_reap(source)
                return next(sys_reaps) % 2 == 0

            with patch.object(impl, "_reap_source_future", reap):
                refused = feeder.burst(11000)
                await wait_for_sys_archive_acks(owner)
                assert await _until(owner, lambda: owner._batch.snapshot.dropped[0])
            third = feeder.burst(12000)
            await wait_for_sys_archive_acks(owner)
            assert await wait_for_event(owner, _text_event(12000))
            session = owner.session.session_dir
            owner.stop()

    before = {p.name: p.read_bytes() for p in session.iterdir() if p.is_file()}
    audio_map = build_turn_audio_map(session)
    after = {p.name: p.read_bytes() for p in session.iterdir() if p.is_file()}
    assert before == after  # read only: transcript and sidecar bytes untouched
    assert audio_map.available, audio_map.reason
    assert audio_map.to_dict()["schema"] == SCHEMA

    sys_turns = [t for t in audio_map.turns if t["source"] == "sys"]
    assert [t["status"] for t in sys_turns] == ["exact", "exact"]
    # Turn 1 lives in segment 1, turn 3 in segment 2 after the refused burst.
    r1, r3 = sys_turns[0]["ranges"][0], sys_turns[1]["ranges"][0]
    assert (r1["audio_asset_id"], r1["segment_id"]) == ("audio_sys", "1")
    assert (r3["audio_asset_id"], r3["segment_id"]) == ("audio_sys_seg2", "2")
    assert (r1["start_frame"], r1["end_frame"]) == (0, len(first))
    assert (r3["start_frame"], r3["end_frame"]) == (
        len(refused),
        len(refused) + len(third),
    )
    assert audio_map.segment_boundaries == [{"segment": 1, "elapsed": 2}]
    got1, got3 = (
        audio_map.read_range(r1)[:, 0],
        audio_map.read_range(r3)[:, 0],
    )
    assert np.array_equal(got1, first)  # exact fed samples
    assert np.array_equal(got3, third)
    assert (np.abs(got1).max(), np.abs(got3).max()) == (10000, 12000)

    # The refused burst is located on the same axis, not left as elapsed time.
    (gap,) = audio_map.gaps
    assert (gap["source"], gap["bucket"], gap["bounds"]) == (
        "sys",
        "inflight_skips",
        "audio",
    )
    assert gap["located"] and len(gap["ranges"]) == 1
    (gr,) = gap["ranges"]
    assert (gr["audio_asset_id"], gr["start_frame"], gr["end_frame"]) == (
        "audio_sys_seg2",
        0,
        len(refused),
    )
    assert np.array_equal(audio_map.read_range(gr)[:, 0], refused)
    assert json.loads((session / SIDECAR_NAME).read_text())["schema"].endswith("v2")

    # AEC mic turns replay the exact pre-APM near input by writer ticket.
    (mic_turn,) = [t for t in audio_map.turns if t["source"] == "mic"]
    assert mic_turn["status"] in {"exact", "partial"}, mic_turn
    assert mic_turn["ranges"]
    assert {r["asset_role"] for r in mic_turn["ranges"]} == {"aec_near_support"}
    assert {r["sample_rate"] for r in mic_turn["ranges"]} == {16000}
    if mic_turn["status"] == "partial":
        assert {u["evidence_kind"] for u in mic_turn["unlocated"]} == {
            "archive_reservation"
        }
    summary = audio_map.summary()["sources"]
    assert summary["sys"]["exact"] == 2
    assert summary["mic"]["exact"] + summary["mic"]["partial"] == 1
    assert summary["mic"]["support_seconds"] > 0
    assert audio_map.journal_complete

    # An interrupted recording: marker still present, a torn final row, and one
    # turn's row missing. Strict readers refuse it; the map reports per turn.
    broken = tmp_path / "broken"
    shutil.copytree(session, broken)
    journal = broken / "archive_turn_spans.jsonl"
    rows = journal.read_bytes().splitlines(keepends=True)
    journal.write_bytes(b"".join(rows[:-1]) + b'{"version":1,"turn_id":"li')
    (broken / "archive_turn_spans.jsonl.incomplete").write_text("writer active\n")
    with pytest.raises(ArchiveSpanError):
        load_archive_turn_spans(broken, audio_map.recording_id)
    partial = build_turn_audio_map(broken, audio_map.recording_id)
    assert partial.available and not partial.journal_complete
    assert [t["turn_id"] for t in partial.turns] == [
        t["turn_id"] for t in audio_map.turns
    ]
    by_id = {t["turn_id"]: t for t in partial.turns}
    missing = [t for t in partial.turns if t["reason"] == "missing_durable_turn_map"]
    assert len(missing) == 1 and missing[0]["ranges"] == []
    for t in audio_map.turns:  # every surviving row is unchanged
        if t["turn_id"] != missing[0]["turn_id"]:
            assert by_id[t["turn_id"]] == t


async def test_stop_time_tail_turn_is_located_and_keeps_the_journal_complete(tmp_path):
    """Audio still buffered at Stop is transcribed by the final tail job.

    Its turn must reach the journal with its exact span map (a turn without
    one marks the whole journal incomplete for strict readers).
    """
    async with native_pipeline(
        sys_audio=True, with_runtime=True, recordings_dir=tmp_path
    ) as owner:
        with patch("scarecrow.transcriber.client.stt_pcm", side_effect=_stt):
            tail = _SysFeeder(owner).burst(9000, quiet_chunks=0)  # no VAD boundary
            session = owner.session.session_dir
            owner.stop()
    audio_map = build_turn_audio_map(session)
    assert audio_map.journal_complete
    (turn,) = [t for t in audio_map.turns if t["source"] == "sys"]
    assert turn["status"] == "exact", turn
    (item,) = turn["ranges"]
    assert np.array_equal(audio_map.read_range(item)[:, 0], tail)


async def test_raw_mic_turns_are_exact_when_aec_is_not_in_the_path(tmp_path):
    async with native_pipeline(
        sys_audio=False, raw_only=True, with_runtime=True, recordings_dir=tmp_path
    ) as owner:
        with patch("scarecrow.transcriber.client.stt_pcm", side_effect=_stt):
            rng = np.random.default_rng(3)
            rec = owner.audio_recorder
            frames = rec._sample_rate // 10
            fed = []
            for level in [9000] * CHUNKS_LOUD + [0] * CHUNKS_QUIET:
                v = rng.integers(-level, level + 1, frames).astype(np.int16)
                if level == 0:
                    v[:] = 0
                else:
                    v[0] = level
                fed.append(v)
                rec._stream.feed(v.reshape(-1, 1), in_flight=rec.is_paused)
            # Let the writer acknowledge every frame before the first poll drains.
            total = sum(len(v) for v in fed)
            for _ in range(500):
                if rec._written_frames >= total:
                    break
                await asyncio.sleep(0.01)
            assert rec._written_frames >= total
            assert await wait_for_event(owner, _text_event(9000))
            session = owner.session.session_dir
            owner.stop()
    audio_map = build_turn_audio_map(session)
    (turn,) = [t for t in audio_map.turns if t["source"] == "mic"]
    (item,) = turn["ranges"]
    located = audio_map.read_range(item)[:, 0]
    expected = np.concatenate(fed)
    # Frames the writer had not yet acknowledged at drain time stay explicit
    # and unplaced; every placed frame is exactly what was fed at that offset.
    assert item["start_frame"] == 0 and len(located) <= len(expected)
    assert np.array_equal(located, expected[: len(located)])
    pending = sum(u["frames"] for u in turn["unlocated"])
    assert {u["evidence_kind"] for u in turn["unlocated"]} <= {"archive_reservation"}
    assert len(located) + pending == len(expected)
    assert turn["status"] == ("partial" if pending else "exact")


def test_recording_without_archive_metadata_is_unavailable_not_guessed(tmp_path):
    session = tmp_path / "old"
    session.mkdir()
    line = json.dumps(
        {"type": "transcript", "source": "sys", "elapsed": 3, "text": "x"}
    )
    (session / "transcript.jsonl").write_text(line + "\n")
    snapshot = (session / "transcript.jsonl").read_bytes()
    audio_map = build_turn_audio_map(session)
    assert not audio_map.available and audio_map.turns == []
    assert audio_map.reason == "archive_spans_unavailable"
    assert (session / "transcript.jsonl").read_bytes() == snapshot
    with pytest.raises(ArchiveSpanError):
        audio_map.read_range(
            {"audio_asset_id": "audio", "start_frame": 0, "end_frame": 1}
        )
