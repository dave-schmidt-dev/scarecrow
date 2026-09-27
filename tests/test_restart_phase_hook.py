"""Tests for AEC stream-phase diagnostics.

The hook records aggregate stream boundaries without owning or restarting a
second system-audio stream. Diagnostics must remain non-fatal to recovery.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from scarecrow.audio_plane import AudioPlane, AudioPlaneBindings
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


# ---------------------------------------------------------------------------
# Aggregate-fed system audio has no independent stream restart.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# ScarecrowApp._restart_phase_logger — the companion-sampling hook
# ---------------------------------------------------------------------------


def _fake_capture(*, received: bool, age: float) -> SimpleNamespace:
    return SimpleNamespace(
        has_received_callback=received, seconds_since_last_callback=age
    )


def _logger_for(tag: str, *, sys_cap=None, aec_cap=None, recorder=None):
    """Build the hook from a real AudioPlane rather than a live Textual app.

    The helper reads exactly three capture slots, through binding providers,
    so a plane wired to fixed lambdas is a complete and honest stand-in — and
    it keeps this test off the Textual event loop. Every other binding is a
    no-op because this hook is diagnostic and touches none of them.
    """
    plane = AudioPlane(
        AudioPlaneBindings(
            sys_audio_enabled=True,
            far_sink_holder=SimpleNamespace(target=None),
            session=lambda: None,
            elapsed=lambda: 0,
            aec_capture=lambda: aec_cap,
            sys_capture=lambda: sys_cap,
            audio_recorder=lambda: recorder,
            mic_tap_handle=lambda: None,
            on_warning=lambda *a, **k: None,
            on_error=lambda *a, **k: None,
            on_status=lambda *a, **k: None,
            run_teardown_off_loop=lambda *a, **k: None,
        )
    )
    return plane.restart_phase_logger(tag)


def _fields(record_message: str) -> dict[str, str]:
    return dict(part.split("=", 1) for part in record_message.split() if "=" in part)


@pytest.mark.parametrize(("tag", "expected_sibling"), [("aec", "sys"), ("sys", "aec")])
def test_phase_logger_samples_the_other_capture(
    caplog, tag: str, expected_sibling: str
) -> None:
    """The phase record preserves the companion-capture diagnostic fields.

    In production the system writer is fed by the same aggregate rather than
    owning an independent stream; the fake keeps the historical fields so the
    log schema remains stable for archived diagnostics.
    """
    caplog.set_level(logging.DEBUG, logger="scarecrow.audio_plane")
    log_phase = _logger_for(
        tag,
        sys_cap=_fake_capture(received=True, age=0.25),
        aec_cap=_fake_capture(received=True, age=1.75),
        recorder=_fake_capture(received=True, age=0.01),
    )

    log_phase("closed")

    fields = _fields(caplog.records[-1].getMessage())
    assert fields["tag"] == tag
    assert fields["event"] == "restart_phase"
    assert fields["phase"] == "closed"
    assert fields["sib"] == expected_sibling
    assert float(fields["sib_age"]) == pytest.approx(
        0.25 if expected_sibling == "sys" else 1.75
    )
    assert float(fields["raw_age"]) == pytest.approx(0.01)


def test_phase_logger_reports_never_received_as_negative_one(caplog) -> None:
    """The bug this guards: ``seconds_since_last_callback`` returns 0.0 as its
    NEVER-RECEIVED sentinel on every capture class, which is numerically
    indistinguishable from a perfectly fresh callback. Logging it raw would
    make a sibling that never started look maximally healthy — the exact
    inverse of the truth — and would have silently invalidated the hardware
    session this instrumentation exists to run.
    """
    caplog.set_level(logging.DEBUG, logger="scarecrow.audio_plane")
    log_phase = _logger_for(
        "aec",
        sys_cap=_fake_capture(received=False, age=0.0),
        recorder=_fake_capture(received=False, age=0.0),
    )

    log_phase("pre_close")

    fields = _fields(caplog.records[-1].getMessage())
    assert float(fields["sib_age"]) == -1.0
    assert float(fields["raw_age"]) == -1.0


def test_phase_logger_tolerates_absent_captures(caplog) -> None:
    """Sys audio is optional and a missing AEC capture must log
    the sentinel, not raise. The callee suppresses hook exceptions, so a raise
    here would silently produce a session with NO phase data at all."""
    caplog.set_level(logging.DEBUG, logger="scarecrow.audio_plane")
    log_phase = _logger_for("sys", sys_cap=None, aec_cap=None, recorder=None)

    log_phase("started")

    fields = _fields(caplog.records[-1].getMessage())
    assert float(fields["sib_age"]) == -1.0
    assert float(fields["raw_age"]) == -1.0


def test_phase_logger_dt_is_measured_from_hook_construction(caplog) -> None:
    """``dt_ms`` must be relative to the restart's start, so phase durations
    subtract cleanly. A per-call clock would make every phase read 0.0 and the
    stream-cycle duration unmeasurable."""
    caplog.set_level(logging.DEBUG, logger="scarecrow.audio_plane")
    log_phase = _logger_for("aec", sys_cap=_fake_capture(received=True, age=0.1))

    for phase in PHASES:
        log_phase(phase)

    dts = [
        float(_fields(r.getMessage())["dt_ms"])
        for r in caplog.records
        if "event=restart_phase" in r.getMessage()
    ]
    assert len(dts) == 4
    assert dts == sorted(dts), "dt_ms must be monotonically non-decreasing"
    assert dts[0] >= 0.0
