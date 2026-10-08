"""Shared helpers and fixtures for the test_app_aec_routing_* test modules."""

from __future__ import annotations

from unittest.mock import MagicMock

from scarecrow.app import AppState, ScarecrowApp
from tests.helpers import (
    _mock_recorder,
)


def _mock_aec(
    *, is_alive: bool = True, has_received_callback: bool = True
) -> MagicMock:
    """Return a MagicMock standing in for EchoCancelledCapture's mic-slot surface.

    ``has_received_callback`` defaults True — the common case tests want is
    "genuinely dead", not "still in its cold-start warm-up window"; tests for
    the masked-liveness grace path override it explicitly.
    """
    mock = MagicMock()
    mock.is_alive = is_alive
    mock.has_received_callback = has_received_callback
    mock.buffer_seconds = 0.0
    mock.drain_buffer.return_value = None
    mock.drain_to_silence.return_value = None
    mock.pause.return_value = None
    mock.resume.return_value = None
    mock.stop.return_value = None
    mock.restart_stream.return_value = None
    return mock


# ---------------------------------------------------------------------------
# _recover_aec_if_dead — two-tier mid-session AEC recovery (regression)
#
# Root-cause regression for the 2026-07-22 mic-bleed session: a dead AEC
# capture (aggregate stream stalled by a cold-start mic warm-up, device COUNT
# unchanged) had no recovery path — _switch_input_device and
# _sync_audio_devices_if_stale only rebuild AEC on a device switch / count
# change. The FIRST fix (8ea48bd, reverted c1b65b3) closed that gap but always
# did a full CoreAudio aggregate rebuild, which churns the SAME physical mic
# sub-device the raw AudioRecorder has open on its own stream — confirmed by
# owner hardware re-test to disrupt it, tripping _check_device_loss's own
# restart_stream() ~3s later, which re-killed the freshly-rebuilt AEC capture:
# a self-sustaining feedback loop (continuous warning storm, near-total
# transcription outage).
#
# This suite drives the two-tier replacement: tier 1
# (EchoCancelledCapture.restart_stream(), in-place, never touches the shared
# aggregate) is tried first; tier 2 replaces the AEC instance while transferring
# its existing aggregate handle, and is reached only when tier 1 itself fails.
# It is additionally deferred while the raw recorder's own stream also looks
# unsettled — the critical negative control below (
# test_recover_aec_if_dead_tier2_deferred_when_raw_recorder_unsettled) proves
# the exact mechanism that caused the reverted regression can no longer fire.
# ---------------------------------------------------------------------------


def _prime_dead_aec_app(
    app: ScarecrowApp, *, has_received_callback: bool = True
) -> MagicMock:
    """Put ``app`` in the dead-AEC state _recover_aec_if_dead must recover.

    Returns the dead capture so tests can assert what happens to it.
    """
    app._runtime_capture.update_resources(mic=_mock_recorder())
    dead_aec = _mock_aec(is_alive=False, has_received_callback=has_received_callback)
    app._runtime_capture.update_resources(aec=dead_aec)
    app._mic_muted = False
    app._capture_busy = False
    app._aec_policy.last_recovery_time = 0.0
    app._aec_policy.last_full_rebuild_time = 0.0
    app._aec_started_at = 0.0
    app.state = AppState.RECORDING
    return dead_aec


def _native_aec_observation(owner, *, callback=True, stale=True, age=20.0):
    """Deliver actual aggregate PCM, then simulate only callback clock age."""
    import time

    import numpy as np

    from tests.native_pipeline_harness import _settle_aec

    aec = owner._aec_capture
    assert aec is not None
    if callback:
        aec._stream.feed(np.zeros((480, 2), dtype=np.float32))
        _settle_aec(owner)
    assert aec.has_received_callback is callback
    if stale and callback:
        aec._last_callback_time = time.monotonic() - 20.0
    owner._aec_liveness_started_at = owner._monotonic() - age
    owner._aec_policy.last_recovery_time = 0.0
    owner._raw_mic_healthy = True
    return aec


def _native_aec_open_failures(*, all_opens=False):
    """Fail aggregate hardware open, leaving production recovery unmocked."""
    from unittest.mock import patch

    import sounddevice as sd

    original = sd.InputStream
    calls = []

    def open_stream(**kwargs):
        if kwargs["dtype"] == "float32":
            calls.append(kwargs)
            if all_opens or len(calls) % 2:
                raise OSError("synthetic aggregate open failure")
        return original(**kwargs)

    return patch("sounddevice.InputStream", side_effect=open_stream), calls


def _native_aec_handoff_failure():
    """A failed hardware restart leaves a stream whose real close reports error."""
    from unittest.mock import patch

    import sounddevice as sd

    original = sd.InputStream
    streams = []
    failure = OSError("synthetic handoff close failure")

    def open_stream(**kwargs):
        stream = original(**kwargs)
        if kwargs["dtype"] == "float32":
            streams.append(stream)
            close = stream.close

            def fail_start():
                raise OSError("synthetic restarted stream start failure")

            def fail_close():
                close()
                raise failure

            stream.start = fail_start
            stream.close = fail_close
        return stream

    return patch("sounddevice.InputStream", side_effect=open_stream), streams, failure
