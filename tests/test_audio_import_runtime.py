"""Targeted import ownership, capacity, and crash-reconciliation tests."""

from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
import wave
from pathlib import Path

import numpy as np

from scarecrow.atomic_io import rename_noreplace
from scarecrow.audio_import_receipt import write_audio_import_receipt
from scarecrow.capture_executor import HeadlessCaptureExecutor
from scarecrow.capture_executor.imported_postprocessing import (
    mark_import_for_processing,
)
from scarecrow.config import Config
from scarecrow.native_runtime import RuntimeCoordinator


def _stage(
    root: Path, stage_id: str, *, speech_like: bool = False
) -> tuple[dict[str, object], int]:
    """Write one silent canonical WAV in the exact private runtime inbox."""
    inbox = root / ".audio_import_inbox"
    inbox.mkdir(mode=0o700, exist_ok=True)
    path = inbox / f"{stage_id}.wav"
    frames = 48_000 if speech_like else 16_000
    samples = np.zeros(frames, dtype=np.int16)
    if speech_like:
        rng = np.random.default_rng(42)
        noise = rng.normal(0.0, 0.12, frames)
        samples = np.clip(noise * 32767.0, -32768, 32767).astype(np.int16)
    with wave.open(str(path), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16_000)
        output.writeframes(samples.astype("<i2", copy=False).tobytes())
    path.chmod(0o600)
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    return (
        {
            "stage_id": stage_id,
            "source_sha256": digest,
            "source_bytes": len(raw),
            "source_format": "wav",
            "audio_sha256": digest,
            "audio_bytes": len(raw),
            "sample_rate": 16_000,
            "channels": 1,
            "sample_format": "s16le",
            "frames": frames,
        },
        frames,
    )


def _runtime(root: Path) -> RuntimeCoordinator:
    owner = HeadlessCaptureExecutor(
        cfg=Config(DEFAULT_RECORDINGS_DIR=root), sys_audio=False
    )
    runtime = RuntimeCoordinator(recordings_root=root, capture=owner)
    # Keep Begin deterministic; tests directly exercise the durable worker seam.
    owner.begin_archive_model_job = lambda _worker, *, on_release: False
    return runtime


def test_import_directories_are_lazy_and_do_not_change_root_permissions(tmp_path: Path):
    root = tmp_path / "not-yet-created"
    runtime = _runtime(root)
    try:
        assert not root.exists()
    finally:
        runtime.shutdown()

    root.mkdir(mode=0o750)
    runtime = _runtime(root)
    try:
        assert root.stat().st_mode & 0o777 == 0o750
        assert not (root / ".audio_import_jobs").exists()
    finally:
        runtime.shutdown()


def test_terminal_imports_do_not_consume_active_capacity_and_claim_replays(
    tmp_path: Path,
):
    root = tmp_path / "recordings"
    root.mkdir()
    runtime = _runtime(root)
    try:
        runtime._audio_import_jobs.update(
            {
                f"completed-{index}": {"committed": False, "state": "completed"}
                for index in range(16)
            }
        )
        stage_id = str(uuid.uuid4())
        metadata, _frames = _stage(root, stage_id)
        result = runtime.begin_import_audio(**metadata)
        assert result["state"] == "deferred"
        job = runtime._audio_import_jobs[result["intent_id"]]
        target = runtime._claim_audio_stage(job)
        assert target.is_file()
        assert job["stage_claimed"] is True
        assert not (root / ".audio_import_inbox" / f"{stage_id}.wav").exists()

        # Simulate a crash after unlink but before persisting stage_claimed.
        job["stage_claimed"] = False
        runtime._persist_audio_import_job(job)
        assert runtime._claim_audio_stage(job) == target
        assert job["stage_claimed"] is True
    finally:
        runtime._audio_import_jobs = {
            key: value
            for key, value in runtime._audio_import_jobs.items()
            if isinstance(value, dict) and "lock" in value
        }
        runtime.shutdown()


def test_restart_reconciles_publish_before_job_state_persist(tmp_path: Path):
    root = tmp_path / "recordings"
    root.mkdir()
    runtime = _runtime(root)
    try:
        stage_id = str(uuid.uuid4())
        metadata, frames = _stage(root, stage_id)
        admitted = runtime.begin_import_audio(**metadata)
        job = runtime._audio_import_jobs[admitted["intent_id"]]
        session = runtime._claim_audio_stage(job).parent
        transcript = session / "transcript.jsonl"
        lines = [json.dumps({"type": "note", "tag": "SPEAKERS", "text": ""}) + "\n"]
        transcript.write_text("".join(lines), encoding="utf-8")
        transcript.chmod(0o600)
        transcript_bytes = transcript.read_bytes()
        source = job["claim"]["manifest"]["source"]
        audio_path = session / "audio_sys.wav"
        recording_id = job["candidate_recording_id"]
        receipt = {
            "schema_version": 1,
            "origin": "audio-file-import",
            "stage_id": job["stage_id"],
            "intent_id": job["intent_id"],
            "intent_digest": job["intent_digest"],
            "recording_id": recording_id,
            "source": source,
            "audio_file": "audio_sys.wav",
            "audio_sha256": hashlib.sha256(audio_path.read_bytes()).hexdigest(),
            "audio_bytes": audio_path.stat().st_size,
            "sample_rate": 16_000,
            "channels": 1,
            "sample_format": "s16le",
            "frames": frames,
            "transcript_file": "transcript.jsonl",
            "transcript_sha256": hashlib.sha256(transcript_bytes).hexdigest(),
            "transcript_bytes": len(transcript_bytes),
            "transcript_entries": 1,
            "transcript_segments": 0,
            "speaker_input": "auto_detect",
        }
        write_audio_import_receipt(session, receipt)
        mark_import_for_processing(
            session,
            intent_id=job["intent_id"],
            intent_digest=job["intent_digest"],
        )
        target = root / recording_id
        rename_noreplace(session, target)

        # Reload the persisted running record as a new process would.
        job.update(
            state="running", phase="publishing", committed=False, recording_id=None
        )
        runtime._persist_audio_import_job(job)
        del runtime._audio_import_jobs[job["intent_id"]]
        restored = runtime._load_audio_import_job(job["intent_id"])
        runtime._audio_import_jobs[job["intent_id"]] = restored
        status = runtime._status_for_job(restored)
        assert status["committed"] is True
        assert status["stage_claimed"] is True
        assert status["recording_id"] == recording_id
        assert status["state"] == "committed"
    finally:
        runtime.shutdown()


def test_shutdown_pauses_blocked_rpc_and_resume_keeps_private_checkpoint(
    tmp_path: Path, monkeypatch
):
    from scarecrow import audio_import_speech
    from scarecrow.audio_import_checkpoint import CHECKPOINT_FILE

    root = tmp_path / "recordings"
    root.mkdir()
    owner = HeadlessCaptureExecutor(
        cfg=Config(DEFAULT_RECORDINGS_DIR=root), sys_audio=False
    )
    runtime = RuntimeCoordinator(recordings_root=root, capture=owner)
    stage_id = str(uuid.uuid4())
    metadata, _frames = _stage(root, stage_id, speech_like=True)
    entered_rpc = threading.Event()
    release_rpc = threading.Event()
    calls = []

    def fake_stt(_audio, **_kwargs):
        calls.append(1)
        if len(calls) == 1:
            entered_rpc.set()
            assert release_rpc.wait(5)
        return {"text": "recovered from the checkpoint", "tokens": []}

    monkeypatch.setattr(audio_import_speech.client, "stt_pcm", fake_stt)
    try:
        admitted = runtime.begin_import_audio(**metadata)
        assert entered_rpc.wait(5)
        drain = runtime.drain_archive_jobs_for_start
        runtime.drain_archive_jobs_for_start = lambda *, timeout_seconds: drain(
            timeout_seconds=1.0
        )
        shutdown_errors = []

        def shutdown():
            try:
                runtime.shutdown()
            except Exception as exc:  # test must detect teardown escaping
                shutdown_errors.append(exc)

        stopper = threading.Thread(target=shutdown, daemon=True)
        stopper.start()
        deadline = time.monotonic() + 2
        while not runtime._archive_start_pending and time.monotonic() < deadline:
            time.sleep(0.005)
        assert runtime._archive_start_pending
        release_rpc.set()
        stopper.join(4)
        assert not stopper.is_alive()
        assert shutdown_errors == []

        persisted = json.loads(
            (
                root / ".audio_import_jobs" / admitted["intent_id"] / "import_job.json"
            ).read_text(encoding="utf-8")
        )
        assert persisted["state"] == "deferred"
        private_job = root / ".audio_import_jobs" / admitted["intent_id"]
        stage = private_job / "recording.tmp"
        assert (stage / "audio_sys.wav").is_file()
        assert (stage / CHECKPOINT_FILE).is_file()
        assert not (root / persisted["candidate_recording_id"]).exists()

        resumed_owner = HeadlessCaptureExecutor(
            cfg=Config(DEFAULT_RECORDINGS_DIR=root), sys_audio=False
        )
        resumed = RuntimeCoordinator(recordings_root=root, capture=resumed_owner)
        resumed.start_imported_postprocessing = lambda *_args, **_kwargs: True
        try:
            status = resumed.resume_import_audio(
                admitted["intent_id"], admitted["intent_digest"]
            )
            assert status["state"] in {"running", "deferred"}
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                status = resumed.import_audio_status(
                    admitted["intent_id"], admitted["intent_digest"]
                )
                if status["committed"] or status["state"] == "failed":
                    break
                time.sleep(0.02)
            assert status["committed"] is True, status
            assert status["recording_id"] == persisted["candidate_recording_id"]
            assert len(calls) >= 2
        finally:
            resumed.shutdown()
    finally:
        release_rpc.set()
        if runtime.accepting:
            runtime.shutdown()
