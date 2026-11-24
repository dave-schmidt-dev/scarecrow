"""Exercise file import through real runtime dispatch and publication."""

from __future__ import annotations

import hashlib
import json
import time
import wave
from pathlib import Path

import numpy as np
import pytest

from scarecrow.capture_executor import HeadlessCaptureExecutor
from scarecrow.config import Config
from scarecrow.decision_runtime import QueueDecisionAdapter
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.runtime_protocol import DecisionKind, DecisionResult
from tests._native_runtime_support import command
from tests.test_summary_requests import ExistingOwner, FakeCompletion, synthetic


def _write_audio_stage(
    recordings_root: Path, stage_id: str
) -> tuple[Path, dict[str, object]]:
    """Stage a private canonical WAV and return the runtime begin attestation."""
    inbox = recordings_root / ".audio_import_inbox"
    inbox.mkdir(mode=0o700, exist_ok=True)
    path = inbox / f"{stage_id}.wav"

    # Speech-like, non-stationary synthetic PCM exercises the real chunk gate
    # while the resident STT RPC itself is replaced by a deterministic response.
    sample_rate = 16_000
    frames = sample_rate * 3
    rng = np.random.default_rng(42)
    samples = np.zeros(frames, dtype=np.int16)
    for start in range(0, frames, sample_rate // 2):
        end = min(frames, start + sample_rate // 2)
        noise = rng.normal(0.0, 0.12, end - start)
        samples[start:end] = np.clip(noise * 32767.0, -32768, 32767).astype(np.int16)

    with wave.open(str(path), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(sample_rate)
        output.writeframes(samples.astype("<i2", copy=False).tobytes())
    path.chmod(0o600)
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    return path, {
        "stage_id": stage_id,
        "source_sha256": digest,
        "source_bytes": len(raw),
        "source_format": "wav",
        "audio_sha256": digest,
        "audio_bytes": len(raw),
        "sample_rate": sample_rate,
        "channels": 1,
        "sample_format": "s16le",
        "frames": frames,
    }


def _dispatch(
    runtime, name: str, request_id: str, **payload: object
) -> dict[str, object]:
    response = runtime.dispatch(command(name, request_id, **payload))
    assert response.ok, f"{name} rejected: {response.error_code}: {response.error}"
    assert isinstance(response.payload, dict)
    return response.payload


def _wait_for_terminal_import(
    runtime, intent_id: str, intent_digest: str
) -> dict[str, object]:
    deadline = time.monotonic() + 45.0
    last_status: dict[str, object] | None = None
    while time.monotonic() < deadline:
        response = runtime.dispatch(
            command(
                "import_audio_status",
                "import-status",
                intent_id=intent_id,
                intent_digest=intent_digest,
            )
        )
        if not response.ok and response.error == "recording archive admission fenced":
            last_status = {"state": "busy", "error": response.error}
            time.sleep(0.02)
            continue
        assert response.ok, (
            f"import_audio_status rejected: {response.error_code}: {response.error}"
        )
        assert isinstance(response.payload, dict)
        last_status = response.payload
        if last_status["state"] in {"completed", "failed", "cancelled", "held"} or (
            last_status["state"] == "committed" and last_status.get("error") is not None
        ):
            return last_status
        time.sleep(0.02)
    pytest.fail(
        "audio import did not reach a terminal state within 45 seconds; "
        f"last status: {last_status!r}"
    )


def test_import_dispatches_transcribes_publishes_named_seekable_recording_and_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A committed import remains readable and does not invoke STT on resume."""
    import scarecrow.diarizer as diarizer
    from scarecrow import audio_import_speech
    from scarecrow.native_runtime import summary_admission

    recordings_root = tmp_path / "recordings"
    recordings_root.mkdir()
    stage_id = "e7a3a9e2-01b3-4c77-9870-0a110b4c6a57"
    _, begin_payload = _write_audio_stage(recordings_root, stage_id)
    stt_calls: list[int] = []

    def fake_stt(audio, **_kwargs):
        stt_calls.append(len(audio))
        return {"text": "The synthetic meeting starts now.", "tokens": []}

    monkeypatch.setattr(audio_import_speech.client, "stt_pcm", fake_stt)
    monkeypatch.setattr(diarizer, "_load_pipeline", lambda *_args: (object(), "cpu"))
    monkeypatch.setattr(
        diarizer,
        "_run_diarization",
        lambda *_args: (
            [{"start": 0.0, "end": 3.0, "speaker": "SPEAKER_00"}],
            ["SPEAKER_00"],
            None,
        ),
    )

    fixture_root = tmp_path / "summary-fixture"
    fixture_root.mkdir()
    _, _, summary_job = synthetic(fixture_root)
    summary_owner = ExistingOwner(
        FakeCompletion(
            outputs=[
                "## Summary\n\nThe team reviewed the import workflow.\n\n"
                "## Key Points\n- Import uses the verified system audio.\n\n"
                "## Action Items\n- [ ] Confirm the next meeting."
            ]
        )
    )
    monkeypatch.setattr(
        summary_admission,
        "capture_summary_job",
        lambda *_args, **_kwargs: summary_job,
    )

    def decide(request):
        value: object = {
            DecisionKind.SPEAKER: "Alex",
            DecisionKind.SUMMARY: {"action": "accept"},
            DecisionKind.TASK: "accept",
        }[request.kind]
        return DecisionResult(request.request_id, request.kind, value)

    runtime = RuntimeCoordinator(
        recordings_root=recordings_root,
        capture=HeadlessCaptureExecutor(
            cfg=Config(DEFAULT_RECORDINGS_DIR=recordings_root)
        ),
        component_processing_owner=summary_owner,
        decision_adapter=QueueDecisionAdapter(on_request=decide),
    )
    try:
        started = _dispatch(
            runtime, "import_audio_begin", "import-begin", **begin_payload
        )
        assert started["stage_id"] == stage_id
        assert started["committed"] is False
        assert isinstance(started["intent_id"], str)
        assert isinstance(started["intent_digest"], str)

        status = _wait_for_terminal_import(
            runtime, started["intent_id"], started["intent_digest"]
        )
        assert status["state"] == "completed", status
        assert status["committed"] is True
        recording_id = status["recording_id"]
        assert isinstance(recording_id, str)

        recording_dir = recordings_root / recording_id
        receipt = json.loads((recording_dir / "audio_import.json").read_text())
        assert receipt["origin"] == "audio-file-import"
        assert receipt["recording_id"] == recording_id
        assert receipt["transcript_segments"] == 1
        assert receipt["frames"] == begin_payload["frames"]
        assert receipt["audio_sha256"] == begin_payload["audio_sha256"]
        assert receipt["speaker_input"] == "auto_detect"
        assert (recording_dir / "audio_sys.wav").is_file()

        document = _dispatch(
            runtime,
            "recording_document",
            "read-imported-recording",
            session_id=recording_id,
            byte_budget=1024 * 1024,
        )
        assert document["summary_available"] is True
        summary = "".join(document["summary_chunks"])
        assert "The team reviewed the import workflow." in summary
        entries = document["entries"]
        imported_entries = [
            entry
            for entry in entries
            if entry.get("entry_type") == "transcript"
            and entry.get("text") == "The synthetic meeting starts now."
        ]
        assert len(imported_entries) == 1
        entry = imported_entries[0]
        assert entry["speaker"] == "Alex"
        seek = entry["audio_seek"]
        assert seek["status"] == "seekable"
        assert seek["source"] == "sys"
        assert seek["ranges"]
        audio_range = seek["ranges"][0]
        assert audio_range["file"] == "audio_sys.wav"
        assert audio_range["start_frame"] < audio_range["end_frame"]
        assert audio_range["end_frame"] <= begin_payload["frames"]

        assert len(stt_calls) == 1
        resumed = _dispatch(
            runtime,
            "import_audio_resume",
            "import-resume",
            intent_id=started["intent_id"],
            intent_digest=started["intent_digest"],
        )
        assert resumed["state"] == "completed"
        assert len(stt_calls) == 1
    finally:
        runtime.shutdown()
