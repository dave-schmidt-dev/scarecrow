"""Background compaction announces only repairs that changed playable audio."""

from scarecrow.native_bridge.server import NativeBridgeServer
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.native_runtime.audio_compaction_trigger import _compact_guarded
from tests._native_runtime_support import FakeCapture
from tests.test_audio_compaction import (
    _install_resume_state,
    _make_session,
    _write_registry,
)
from tests.test_compaction_launch_repair import _wait_for_repair


def _repair_payloads(events):
    return [e.payload for e in events if e.name.value == "recording_audio_repaired"]


def test_launch_repair_emits_only_the_recording_address(tmp_path, short_socket_dir):
    directory = _make_session(tmp_path)
    _install_resume_state(directory)
    runtime = RuntimeCoordinator(
        capture=FakeCapture(), recordings_root=tmp_path, archive_workers=1
    )
    server = NativeBridgeServer(short_socket_dir / "bridge.sock", runtime=runtime)
    events = []
    runtime.bind_event_sink(events.append)
    try:
        server.start()
        # With one worker this completes after the whole repair, including emission.
        runtime._archive_executor.submit(lambda: None).result(timeout=5)
        _wait_for_repair(directory)
        assert _repair_payloads(events) == [{"recording_address": directory.name}]
    finally:
        server.close()


def test_skipped_background_compaction_emits_no_repair(tmp_path):
    directory = _make_session(tmp_path, frames=300)
    _write_registry(
        directory, directory.name, [("audio", 299, 16000, ("ch0",), "mic", "complete")]
    )
    events = []
    runtime = RuntimeCoordinator(
        capture=FakeCapture(), recordings_root=tmp_path, event_sink=events.append
    )
    try:
        _compact_guarded(
            runtime, runtime.document_store, directory.name, announce=False
        )
        assert (directory / "audio.wav").is_file()
        assert not (directory / "audio.flac").exists()
        assert _repair_payloads(events) == []
    finally:
        runtime.shutdown()
