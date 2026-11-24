"""Restart-safe gap replay reaches both the reader and summary input."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np

import scarecrow.gap_fill_job as gap_fill_job
from scarecrow import gap_fills, turn_audio_map
from scarecrow.gap_fill_job import CHUNK_SECONDS, STT_RATE, run_gap_fill
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.runtime_protocol import CommandName, RuntimeCommand
from scarecrow.summarizer.generation import summary_events


def test_three_minute_repair_resumes_after_restart_and_projects_once(
    tmp_path: Path, monkeypatch
) -> None:
    session_id = "synthetic_three_minute_gap"
    session = tmp_path / session_id
    session.mkdir()
    journal = session / "transcript.jsonl"
    journal.write_text(
        "".join(
            json.dumps({"type": "transcript", "id": eid, "text": text, "elapsed": t})
            + "\n"
            for eid, text, t in (
                ("before", "Before gap", 100),
                ("after", "After gap", 290),
            )
        ),
        encoding="utf-8",
    )
    original_journal = journal.read_bytes()
    (session / "audio.wav").write_bytes(b"RIFF" + b"\x00" * 100)
    gap = {
        "source": "sys",
        "start_s": 110.0,
        "duration_s": 180.0,
        "bucket": "timeout_drops",
        "bounds": "audio",
        "ranges": [
            {
                "source": "sys",
                "segment_id": "1",
                "audio_asset_id": "audio_sys",
                "start_frame": 0,
                "end_frame": int(180 * STT_RATE),
                "sample_rate": STT_RATE,
            }
        ],
        "ranges_rejected": [],
        "unlocated": [],
    }
    gap_fills.STT_GAPS.at(session).write_text(
        json.dumps({"schema": "scarecrow.stt_gaps.v2", "intervals": [gap]}),
        encoding="utf-8",
    )
    audio_map = SimpleNamespace(available=True, gaps=[gap])
    monkeypatch.setattr(
        gap_fill_job, "build_turn_audio_map", lambda _session: audio_map
    )
    monkeypatch.setattr(
        turn_audio_map, "build_turn_audio_map", lambda _session: audio_map
    )
    monkeypatch.setattr(
        gap_fill_job,
        "_pcm_pieces",
        lambda _audio_map, _gap: [np.zeros(int(180 * STT_RATE), dtype=np.float32)],
    )

    checks = [0]

    def cancelled_after_first_slice() -> bool:
        checks[0] += 1
        return checks[0] > 2

    first_slice_calls: list[int] = []

    def interrupted_transcriber(_audio, _source, _elapsed):
        first_slice_calls.append(len(_audio))
        return "discarded partial slice"

    partial = run_gap_fill(
        session, interrupted_transcriber, cancelled=cancelled_after_first_slice
    )
    assert partial.counts == {"not_attempted": 1}
    assert first_slice_calls == [int(CHUNK_SECONDS * STT_RATE)]
    assert gap_fills.load_rows(session)[0]["status"] == gap_fills.NOT_ATTEMPTED

    calls = [0]
    phrase = "Distinct phrase near the end of recovered audio"

    def resumed_transcriber(_audio, _source, _elapsed):
        calls[0] += 1
        return phrase if calls[0] == 5 else f"recovered slice {calls[0]}"

    completed = run_gap_fill(session, resumed_transcriber)
    assert completed.counts == {"filled": 1}
    row = gap_fills.load_rows(session)[0]
    assert row["text"].count(phrase) == 1
    assert calls[0] == 5

    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        response = runtime.dispatch(
            RuntimeCommand(
                name=CommandName.RECORDING_DOCUMENT,
                request_id="request_three_minute_gap",
                payload={"session_id": session_id},
            )
        )
        assert response.ok, response.error
        payload = response.payload
        recovered = payload["recovered_intervals"]
        assert sum(item["text"].count(phrase) for item in recovered) == 1
        timeline = sorted(
            [(item["elapsed"], item["text"]) for item in payload["entries"]]
            + [(item["start_s"], item["text"]) for item in recovered]
        )
        assert [text for _, text in timeline] == [
            "Before gap",
            row["text"],
            "After gap",
        ]
        snapshot = runtime.document_store.snapshot_for_job(session_id, 0).to_dict()
        projected = summary_events(original_journal, snapshot, session)
        summary_transcript = [
            event["text"] for event in projected if event["type"] == "transcript"
        ]
        assert summary_transcript == ["Before gap", row["text"], "After gap"]
        assert sum(text.count(phrase) for text in summary_transcript) == 1
        assert journal.read_bytes() == original_journal
    finally:
        runtime.shutdown()
