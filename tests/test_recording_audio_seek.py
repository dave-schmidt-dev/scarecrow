"""File-bound transcript seek evidence from real stopped capture assets."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest
import soundfile as sf

from scarecrow.recording_audio_seek import RecordingAudioSeekProjector
from scarecrow.recording_document import compute_digest, compute_entry_digest
from scarecrow.session.archive_asset_sealing import seal_closed_audio_assets
from scarecrow.session.archive_spans import load_archive_spans
from scarecrow.session.audio_compaction import compact_recording
from scarecrow.session_layout import ARCHIVE_SPANS
from scarecrow.turn_audio_map import build_turn_audio_map
from tests.helpers import wait_until_async
from tests.native_pipeline_harness import (
    inject_mic_burst,
    inject_sys_burst,
    is_transcript,
    native_pipeline,
    wait_for_event,
)


def _known_speech(_audio, **_kwargs):
    return {"text": "known capture phrase"}


def _entry_for_event(session: Path, event: dict) -> dict:
    expected_digest = compute_entry_digest(event)
    for line_index, line in enumerate(
        (session / "transcript.jsonl").read_text().splitlines()
    ):
        candidate = json.loads(line)
        if compute_entry_digest(candidate) == expected_digest:
            return {
                "entry_type": "transcript",
                "entry_id": f"line_{line_index}",
                "line_index": line_index,
                "source": candidate["source"],
                "source_digest": expected_digest,
            }
    raise AssertionError("captured transcript event was not persisted")


@pytest.mark.asyncio
async def test_stopped_writer_compaction_and_seek_projection_stay_file_bound(tmp_path):
    """A replacement before sealing cannot earn evidence; compaction can."""
    async with native_pipeline(
        sys_audio=True, with_runtime=True, recordings_dir=tmp_path
    ) as owner:
        with patch("scarecrow.transcriber.client.stt_pcm", side_effect=_known_speech):
            inject_sys_burst(owner, amplitude=9000)
            await _wait_for_sys_archive_acks(owner)
            sys_event = await wait_for_event(owner, is_transcript("sys"))
            assert sys_event is not None

            inject_mic_burst(owner, amplitude=7000)
            support = owner.aec_capture._support_archive
            if support is not None:
                await _wait_for_support_writes(owner, support)
            mic_event = await wait_for_event(owner, is_transcript("mic"))
            assert mic_event is not None

        session = owner.session
        owner.stop()
        session_dir = session.session_dir

    transcript_bytes = (session_dir / "transcript.jsonl").read_bytes()
    transcript_sha256 = compute_digest(transcript_bytes)
    sys_entry = _entry_for_event(session_dir, sys_event)
    mic_entry = _entry_for_event(session_dir, mic_event)
    raw_registry = json.loads(ARCHIVE_SPANS.at(session_dir).read_text())
    recording_id = raw_registry["recording_id"]
    registry = load_archive_spans(session_dir, recording_id)
    sys_asset = next(
        row for row in registry["assets"] if row["audio_asset_id"] == "audio_sys"
    )
    assert sys_asset["audio_identity"] is not None
    assert sys_asset["audio_sha256"] is None

    # Replacing an asset after Stop but before its first seal must fail closed.
    replaced = tmp_path / "replaced-before-seal"
    shutil.copytree(session_dir, replaced)
    replaced_path = replaced / "audio_sys.wav"
    pcm, sample_rate = sf.read(replaced_path, dtype="int16", always_2d=True)
    replacement_path = replaced / ".replacement.wav"
    sf.write(replacement_path, -pcm, sample_rate, subtype="PCM_16")
    assert replacement_path.stat().st_size == replaced_path.stat().st_size
    os.replace(replacement_path, replaced_path)
    seal_closed_audio_assets(replaced)
    replaced_registry = load_archive_spans(replaced, recording_id)
    replaced_sys = next(
        row
        for row in replaced_registry["assets"]
        if row["audio_asset_id"] == "audio_sys"
    )
    assert replaced_sys["audio_sha256"] is None
    assert (
        RecordingAudioSeekProjector(
            replaced, recording_id, transcript_sha256
        ).for_entry(sys_entry)
        is None
    )

    # Compaction hashes the writer-closed WAV and records both verified files.
    result = compact_recording(session_dir)
    assert "audio_sys" in result.compacted, result
    seal_closed_audio_assets(session_dir)
    compacted_registry = load_archive_spans(session_dir, recording_id)
    compacted_sys = next(
        row
        for row in compacted_registry["assets"]
        if row["audio_asset_id"] == "audio_sys"
    )
    assert compacted_sys["audio_sha256"] is not None

    audio_map = build_turn_audio_map(session_dir, recording_id)
    assert audio_map.available, audio_map.reason
    sys_turn = audio_map.turn(f"line-{sys_entry['line_index']}")
    assert sys_turn is not None and sys_turn["status"] == "exact"
    projector = RecordingAudioSeekProjector(
        session_dir, recording_id, transcript_sha256
    )
    target = projector.for_entry(sys_entry)
    assert target is not None
    evidence = target["audio_seek"]
    assert evidence["status"] == "seekable"
    assert evidence["precision"] == "exact"
    assert evidence["ranges"][0]["file"] == "audio_sys.flac"
    assert evidence["ranges"][0]["audio_sha256"] == compacted_sys["audio_sha256"]

    mic_turn = audio_map.turn(f"line-{mic_entry['line_index']}")
    assert mic_turn is not None
    if mic_turn["status"] == "exact":
        mic_target = projector.for_entry(mic_entry)
        assert mic_target is not None
        quote = mic_target["audio_seek"]
        assert quote["status"] == "quote_only"
        assert quote["reason"] == "aec_support_only"
        assert quote["ranges"]
        assert all(
            item["file"].startswith("aec_near_input") for item in quote["ranges"]
        )


async def _wait_for_sys_archive_acks(owner, timeout: float = 10.0) -> None:
    """Wait until the sys writer has acknowledged every queued archive chunk.

    A drain freezes only acknowledged archive evidence; a chunk still in the
    writer queue stays "archive write not acknowledged" and makes the turn
    partial. On a loaded host the writer thread can lag the injected burst, so
    the drain must not start until the writer has caught up.
    """
    clock = owner.sys_capture._clock

    def acknowledged() -> bool:
        with clock._lock:
            return not clock._tickets

    await wait_until_async(
        acknowledged, timeout, message="sys archive writes were not acknowledged"
    )


async def _wait_for_support_writes(owner, support, timeout: float = 8.0) -> None:
    """Wait for every queued AEC support write to reach durable storage."""
    import asyncio
    import time

    deadline = time.monotonic() + timeout
    while support._queue.unfinished_tasks and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert support._queue.unfinished_tasks == 0
