"""Normal recording-reader projection for repaired synthetic speech."""

from __future__ import annotations

import json
from pathlib import Path

from scarecrow import gap_fills
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.runtime_protocol import CommandName, RuntimeCommand
from scarecrow.summarizer.generation import summary_events


def _seed_session(root: Path, session_id: str) -> Path:
    session = root / session_id
    session.mkdir(parents=True)
    (session / "transcript.jsonl").write_text(
        "".join(
            json.dumps(
                {
                    "type": "transcript",
                    "id": event_id,
                    "text": text,
                    "elapsed": elapsed,
                }
            )
            + "\n"
            for event_id, text, elapsed in (
                ("before", "Before gap", 100.0),
                ("after", "After gap", 190.0),
            )
        ),
        encoding="utf-8",
    )
    (session / "audio.wav").write_bytes(b"RIFF" + b"\x00" * 100)
    return session


def test_recordings_reader_and_summary_include_recovered_phrase_once(
    tmp_path: Path,
) -> None:
    session_id = "session_recovered_transcript"
    session = _seed_session(tmp_path, session_id)
    journal = session / "transcript.jsonl"
    original = journal.read_bytes()
    (session / gap_fills.STT_GAPS.name).write_text(
        json.dumps({"schema": "scarecrow.stt_gaps.v2", "intervals": []}),
        encoding="utf-8",
    )
    gaps_sha = gap_fills.gaps_digest(session)
    assert gaps_sha is not None
    phrase = "Distinct phrase near the end of recovered audio"
    gap_fills.write_rows(
        session,
        [
            {
                "schema": gap_fills.SCHEMA,
                "interval_id": "gap-three-minutes",
                "gaps_sha256": gaps_sha,
                "source": "sys",
                "start_s": 170.0,
                "duration_s": 180.0,
                "status": gap_fills.FILLED,
                "text": phrase,
                "ranges": [],
                "provenance": {"kind": "after_stop_stt"},
            }
        ],
    )

    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        response = runtime.dispatch(
            RuntimeCommand(
                name=CommandName.RECORDING_DOCUMENT,
                request_id="req_recovered_transcript",
                payload={"session_id": session_id},
            )
        )
        assert response.ok, response.error
        payload = response.payload
        recovered = payload["recovered_intervals"]
        assert sum(row["text"].count(phrase) for row in recovered) == 1
        timeline = sorted(
            [(row["elapsed"], row["text"]) for row in payload["entries"]]
            + [(row["start_s"], row["text"]) for row in recovered]
        )
        assert [text for _, text in timeline] == ["Before gap", phrase, "After gap"]
        snapshot = runtime.document_store.snapshot_for_job(session_id, 0).to_dict()
        projected = summary_events(original, snapshot, session)
        transcript = [
            event["text"] for event in projected if event["type"] == "transcript"
        ]
        assert transcript == ["Before gap", phrase, "After gap"]
        assert sum(text.count(phrase) for text in transcript) == 1
        assert journal.read_bytes() == original
    finally:
        runtime.shutdown()
