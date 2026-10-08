"""Tests for AEC stream-phase diagnostics.

The four actual EchoCancelledCapture hooks retain their order, state boundaries
and non-fatal failures. AudioPlane companion sampling was TUI-only diagnostics
and is explicitly retired; no native logger or hardware qualification is added.
"""

from __future__ import annotations

from scarecrow.config import Config

# Reuse the established capture-test environments rather than rebuilding them:
# aec_env installs fake livekit + sounddevice + aggregate builders, and
# mock_sd/mock_sf keep SystemAudioCapture off real hardware and off disk.
from tests._aec_capture_support import aec_env  # noqa: F401

PHASES = ["pre_close", "closed", "opened", "started"]


# ---------------------------------------------------------------------------
# EchoCancelledCapture.restart_stream
# ---------------------------------------------------------------------------


def test_aec_hook_fires_all_four_phases_in_order(aec_env) -> None:
    from scarecrow.aec_capture import EchoCancelledCapture

    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    seen: list[str] = []

    cap.restart_stream(on_phase=seen.append)

    assert seen == PHASES
    cap.stop()


def test_aec_hook_boundaries_match_actual_stream_state(aec_env) -> None:
    """The phases must bracket the real close/open, not merely bookend the
    call. ``closed``/``opened`` are the ones the diagnostic depends on: the
    unclaimed-tap window is measured between them, so if either fired on the
    wrong side of the actual PortAudio work every timing collected in a
    hardware session would be attributed to the wrong phase.
    """
    from scarecrow.aec_capture import EchoCancelledCapture

    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    old_stream = cap._stream
    state: dict[str, object] = {}

    def record(phase: str) -> None:
        state[phase] = cap._stream

    cap.restart_stream(on_phase=record)

    assert state["pre_close"] is old_stream, "old stream already gone at pre_close"
    assert old_stream.closed is True
    # Between these two the tap is unclaimed — nothing is assigned to _stream.
    assert state["closed"] is None, "close() had not happened by the closed phase"
    assert state["opened"] is None, "new stream was assigned before the opened phase"
    assert state["started"] is cap._stream
    assert cap._stream.started is True
    cap.stop()


def test_aec_restart_survives_a_raising_hook(aec_env) -> None:
    """INV-4. A diagnostic must never be able to abort a recovery."""
    from scarecrow.aec_capture import EchoCancelledCapture

    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()

    def boom(phase: str) -> None:
        raise RuntimeError(f"hook exploded at {phase}")

    cap.restart_stream(on_phase=boom)

    assert aec_env["fake_sd"].InputStream.call_count == 2
    assert cap._stream is not None
    assert cap._stream.started is True
    cap.stop()


def test_aec_restart_still_works_with_no_hook(aec_env) -> None:
    """``on_phase`` is optional; omitting it is the production-default path."""
    from scarecrow.aec_capture import EchoCancelledCapture

    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()

    cap.restart_stream()

    assert cap._stream.started is True
    cap.stop()
