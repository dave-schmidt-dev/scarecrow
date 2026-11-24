"""Small, deterministic synthetic fixtures for generic audio import tests."""

from __future__ import annotations

import hashlib
import json
import uuid
import wave
from pathlib import Path

from scarecrow.audio_import_receipt import write_audio_import_receipt


def seed_import(
    root: Path,
    *,
    ranges: list[tuple[int, int]] | None = None,
) -> Path:
    """Create a validated two-second WAV import with deterministic content."""
    recording_id = f"2026-11-23_12-00-00_audioimport_{uuid.uuid4()}"
    session = root / recording_id
    session.mkdir(mode=0o700)
    frame_count = 32_000
    audio_path = session / "audio_sys.wav"
    with wave.open(str(audio_path), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16_000)
        output.writeframes(b"\x00\x00" * frame_count)
    audio_path.chmod(0o600)

    events = [{"type": "note", "tag": "SPEAKERS", "text": ""}]
    for index, (start, end) in enumerate(ranges or [(16_000, 24_000)]):
        events.append(
            {
                "type": "transcript",
                "source": "sys",
                "elapsed": 987.0 + index,
                "text": f"synthetic phrase {index}",
                "import_audio_range": {
                    "start_frame": start,
                    "end_frame": end,
                    "precision": "stt_chunk",
                },
            }
        )
    transcript_bytes = "".join(json.dumps(event) + "\n" for event in events).encode()
    transcript_path = session / "transcript.jsonl"
    transcript_path.write_bytes(transcript_bytes)
    transcript_path.chmod(0o600)
    source = b"synthetic source file attestation"
    receipt = {
        "schema_version": 1,
        "origin": "audio-file-import",
        "stage_id": str(uuid.uuid4()),
        "intent_id": str(uuid.uuid4()),
        "intent_digest": hashlib.sha256(b"synthetic intent").hexdigest(),
        "recording_id": recording_id,
        "source": {
            "sha256": hashlib.sha256(source).hexdigest(),
            "bytes": len(source),
            "format": "wav",
            "verification": "mac-attested",
        },
        "audio_file": "audio_sys.wav",
        "audio_sha256": hashlib.sha256(audio_path.read_bytes()).hexdigest(),
        "audio_bytes": audio_path.stat().st_size,
        "sample_rate": 16_000,
        "channels": 1,
        "sample_format": "s16le",
        "frames": frame_count,
        "transcript_file": "transcript.jsonl",
        "transcript_sha256": hashlib.sha256(transcript_bytes).hexdigest(),
        "transcript_bytes": len(transcript_bytes),
        "transcript_entries": len(events),
        "transcript_segments": len(events) - 1,
        "speaker_input": "auto_detect",
    }
    write_audio_import_receipt(session, receipt)
    return session
