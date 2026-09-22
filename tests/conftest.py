"""Shared pytest configuration — PortAudio teardown fix.

The root cause of test-suite segfaults is PortAudio's CoreAudio IOThread
firing callbacks into a half-torn-down Python interpreter.  We register an
atexit handler that terminates PortAudio *before* Python begins module
teardown, eliminating the race.
"""

from __future__ import annotations

import atexit
from unittest.mock import patch

import pytest


class _FakeAEC:
    """Hardware-free EchoCancelledCapture stand-in for mounted app tests."""

    def __init__(self, *, far_sink_holder=None, **_kwargs) -> None:
        self._far_sink_holder = far_sink_holder
        self._mic_paused = False
        self._far_paused = False
        self.is_alive = False
        self.has_received_callback = False
        self.buffer_seconds = 0.0
        self.seconds_since_last_callback = 0.0
        self.aggregate_uid = None

    def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    def pause(self, *, mic: bool = True, far: bool = True) -> None:
        if mic:
            self._mic_paused = True
        if far:
            self._far_paused = True

    def resume(self, *, mic: bool = True, far: bool = True) -> None:
        if mic:
            self._mic_paused = False
        if far:
            self._far_paused = False

    def restart_stream(self, **_kwargs) -> None:
        return None

    def deliver_far_frame(self, arr) -> None:
        """Deliver a synthetic far frame through the current sink target."""
        if self._far_paused or self._far_sink_holder is None:
            return
        target = self._far_sink_holder.target
        if target is not None:
            target(arr)

    def drain_buffer(self):
        return None

    def drain_to_silence(self, **_kwargs):
        return None


def _terminate_portaudio() -> None:
    """Shut down PortAudio cleanly before interpreter teardown."""
    try:
        import sounddevice as _sd

        _sd._terminate()
    except Exception:
        pass


atexit.register(_terminate_portaudio)


# ---------------------------------------------------------------------------
# Autouse fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_summarizer():
    """Prevent the real summarization engine from running during tests.

    Patches at the source module so the cleanup flow in app.py is still
    exercised — only the heavy GGUF model loading is skipped.  Summarizer
    unit tests are unaffected because they import the function at module
    level before this fixture activates.
    """
    with (
        patch("scarecrow.summarizer.summarize_session", return_value=None),
        patch(
            "scarecrow.summarizer.summarize_session_segments",
            return_value=None,
        ),
    ):
        yield


@pytest.fixture(autouse=True)
def _redirect_recordings_dir(
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Never let a test write into the user's real ~/recordings.

    ``ScarecrowApp.on_mount`` auto-starts recording once ``_preflight_check``
    passes, creating a real ``Session`` under ``Config.DEFAULT_RECORDINGS_DIR``.
    The app reads that from the ``config.config`` singleton, which is built at
    import time — so the env var alone is set too late.  The suite runner also
    uses ``env -i`` with ``HOME=$HOME`` and never sets
    ``SCARECROW_DEFAULT_RECORDINGS_DIR``, so unprotected app tests leaked
    abandoned session dirs (``.active`` marker, no ``session_end``) straight
    into the user's ~/recordings.

    Redirect both the singleton attribute (what a mounted app actually uses)
    and the env var (what any freshly-constructed ``Config()`` reads) to a
    throwaway temp dir.  ``test_config.py`` deletes this var in its own autouse
    fixture, so its default-resolution assertions are unaffected.
    """
    from scarecrow import config

    rec_root = tmp_path_factory.mktemp("recordings_root")
    monkeypatch.setenv("SCARECROW_DEFAULT_RECORDINGS_DIR", str(rec_root))
    monkeypatch.setattr(config.config, "DEFAULT_RECORDINGS_DIR", rec_root)


@pytest.fixture(autouse=True)
def _stable_device_topology():
    """Freeze the live CoreAudio device count for every test in the suite.

    ``ScarecrowApp._snapshot_device_count`` / ``_sync_audio_devices_if_stale``
    call the real ``scarecrow._coreaudio.list_device_ids`` and baseline
    against however many audio devices the host happens to report at that
    instant. On real hardware that count can drift by one within
    milliseconds (Bluetooth/AirPlay reconnects, Continuity Camera, etc.),
    which intermittently trips the tick-driven staleness-refresh path in
    ``_check_device_loss`` / ``_check_segment_boundary``. Pinning the
    reported device count to a fixed value keeps
    ``_sync_audio_devices_if_stale`` a deterministic no-op, eliminating a
    flake driven by host hardware state rather than application logic (see
    HISTORY 2026-07-18).

    Tests that deliberately exercise the staleness/refresh path patch
    ``scarecrow._coreaudio.list_device_ids`` themselves inside the test
    body; that inner ``patch`` context manager nests around (and shadows)
    this fixture's patch, so those tests are unaffected.
    """
    with patch("scarecrow._coreaudio.list_device_ids", return_value=[0, 1, 2, 3]):
        yield


@pytest.fixture(autouse=True)
def _neutralize_aec():
    """Keep the app-test suite hermetic while AEC is unconditional.

    A mounted app's ``_start_recording`` constructs a real
    ``scarecrow.aec_capture.EchoCancelledCapture`` — which builds a real
    CoreAudio mic+tap aggregate (``create_mic_tap_aggregate``, TCC-gated
    "System Audio Recording"), opens a real ``sounddevice.InputStream``, and
    spawns the ``aec-processing`` thread. That is exactly the hidden real-
    hardware access the other autouse guards in this file exist to prevent
    (``livekit`` is a hard dependency, so the ImportError escape never fires).

    Replace the class with an inert stand-in whose ``is_alive`` is ``False``,
    so ``_stt_mic_source()`` falls back to the raw ``AudioRecorder`` — the same
    fallback used when AEC is unavailable — without ever touching an audio
    device. Only the hardware construction is stubbed.

    Tests that deliberately exercise the AEC routing/rebuild paths
    (``tests/test_app_aec_routing.py``) either assign
    ``app._runtime_capture.resource_view.aec`` directly or inject the AEC
    factory inside the test
    body; that inner patch nests around and shadows this fixture's patch, so
    those tests are unaffected.
    """
    with patch("scarecrow.capture_factories.fresh_aec_factory", _FakeAEC):
        yield
