"""Bridge startup resumes interrupted compression when capture is idle."""

import json
from pathlib import Path

from scarecrow.native_bridge.server import NativeBridgeServer
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.session.audio_compaction import RECORD_NAME, WORK_DIR_NAME
from tests._native_runtime_support import command
from tests.helpers import wait_until
from tests.test_audio_compaction import _install_resume_state, _make_session
from tests.test_native_runtime_compaction import (
    SESSION_NAME,
    _sync_runtime,
    _SyncPostprocessingCapture,
)


def _interrupted_recording(root: Path) -> Path:
    directory = _make_session(root)
    _install_resume_state(directory)
    return directory


def _wait_for_repair(directory: Path) -> None:
    wait_until(
        lambda: (
            not (directory / WORK_DIR_NAME).exists()
            and not (directory / "audio.wav").exists()
        ),
        message="interrupted audio compression did not finish",
    )
    assert (directory / "audio.flac").is_file()
    record = json.loads((directory / RECORD_NAME).read_text())
    assert "audio" in record["assets"]
    assert "audio" not in record["blocked"]


def test_launch_repairs_interrupted_compaction_without_recording(
    tmp_path, short_socket_dir
):
    directory = _interrupted_recording(tmp_path)
    _, runtime, _ = _sync_runtime(tmp_path)
    server = NativeBridgeServer(short_socket_dir / "bridge.sock", runtime=runtime)
    try:
        server.start()
        _wait_for_repair(directory)
    finally:
        server.close()


def test_launch_defers_interrupted_compaction_until_recording_stops(
    tmp_path, short_socket_dir
):
    directory = _interrupted_recording(tmp_path)
    # The crash occurred after the verified FLAC entry was written.
    original_record = (directory / RECORD_NAME).read_bytes()
    active_directory = tmp_path / SESSION_NAME
    active_directory.mkdir()
    # One archive worker makes the no-op wait behind any repair queued at startup.
    runtime = RuntimeCoordinator(
        capture=_SyncPostprocessingCapture(active_directory),
        recordings_root=tmp_path,
        archive_workers=1,
    )
    assert runtime.dispatch(command("start")).ok
    server = NativeBridgeServer(short_socket_dir / "bridge.sock", runtime=runtime)
    try:
        server.start()
        runtime._archive_executor.submit(lambda: None).result(timeout=5)
        assert (directory / "audio.wav").is_file()
        assert (directory / WORK_DIR_NAME).is_dir()
        assert (directory / RECORD_NAME).read_bytes() == original_record

        assert runtime.dispatch(command("stop", "stop-1")).ok
        assert runtime.start_pending_postprocessing()
        _wait_for_repair(directory)
    finally:
        server.close()
