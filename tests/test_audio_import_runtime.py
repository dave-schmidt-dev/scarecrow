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


def _complete_stage_receipt(job: dict[str, object], frames: int) -> None:
    """Finish a claimed stage exactly as a commit interrupted after its receipt."""
    session = job["directory"] / "recording.tmp"
    transcript = session / "transcript.jsonl"
    lines = [json.dumps({"type": "note", "tag": "SPEAKERS", "text": ""}) + "\n"]
    transcript.write_text("".join(lines), encoding="utf-8")
    transcript.chmod(0o600)
    transcript_bytes = transcript.read_bytes()
    source = job["claim"]["manifest"]["source"]
    audio_path = session / "audio_sys.wav"
    write_audio_import_receipt(
        session,
        {
            "schema_version": 1,
            "origin": "audio-file-import",
            "stage_id": job["stage_id"],
            "intent_id": job["intent_id"],
            "intent_digest": job["intent_digest"],
            "recording_id": job["candidate_recording_id"],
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
        },
    )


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
        recording_id = job["candidate_recording_id"]
        _complete_stage_receipt(job, frames)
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


def test_failed_private_stage_publishes_only_through_eligible_resume(
    tmp_path: Path, monkeypatch
):
    """Only admitted Resume can publish a receipt-complete private stage."""
    from scarecrow import audio_import_receipt as receipt_module
    from scarecrow import audio_import_speech
    from scarecrow.native_runtime import (
        audio_import,
        audio_import_publication,
        audio_import_worker,
    )
    from scarecrow.native_runtime.audio_import_storage import (
        IMPORT_FREE_SPACE_FLOOR,
    )

    root = tmp_path / "recordings"
    root.mkdir()
    admissions: list[str] = []
    permits: list[bool] = []
    runtimes: list[RuntimeCoordinator] = []

    def make_runtime(admit):
        owner = HeadlessCaptureExecutor(
            cfg=Config(DEFAULT_RECORDINGS_DIR=root), sys_audio=False
        )
        owner.begin_archive_model_job = admit
        instance = RuntimeCoordinator(recordings_root=root, capture=owner)
        runtimes.append(instance)
        return instance

    def run_admitted(worker, *, on_release):
        admissions.append("admitted")
        permits.append(True)
        try:
            worker()
        finally:
            permits[-1] = False
        on_release()
        return True

    stt_calls: list[int] = []
    parse_events: list[bool] = []

    real_transcript_info = receipt_module._transcript_info

    def counting_transcript_info(fd, receipt, *, include_events):
        parse_events.append(include_events)
        return real_transcript_info(fd, receipt, include_events=include_events)

    monkeypatch.setattr(receipt_module, "_transcript_info", counting_transcript_info)

    def fake_stt(_audio, **_kwargs):
        stt_calls.append(len(_audio))
        return {"text": "The synthetic meeting starts now.", "tokens": []}

    monkeypatch.setattr(audio_import_speech.client, "stt_pcm", fake_stt)
    high_space = IMPORT_FREE_SPACE_FLOOR * 2
    monkeypatch.setattr(audio_import, "_available_bytes", lambda _dir: high_space)
    monkeypatch.setattr(audio_import_worker, "available_bytes", lambda _dir: high_space)
    monkeypatch.setattr(audio_import_publication, "available_bytes", lambda _dir: 0)
    try:
        runtime = make_runtime(run_admitted)
        stage_id = str(uuid.uuid4())
        metadata, _frames = _stage(root, stage_id, speech_like=True)
        admitted = runtime.begin_import_audio(**metadata)
        job = runtime._audio_import_jobs[admitted["intent_id"]]
        candidate = job["candidate_recording_id"]
        stage = job["directory"] / "recording.tmp"

        # Transcription and receipt validation really run. The shared final
        # publication check then observes the injected floor failure.
        assert stt_calls
        assert parse_events == [False]
        assert job["state"] == "failed"
        assert job["error"] == "audio_import_free_space_floor"
        assert (stage / "audio_import.json").is_file()
        assert (stage / ".active").is_file()
        assert not (root / candidate).exists()

        def public_recordings():
            return sorted(
                path.name for path in root.iterdir() if "audioimport" in path.name
            )

        # Status polls never publish a previously failed private stage.
        for _ in range(3):
            status = runtime.import_audio_status(
                admitted["intent_id"], admitted["intent_digest"]
            )
            assert status["state"] == "failed"
            assert status["committed"] is False
            assert public_recordings() == []

        # A duplicate Begin reports the failure without admitting a worker.
        repeat = runtime.begin_import_audio(**metadata)
        assert repeat["state"] == "failed"
        assert repeat["committed"] is False
        assert public_recordings() == []
        assert admissions == ["admitted"]

        # A real runtime restart still leaves the receipt-complete stage private.
        runtime.shutdown()
        runtime = make_runtime(
            lambda _worker, *, on_release: (admissions.append("busy"), False)[1]
        )
        status = runtime.import_audio_status(
            admitted["intent_id"], admitted["intent_digest"]
        )
        assert status["state"] == "failed"
        assert status["committed"] is False
        assert public_recordings() == []
        repeat = runtime.begin_import_audio(**metadata)
        assert repeat["state"] == "failed"
        assert admissions == ["admitted"]

        # An explicit low-space Resume fails the floor again without publishing.
        monkeypatch.setattr(audio_import_worker, "available_bytes", lambda _dir: 0)
        monkeypatch.setattr(audio_import_publication, "available_bytes", lambda _dir: 0)
        runtime.capture.begin_archive_model_job = run_admitted
        status = runtime.resume_import_audio(
            admitted["intent_id"], admitted["intent_digest"]
        )
        assert status["state"] == "failed"
        assert status["error"] == "audio_import_free_space_floor"
        assert status["committed"] is False
        assert public_recordings() == []
        assert len(stt_calls) == 1
        assert parse_events == [False]

        # A busy Resume defers the worker and still publishes nothing.
        monkeypatch.setattr(
            audio_import_worker, "available_bytes", lambda _dir: high_space
        )
        runtime.capture.begin_archive_model_job = lambda _worker, *, on_release: (
            admissions.append("busy"),
            False,
        )[1]
        status = runtime.resume_import_audio(
            admitted["intent_id"], admitted["intent_digest"]
        )
        assert status["state"] == "deferred"
        assert status["committed"] is False
        assert public_recordings() == []
        repeat = runtime.begin_import_audio(**metadata)
        assert repeat["state"] == "deferred"
        assert public_recordings() == []
        assert admissions == ["admitted", "admitted", "busy"]

        # An eligible Resume is the only action that publishes, exactly once.
        monkeypatch.setattr(
            audio_import_publication, "available_bytes", lambda _dir: high_space
        )

        def start_postprocessing(recording_id, *_args, **_kwargs):
            assert permits[-1] is False
            assert (root / recording_id / "audio_import.json").is_file()
            return True

        runtime.start_imported_postprocessing = start_postprocessing
        runtime.capture.begin_archive_model_job = run_admitted
        status = runtime.resume_import_audio(
            admitted["intent_id"], admitted["intent_digest"]
        )
        assert status["committed"] is True
        assert status["recording_id"] == candidate
        assert (root / candidate / "audio_import.json").is_file()
        assert public_recordings() == [candidate]
        assert len(stt_calls) == 1
        assert parse_events == [False, False]

        # A further eligible Resume publishes nothing more.
        status = runtime.resume_import_audio(
            admitted["intent_id"], admitted["intent_digest"]
        )
        assert status["committed"] is True
        assert public_recordings() == [candidate]
        assert len(stt_calls) == 1
    finally:
        for instance in runtimes:
            if instance.accepting:
                instance.shutdown()


def test_receipt_swap_after_writer_verification_is_rejected(
    tmp_path: Path, monkeypatch
):
    """A changed receipt cannot inherit the writer's verified identity."""
    from types import SimpleNamespace

    import pytest

    from scarecrow import audio_import_receipt as receipt_module
    from scarecrow.native_runtime import audio_import_publication

    root = tmp_path / "recordings"
    root.mkdir()
    runtime = _runtime(root)
    parses: list[bool] = []
    real_transcript_info = receipt_module._transcript_info

    def counting_transcript_info(fd, receipt, *, include_events):
        parses.append(include_events)
        return real_transcript_info(fd, receipt, include_events=include_events)

    monkeypatch.setattr(receipt_module, "_transcript_info", counting_transcript_info)
    try:
        stage_id = str(uuid.uuid4())
        metadata, _frames = _stage(root, stage_id)
        admitted = runtime.begin_import_audio(**metadata)
        job = runtime._audio_import_jobs[admitted["intent_id"]]
        stage = runtime._claim_audio_stage(job).parent
        transcript = (
            json.dumps({"type": "note", "tag": "SPEAKERS", "text": ""}) + "\n"
        ).encode()
        incomplete = stage / "transcript.jsonl.incomplete"
        incomplete.write_bytes(transcript)
        incomplete.chmod(0o600)
        manifest = job["claim"]["manifest"]
        result = SimpleNamespace(
            audio_sha256=manifest["audio_sha256"],
            audio_bytes=manifest["audio_bytes"],
            audio_frames=manifest["frames"],
            transcript_sha256=hashlib.sha256(transcript).hexdigest(),
            transcript_bytes=len(transcript),
            transcript_entries=1,
            transcript_segments=0,
        )
        real_writer = audio_import_publication.write_audio_import_receipt

        def write_then_swap(directory, receipt):
            verified = real_writer(directory, receipt)
            path = directory / "audio_import.json"
            swapped = json.loads(path.read_text(encoding="utf-8"))
            swapped["intent_digest"] = "0" * 64
            path.write_text(
                json.dumps(swapped, sort_keys=True, separators=(",", ":")) + "\n",
                encoding="utf-8",
            )
            path.chmod(0o600)
            return verified

        monkeypatch.setattr(
            audio_import_publication, "write_audio_import_receipt", write_then_swap
        )
        with pytest.raises(
            ValueError, match="audio_import_receipt_changed_after_validation"
        ):
            runtime._commit_import_audio(job, result)
        assert parses == [False]
        assert (stage / "audio_import.json").is_file()
        assert not (root / job["candidate_recording_id"]).exists()
    finally:
        runtime.shutdown()


def test_warm_status_polls_skip_transcript_parses_and_journal_rewrites(
    tmp_path: Path, monkeypatch
):
    """Warm unchanged polls perform zero parses and journal replacements."""
    import scarecrow.audio_import_receipt as receipt_module
    from scarecrow.atomic_io import atomic_write_bytes
    from scarecrow.capture_executor.imported_postprocessing import (
        _completion_bytes,
        record_import_completion,
    )
    from scarecrow.native_runtime import audio_import_publication

    root = tmp_path / "recordings"
    root.mkdir()
    runtime = _runtime(root)
    try:
        stage_id = str(uuid.uuid4())
        metadata, frames = _stage(root, stage_id)
        admitted = runtime.begin_import_audio(**metadata)
        job = runtime._audio_import_jobs[admitted["intent_id"]]
        session = runtime._claim_audio_stage(job).parent
        _complete_stage_receipt(job, frames)
        mark_import_for_processing(
            session,
            intent_id=job["intent_id"],
            intent_digest=job["intent_digest"],
        )
        target = root / job["candidate_recording_id"]
        rename_noreplace(session, target)
        job.update(
            state="running", phase="publishing", committed=False, recording_id=None
        )
        runtime._persist_audio_import_job(job)
        del runtime._audio_import_jobs[job["intent_id"]]
        restored = runtime._load_audio_import_job(job["intent_id"])
        runtime._audio_import_jobs[job["intent_id"]] = restored

        parses = []
        real_transcript_info = receipt_module._transcript_info

        def counting(fd, bound_receipt, *, include_events):
            parses.append(include_events)
            return real_transcript_info(
                fd, bound_receipt, include_events=include_events
            )

        monkeypatch.setattr(receipt_module, "_transcript_info", counting)
        first = runtime._status_for_job(restored)
        assert first["committed"] is True
        # Adoption seeds status evidence from its full event-free validation.
        assert parses == [False]

        journal = root / ".audio_import_jobs" / job["intent_id"] / "import_job.json"
        baseline = journal.stat()
        baseline_identity = (baseline.st_ino, baseline.st_mtime_ns)
        for _ in range(3):
            warm = runtime._status_for_job(restored)
            assert warm["state"] == first["state"]
            assert warm["phase"] == first["phase"]
        assert parses == [False]
        after = journal.stat()
        assert (after.st_ino, after.st_mtime_ns) == baseline_identity

        # Invalid markers stay failed across warm polls, then a restored
        # marker clears the status-derived error without stale journal state.
        marker_path = target / ".active"
        marker_bytes = marker_path.read_bytes()
        marker_path.write_bytes(b"not json")
        marker_path.chmod(0o600)
        invalid_marker = runtime._status_for_job(restored)
        assert invalid_marker["state"] == "failed"
        assert invalid_marker["error"] == "committed_import_invalid"
        assert parses == [False]
        invalid_journal = journal.stat()
        invalid_identity = (invalid_journal.st_ino, invalid_journal.st_mtime_ns)
        for _ in range(2):
            warm_invalid = runtime._status_for_job(restored)
            assert warm_invalid["state"] == "failed"
            assert warm_invalid["error"] == "committed_import_invalid"
        assert parses == [False]
        after_invalid = journal.stat()
        assert (after_invalid.st_ino, after_invalid.st_mtime_ns) == invalid_identity

        marker_path.write_bytes(marker_bytes)
        marker_path.chmod(0o600)
        repaired_marker = runtime._status_for_job(restored)
        assert repaired_marker["state"] == "committed"
        assert repaired_marker["error"] is None
        assert parses == [False]

        replacement_marker = json.loads(marker_bytes)
        replacement_marker["import_held"] = True
        replacement_bytes = json.dumps(replacement_marker).encode()
        original_read = audio_import_publication.os.read
        marker_identity = marker_path.stat(follow_symlinks=False)
        swapped = False

        def replace_marker_while_open(fd, size):
            nonlocal swapped
            opened = audio_import_publication.os.fstat(fd)
            if not swapped and (opened.st_dev, opened.st_ino) == (
                marker_identity.st_dev,
                marker_identity.st_ino,
            ):
                swapped = True
                atomic_write_bytes(marker_path, replacement_bytes, mode=0o600)
            return original_read(fd, size)

        with monkeypatch.context() as patcher:
            patcher.setattr(
                audio_import_publication.os, "read", replace_marker_while_open
            )
            replaced_marker = runtime._status_for_job(restored)
        assert swapped
        assert replaced_marker["state"] == "held"
        assert replaced_marker["error"] is None
        assert parses == [False]

        # Losing the marker without completion evidence stays unverified, and
        # warm polls preserve that status without parsing or rewriting again.
        marker_path.unlink()
        unverified = runtime._status_for_job(restored)
        assert unverified["state"] == "committed"
        assert unverified["error"] == "import_completion_unverified"
        assert parses == [False]
        unverified_journal = journal.stat()
        unverified_identity = (
            unverified_journal.st_ino,
            unverified_journal.st_mtime_ns,
        )
        for _ in range(3):
            warm_unverified = runtime._status_for_job(restored)
            assert warm_unverified["error"] == "import_completion_unverified"
        assert parses == [False]
        after_unverified = journal.stat()
        assert (after_unverified.st_ino, after_unverified.st_mtime_ns) == (
            unverified_identity
        )

        receipt = json.loads((target / "audio_import.json").read_text())
        record_import_completion(target, _completion_bytes(receipt))
        completed = runtime._status_for_job(restored)
        assert completed["state"] == "completed"
        assert completed["error"] is None
        assert parses == [False]
        completed_journal = journal.stat()
        completed_identity = (completed_journal.st_ino, completed_journal.st_mtime_ns)
        for _ in range(3):
            warm_completed = runtime._status_for_job(restored)
            assert warm_completed["state"] == "completed"
            assert warm_completed["error"] is None
        assert parses == [False]
        after_completed = journal.stat()
        assert (after_completed.st_ino, after_completed.st_mtime_ns) == (
            completed_identity
        )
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
