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
        assert len(messages) == 1 and directory.name in messages[0]
        assert "scarecrow reprocess <session-dir>" in messages[0]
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
            "legacy-session" in str(e.payload)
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
