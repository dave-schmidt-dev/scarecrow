"""Verified source timing for transferred phone transcripts."""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest

from scarecrow.phone_import_source import phone_transcript_event_sources


@pytest.mark.parametrize(
    ("timeline_version", "expected_range"),
    [("1", (1250, 2750)), ("2", None), (None, None)],
)
def test_phone_source_ranges_require_versioned_wav_timeline(
    tmp_path, timeline_version, expected_range
):
    event_metadata = {
        "range_start_ms": "1250",
        "range_end_ms": "2750",
        "capture_offset_ms": "1200",
    }
    if timeline_version is not None:
        event_metadata["wav_frame_timeline_version"] = timeline_version
    event = {
        "id": "speech-1",
        "kind": "transcript_segment",
        "metadata": event_metadata,
        "text": "Café 雪",
        "timestamp": "2026-01-02T03:04:05Z",
    }
    transcript = {
        "elapsed": 1,
        "source": "mic",
        "text": "Café 雪",
        "timestamp": "2026-01-02T03:04:05Z",
        "type": "transcript",
    }
    events_bytes = (json.dumps(event, separators=(",", ":")) + "\n").encode()
    transcript_bytes = (json.dumps(transcript, separators=(",", ":")) + "\n").encode()
    (tmp_path / "iphone_events.jsonl").write_bytes(events_bytes)
    (tmp_path / "transcript.jsonl").write_bytes(transcript_bytes)
    doc = SimpleNamespace(source_sha256=hashlib.sha256(transcript_bytes).hexdigest())

    sources = phone_transcript_event_sources(tmp_path, doc)
    assert sources[0].event_id == "speech-1"
    assert sources[0].range_ms == expected_range
