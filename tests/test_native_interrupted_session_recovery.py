"""Actual native discovery protects legacy markers and retains native recovery."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from scarecrow.capture_executor import HeadlessCaptureExecutor
from scarecrow.config import Config
from scarecrow.native_runtime import (
    EventName,
    RuntimeCoordinator,
    RuntimeErrorCode,
    RuntimeState,
)
from scarecrow.pipeline import legacy_interruption_warning
from scarecrow.session import Session
from tests.native_pipeline_harness import native_pipeline

PHASES = ("compress", "diarize", "summarize", "review", "awaiting-decision")


def legacy(root, *, phase="summarize", pid=2_000_000_000, checkpoint=False):
    directory = root / "legacy-session"
    directory.mkdir()
    raw = (
        json.dumps(
            {
                "pid": pid,
                "phase": phase,
                "start": "2026-08-14T10:00:00",
                "original": "legacy",
            },
            indent=2,
        )
        + "\n"
    ).encode()
    (directory / ".active").write_bytes(raw)
    if checkpoint:
        (directory / ".native-pipeline.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "completed": [],
                    "n_segments": 1,
                    "sys_audio_enabled": False,
                    "skip_summary": False,
                }
            )
        )
    return directory, raw


def runtime_for(root):
    owner = HeadlessCaptureExecutor(cfg=Config(DEFAULT_RECORDINGS_DIR=root))
    return owner, RuntimeCoordinator(capture=owner, recordings_root=root)


@pytest.mark.parametrize("phase", PHASES)
@pytest.mark.parametrize("checkpoint", [False, True])
@pytest.mark.parametrize("targeted", [False, True])
def test_legacy_phase_surfaces_without_adoption_or_pipeline(
    tmp_path, phase, checkpoint, targeted
):
    directory, raw = legacy(tmp_path, phase=phase, checkpoint=checkpoint)
    checkpoint_path = directory / ".native-pipeline.json"
    before = checkpoint_path.read_bytes() if checkpoint else None
    owner, runtime = runtime_for(tmp_path)
    try:
        with patch.object(
            Session, "open_existing", wraps=Session.open_existing
        ) as opened:
            if targeted:
                response = runtime.dispatch(
                    {
                        "command": "recover",
                        "request_id": "legacy",
                        "payload": {"session_dir": directory.name},
                    }
                )
                assert (
                    not response.ok
                    and response.error_code is RuntimeErrorCode.UNAVAILABLE
                )
                assert not runtime.start_pending_postprocessing()
            else:
                assert not runtime.recover_postprocessing()
                assert runtime.state is RuntimeState.IDLE
            opened.assert_not_called()
        messages = [
            event.payload["message"]
            for event in runtime.drain_events()
            if event.name is EventName.WARNING
        ]
        assert len(messages) == 1
        assert "Open Recordings" in messages[0]
        assert "scarecrow reprocess" not in messages[0]
        assert (
            "Decision pending" in messages[0]
            if phase == "awaiting-decision"
            else "interrupted" in messages[0]
        )
        assert runtime.state is RuntimeState.IDLE
        assert owner.session is None and owner._pipeline_thread is None
        assert not owner.post_processing_pending and not runtime._postprocessing_ready
        assert not runtime.start_pending_postprocessing()
        assert (directory / ".active").read_bytes() == raw
        assert (
            checkpoint_path.read_bytes() == before
            if checkpoint
            else not checkpoint_path.exists()
        )
    finally:
        runtime.shutdown()


def test_native_checkpoint_resumes_while_legacy_bytes_remain(tmp_path):
    directory, raw = legacy(tmp_path)
    session = Session(base_dir=tmp_path)
    session.finalize()
    marker = json.loads(session.active_marker_path.read_text())
    marker.update(pid=2_000_000_000, create_time=1.0, phase="summarize")
    session.active_marker_path.write_text(json.dumps(marker))
    checkpoint = session.session_dir / ".native-pipeline.json"
    checkpoint.write_text(
        json.dumps(
            {
                "version": 1,
                "completed": [],
                "n_segments": 1,
                "sys_audio_enabled": False,
                "skip_summary": False,
            }
        )
    )
    saved = checkpoint.read_bytes()
    owner, runtime = runtime_for(tmp_path)
    try:
        assert runtime.recover_postprocessing()
        assert owner.postprocessing_resumable and owner.post_processing_pending
        assert owner.session.session_dir == session.session_dir
        assert owner._pipeline_thread is None
        assert checkpoint.read_bytes() == saved
        assert (directory / ".active").read_bytes() == raw
        assert any(
            e.payload.get("recovery_kind") == "legacy"
            and e.payload.get("recovery_count") == 1
            and "Open Recordings" in e.payload["message"]
            for e in runtime.drain_events()
            if e.name is EventName.WARNING
        )
    finally:
        runtime.shutdown()
        owner.session.release_active_marker()


@pytest.mark.parametrize(
    "state", [RuntimeState.RECORDING, RuntimeState.PAUSED, RuntimeState.PROCESSING]
)
async def test_recover_command_blocks_actual_active_native_states(tmp_path, state):
    directory, raw = legacy(tmp_path)
    async with native_pipeline(with_runtime=True, recordings_dir=tmp_path) as owner:
        runtime = owner._runtime
        if state is RuntimeState.PAUSED:
            assert runtime.dispatch({"command": "pause", "request_id": "pause"}).ok
        elif state is RuntimeState.PROCESSING:
            assert runtime.dispatch({"command": "stop", "request_id": "stop"}).ok
        assert runtime.state is state
        session = owner.session
        response = runtime.dispatch(
            {
                "command": "recover",
                "request_id": "busy",
                "payload": {"session_dir": directory.name},
            }
        )
        assert not response.ok and response.error_code is RuntimeErrorCode.BUSY
        assert owner.session is session and owner._pipeline_thread is None
        assert (directory / ".active").read_bytes() == raw


def test_live_legacy_owner_is_protected_without_mutation(tmp_path):
    directory, raw = legacy(tmp_path, pid=os.getpid(), checkpoint=True)
    owner, runtime = runtime_for(tmp_path)
    try:
        response = runtime.dispatch(
            {
                "command": "recover",
                "request_id": "live",
                "payload": {"session_dir": directory.name},
            }
        )
        assert not response.ok and response.error_code is RuntimeErrorCode.UNAVAILABLE
        assert runtime.state is RuntimeState.IDLE
        assert any(
            "live process" in str(event.payload)
            for event in runtime.drain_events()
            if event.name is EventName.WARNING
        )
        assert owner.session is None and not runtime.start_pending_postprocessing()
        assert (
            owner._pipeline_thread is None
            and (directory / ".active").read_bytes() == raw
        )
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("unreadable", [False, True])
def test_malformed_or_unreadable_legacy_evidence_stays_protected(tmp_path, unreadable):
    directory, _raw = legacy(tmp_path)
    marker = directory / ".active"
    marker.write_bytes(b'{"pid":')
    raw = marker.read_bytes()
    owner, runtime = runtime_for(tmp_path)
    read = Path.read_text

    def denied(path, *args, **kwargs):
        if unreadable and path == marker:
            raise PermissionError("synthetic marker permission denial")
        return read(path, *args, **kwargs)

    try:
        with (
            patch.object(Path, "read_text", denied),
            patch.object(
                Session, "open_existing", wraps=Session.open_existing
            ) as opened,
        ):
            warning = legacy_interruption_warning(tmp_path, directory.name)
            assert warning is not None and "manual recovery required" in warning
            assert marker.read_bytes() == raw
            response = runtime.dispatch(
                {
                    "command": "recover",
                    "request_id": "protected",
                    "payload": {"session_dir": directory.name},
                }
            )
            assert (
                not response.ok and response.error_code is RuntimeErrorCode.UNAVAILABLE
            )
            assert runtime.state is RuntimeState.IDLE
            assert any(
                "manual recovery required" in str(event.payload)
                for event in runtime.drain_events()
                if event.name is EventName.WARNING
            )
            assert not runtime.start_pending_postprocessing()
            opened.assert_not_called()
        assert owner.session is None and owner._pipeline_thread is None
        assert marker.read_bytes() == raw
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("directory_exists", [False, True])
def test_targeted_missing_marker_has_no_legacy_warning_or_native_work(
    tmp_path, directory_exists
):
    directory = tmp_path / "clean-session"
    if directory_exists:
        directory.mkdir()
        (directory / "transcript.jsonl").write_bytes(b"existing transcript\n")
    before = (
        {path.name: path.read_bytes() for path in directory.iterdir()}
        if directory_exists
        else None
    )
    owner, runtime = runtime_for(tmp_path)
    try:
        assert legacy_interruption_warning(tmp_path, directory.name) is None
        with patch.object(
            Session, "open_existing", wraps=Session.open_existing
        ) as opened:
            response = runtime.dispatch(
                {
                    "command": "recover",
                    "request_id": "clean",
                    "payload": {"session_dir": directory.name},
                }
            )
            assert (
                not response.ok and response.error_code is RuntimeErrorCode.UNAVAILABLE
            )
            opened.assert_not_called()
        assert runtime.state is RuntimeState.IDLE
        assert not any(
            event.name is EventName.WARNING for event in runtime.drain_events()
        )
        assert owner.session is None and owner._pipeline_thread is None
        assert (
            not owner.post_processing_pending
            and not runtime.start_pending_postprocessing()
        )
        assert not (directory / ".active").exists()
        assert directory.exists() is directory_exists
        if directory_exists:
            assert {
                path.name: path.read_bytes() for path in directory.iterdir()
            } == before
    finally:
        runtime.shutdown()


def explicit_legacy_fixture(tmp_path, monkeypatch, *, phase="awaiting-decision"):
    """Actual executor/runtime with a synthetic qualified owner and closed audio."""
    import hashlib
    import wave

    from tests.test_summary_requests import ExistingOwner, FakeCompletion, synthetic

    _store, directory, job = synthetic(tmp_path)
    with wave.open(str(directory / "audio.wav"), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16000)
        output.writeframes(b"\0\0" * 32)
    raw = json.dumps(
        {
            "pid": 2_000_000_000,
            "original": "legacy evidence",
            **({"phase": phase} if phase is not None else {}),
            **(
                {"decision": {"request_id": "old-legacy-decision", "kind": "summary"}}
                if phase == "awaiting-decision"
                else {}
            ),
        }
    ).encode()
    (directory / ".active").write_bytes(raw)
    owner = HeadlessCaptureExecutor(cfg=Config(DEFAULT_RECORDINGS_DIR=tmp_path))
    runtime = RuntimeCoordinator(
        capture=owner,
        recordings_root=tmp_path,
        component_processing_owner=ExistingOwner(FakeCompletion()),
    )
    runtime._component_selection = job.selection
    return owner, runtime, directory, raw, hashlib.sha256(raw).hexdigest()


def explicit_reprocess(runtime, directory, digest):
    return runtime.dispatch(
        {
            "command": "recover",
            "request_id": "explicit-legacy",
            "payload": {
                "session_dir": directory.name,
                "action": "reprocess_legacy",
                "expected_marker_digest": digest,
            },
        }
    )


@pytest.mark.parametrize("selection_state", ["empty", "unverified", "wrong-owner"])
def test_legacy_reprocess_unqualified_selection_fails_before_source_or_audio_validation(
    tmp_path, monkeypatch, selection_state
):
    from dataclasses import replace

    from scarecrow.capture_executor import legacy_reprocessing
    from scarecrow.components.settings_store import Selection
    from scarecrow.native_runtime import summary_admission

    owner, runtime, directory, raw_marker, digest = explicit_legacy_fixture(
        tmp_path, monkeypatch
    )
    if selection_state == "empty":
        runtime._component_selection = Selection()
    else:
        selected = runtime.component_selection_snapshot()
        if selection_state == "unverified":
            selected = replace(selected, receipt=None)
        else:
            receipt = replace(selected.receipt, owner_id="wrong-owner")
            selected = replace(selected, receipt=receipt)
        runtime._component_selection = selected
    transcript_before = (directory / "transcript.jsonl").read_bytes()

    def unexpected(*_args, **_kwargs):
        pytest.fail(
            "legacy preflight read source, audio, or model data before admission"
        )

    monkeypatch.setattr(legacy_reprocessing, "load_source_entries", unexpected)
    monkeypatch.setattr(legacy_reprocessing, "legacy_audio_layout", unexpected)
    monkeypatch.setattr(summary_admission, "capture_summary_job", unexpected)
    monkeypatch.setattr(summary_admission, "inspect_asset", unexpected)
    monkeypatch.setattr(
        "scarecrow.summarizer.gguf_discovery._discover_gguf", unexpected
    )
    try:
        response = explicit_reprocess(runtime, directory, digest)

        assert not response.ok
        assert response.error_code is RuntimeErrorCode.UNAVAILABLE
        assert "Choose and connect a summarizer in Models" in response.error
        assert owner.session is None and owner._pipeline_thread is None
        assert (directory / ".active").read_bytes() == raw_marker
        assert (directory / "transcript.jsonl").read_bytes() == transcript_before
        assert not (directory / ".native-pipeline.json").exists()
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("phase", [None, "awaiting-decision"])
def test_explicit_legacy_reprocess_queues_only_selected_session(
    tmp_path, monkeypatch, phase
):
    import threading

    from scarecrow.capture_executor import legacy_reprocessing
    from scarecrow.pipeline import PostSessionResult

    owner, runtime, directory, _raw, digest = explicit_legacy_fixture(
        tmp_path, monkeypatch, phase=phase
    )
    entered, release = threading.Event(), threading.Event()
    seen = []
    audio_layout_calls = []
    original_audio_layout = legacy_reprocessing.legacy_audio_layout

    def track_audio_layout(path):
        audio_layout_calls.append(path)
        return original_audio_layout(path)

    monkeypatch.setattr(legacy_reprocessing, "legacy_audio_layout", track_audio_layout)

    def pipeline(session, **kwargs):
        seen.append((session.session_dir, kwargs))
        entered.set()
        assert release.wait(5)
        return PostSessionResult()

    monkeypatch.setattr("scarecrow.pipeline.run_native_post_session_pipeline", pipeline)
    originals = {
        name: (directory / name).read_bytes()
        for name in ["audio.wav", "transcript.jsonl", "summary.md"]
    }
    try:
        response = explicit_reprocess(runtime, directory, digest)
        assert response.ok, response
        assert audio_layout_calls == [directory]
        assert entered.wait(5)
        assert owner.session.session_dir == directory
        marker = json.loads((directory / ".active").read_bytes())
        assert marker["owner"] == "local-capture"
        assert marker["original"] == "legacy evidence"
        assert seen[0][1]["legacy_default"] is False
        assert seen[0][1]["summary_admission"] is not None
        release.set()
        thread = owner._pipeline_thread
        if thread is not None:
            thread.join(5)
            assert not thread.is_alive()
        assert not (directory / ".active").exists()
        assert runtime.state is RuntimeState.STOPPED
        assert {
            name: (directory / name).read_bytes() for name in originals
        } == originals
    finally:
        release.set()
        runtime.shutdown()


@pytest.mark.parametrize(
    "defect",
    [
        "digest",
        "live",
        "import",
        "native",
        "checkpoint",
        "decisions",
        "partial",
        "wav",
        "transcript",
        "malformed",
        "qualification",
        "segments",
        "identity",
        "marker_json",
    ],
)
@pytest.mark.parametrize("phase", [None, "awaiting-decision"])
def test_explicit_legacy_reprocess_refuses_without_original_mutation(
    tmp_path, monkeypatch, defect, phase
):
    import hashlib

    owner, runtime, directory, raw, digest = explicit_legacy_fixture(
        tmp_path, monkeypatch, phase=phase
    )
    marker = json.loads(raw)
    if defect == "digest":
        digest = "0" * 64
    elif defect in {"live", "import", "native"}:
        if defect == "live":
            marker["pid"] = os.getpid()
        else:
            marker["owner"] = (
                "native-import-supervisor" if defect == "import" else "local-capture"
            )
        raw = json.dumps(marker).encode()
        (directory / ".active").write_bytes(raw)
        digest = hashlib.sha256(raw).hexdigest()
    elif defect == "identity":
        marker["pid"] = 0
        raw = json.dumps(marker).encode()
        (directory / ".active").write_bytes(raw)
        digest = hashlib.sha256(raw).hexdigest()
    elif defect == "marker_json":
        raw = b"unreadable legacy JSON"
        (directory / ".active").write_bytes(raw)
        digest = hashlib.sha256(raw).hexdigest()
    elif defect == "checkpoint":
        (directory / ".native-pipeline.json").write_text('{"version":1}')
    elif defect == "decisions":
        (directory / ".native-decisions").mkdir()
    elif defect == "partial":
        (directory / "audio.wav.incomplete").touch()
    elif defect == "wav":
        (directory / "audio.wav").write_bytes(b"RIFF truncated")
    elif defect == "transcript":
        (directory / "transcript.jsonl").unlink()
    elif defect == "malformed":
        (directory / "transcript.jsonl").write_text("not-json\n")
    elif defect == "qualification":
        runtime.component_processing_owner.owner_id = "unqualified-owner"
    elif defect == "segments":
        with (directory / "transcript.jsonl").open("a") as handle:
            handle.write('{"type":"segment_boundary"}\n')
    before = {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()}
    try:
        response = explicit_reprocess(runtime, directory, digest)
        assert not response.ok
        assert runtime.state is RuntimeState.IDLE
        assert owner.session is None and owner._pipeline_thread is None
        assert {
            p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()
        } == before
        assert (directory / ".active").read_bytes() == raw
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("race", [None, "marker", "checkpoint", "constructor"])
def test_explicit_legacy_reprocess_thread_start_failure_restores_original(
    tmp_path, monkeypatch, race
):
    import threading

    owner, runtime, directory, raw, digest = explicit_legacy_fixture(
        tmp_path, monkeypatch
    )
    original_start = threading.Thread.start

    def fail_start(thread):
        if thread.name == "scarecrow-native-post-session":
            if race == "marker":
                marker = json.loads((directory / ".active").read_bytes())
                marker["subsequent_owner_update"] = True
                (directory / ".active").write_text(json.dumps(marker))
            elif race == "checkpoint":
                with (directory / ".native-pipeline.json").open("ab") as handle:
                    handle.write(b"\n")
            raise RuntimeError("synthetic thread start failure")
        return original_start(thread)

    monkeypatch.setattr(threading.Thread, "start", fail_start)
    if race == "constructor":
        original_init = threading.Thread.__init__

        def fail_init(thread, *args, **kwargs):
            original_init(thread, *args, **kwargs)
            if kwargs.get("name") == "scarecrow-native-post-session":
                raise RuntimeError("synthetic thread start failure")

        monkeypatch.setattr(threading.Thread, "__init__", fail_init)
    try:
        response = explicit_reprocess(runtime, directory, digest)
        assert not response.ok
        assert "synthetic thread start failure" in response.error
        if race in {"marker", "checkpoint"}:
            assert runtime.state is RuntimeState.PROCESSING
            assert owner.session.session_dir == directory
            assert owner.post_processing_pending
            assert (directory / ".active").read_bytes() != raw
            if race == "marker":
                assert (
                    json.loads((directory / ".active").read_bytes())[
                        "subsequent_owner_update"
                    ]
                    is True
                )
                assert not (directory / ".native-pipeline.json").exists()
            else:
                assert (directory / ".native-pipeline.json").exists()
        else:
            assert runtime.state is RuntimeState.IDLE
            assert owner.session is None and owner._pipeline_thread is None
            assert (directory / ".active").read_bytes() == raw
            assert not (directory / ".native-pipeline.json").exists()
    finally:
        runtime.shutdown()


def test_explicit_legacy_reprocess_failure_retains_owned_marker(tmp_path, monkeypatch):
    import threading

    owner, runtime, directory, _raw, digest = explicit_legacy_fixture(
        tmp_path, monkeypatch
    )
    failed = threading.Event()

    def pipeline(_session, **_kwargs):
        failed.set()
        raise RuntimeError("synthetic admitted processing failure")

    monkeypatch.setattr("scarecrow.pipeline.run_native_post_session_pipeline", pipeline)
    try:
        response = explicit_reprocess(runtime, directory, digest)
        assert response.ok, response
        assert failed.wait(5)
        thread = owner._pipeline_thread
        if thread is not None:
            thread.join(5)
            assert not thread.is_alive()
        assert (directory / ".active").exists()
        assert (
            json.loads((directory / ".active").read_bytes())["owner"] == "local-capture"
        )
        assert owner.post_processing_pending
        events = runtime.drain_events()
        assert any(
            event.name is EventName.PIPELINE_FINISHED
            and event.payload["success"] is False
            and "synthetic admitted" in event.payload["error"]
            for event in events
        )
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("phase", [None, "awaiting-decision"])
def test_explicit_legacy_reprocess_runs_actual_qualified_pipeline(
    tmp_path, monkeypatch, phase
):
    import time

    from tests.test_summary_requests import fake_pdf

    owner, runtime, directory, _raw, digest = explicit_legacy_fixture(
        tmp_path, monkeypatch, phase=phase
    )
    original = {
        name: (directory / name).read_bytes()
        for name in ["audio.wav", "transcript.jsonl", "summary.md"]
    }
    owner._summary_pdf_adapter = fake_pdf
    # Only inference is synthetic; admission, decisions, and marker release stay real.
    monkeypatch.setattr("scarecrow.diarizer.diarize_session", lambda *_a, **_k: False)
    seen_decisions = []
    try:
        response = explicit_reprocess(runtime, directory, digest)
        assert response.ok, response
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            for event in runtime.drain_events():
                if event.name is EventName.DECISION_REQUEST:
                    seen_decisions.append(event.payload)
                    answer = runtime.dispatch(
                        {
                            "command": "decision",
                            "request_id": "synthetic-answer",
                            "payload": {
                                "request_id": event.payload["request_id"],
                                "kind": event.payload["kind"],
                                "accepted": True,
                                "value": {"tasks": []}
                                if event.payload["kind"] == "task"
                                else "accept",
                            },
                        }
                    )
                    assert answer.ok, answer
            if owner._pipeline_thread is None:
                break
            time.sleep(0.01)
        thread = owner._pipeline_thread
        assert thread is None or not thread.is_alive()
        assert runtime.state is RuntimeState.STOPPED
        assert not (directory / ".active").exists()
        assert {name: (directory / name).read_bytes() for name in original} == original
        assert list((directory / "summary_versions").glob("*/summary.md"))
        assert runtime.component_processing_owner.llm.calls
        assert seen_decisions
        assert all(
            request["request_id"] != "old-legacy-decision" for request in seen_decisions
        )
    finally:
        runtime.shutdown()


def test_typed_legacy_warning_counts_without_adopting_markers(tmp_path):
    first, first_raw = legacy(tmp_path, phase="awaiting-decision")
    first = first.rename(tmp_path / "older-legacy")
    second, second_raw = legacy(tmp_path, phase=None)
    owner, runtime = runtime_for(tmp_path)
    try:
        assert not runtime.recover_postprocessing()
        warnings = [
            event for event in runtime.drain_events() if event.name is EventName.WARNING
        ]
        assert len(warnings) == 1
        assert warnings[0].payload["recovery_kind"] == "legacy"
        assert warnings[0].payload["recovery_count"] == 2
        assert "Open Recordings" in warnings[0].payload["message"]
        assert "scarecrow reprocess" not in warnings[0].payload["message"]
        assert (first / ".active").read_bytes() == first_raw
        assert (second / ".active").read_bytes() == second_raw
        assert owner.session is None and owner._pipeline_thread is None
    finally:
        runtime.shutdown()


def test_explicit_legacy_expired_validation_cannot_claim_marker(tmp_path, monkeypatch):
    import time

    from scarecrow.capture_executor import legacy_reprocessing

    owner, runtime, directory, raw, digest = explicit_legacy_fixture(
        tmp_path, monkeypatch
    )
    validate = legacy_reprocessing._validate_audio

    def expire_after_validation(*args):
        validate(*args)
        runtime.lifecycle.expire(
            owner.current_operation_token.operation_id,
            reason="synthetic held validation expired",
        )

    monkeypatch.setattr(legacy_reprocessing, "_validate_audio", expire_after_validation)
    try:
        response = explicit_reprocess(runtime, directory, digest)
        assert not response.ok
        deadline = time.monotonic() + 5
        while owner._operation_tokens and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not owner._operation_tokens
        assert owner.session is None and owner._pipeline_thread is None
        assert (directory / ".active").read_bytes() == raw
        assert not (directory / ".native-pipeline.json").exists()
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("phase", [None, "awaiting-decision"])
def test_explicit_legacy_sparse_segment_refused_without_suffix_allocation(
    tmp_path, monkeypatch, phase
):
    import builtins

    from scarecrow.capture_executor import legacy_reprocessing

    owner, runtime, directory, raw, digest = explicit_legacy_fixture(
        tmp_path, monkeypatch, phase=phase
    )
    suffix = 999_999_999_999
    (directory / f"audio_seg{suffix}.wav").write_bytes(
        (directory / "audio.wav").read_bytes()
    )
    before = {path.name: path.read_bytes() for path in directory.iterdir()}
    oversized_ranges = []

    def safe_set(values=()):
        # Detect the old allocation before constructing any large collection.
        if isinstance(values, range) and len(values) > 10_000:
            oversized_ranges.append(len(values))
            raise AssertionError("unsafe suffix-sized allocation intercepted")
        return builtins.set(values)

    monkeypatch.setattr(legacy_reprocessing, "set", safe_set, raising=False)
    try:
        response = explicit_reprocess(runtime, directory, digest)
        assert not oversized_ranges
        assert not response.ok
        assert "audio segments are missing or mismatched" in response.error
        assert runtime.state is RuntimeState.IDLE
        assert owner.session is None and owner._pipeline_thread is None
        assert (directory / ".active").read_bytes() == raw
        assert {path.name: path.read_bytes() for path in directory.iterdir()} == before
    finally:
        runtime.shutdown()
