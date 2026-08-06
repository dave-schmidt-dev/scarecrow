"""``on_phase`` restart instrumentation — Task A.3 follow-up.

Task A.3 closed with WHAT: a tier-1 ``restart_stream()`` kills the other
capture's independent CoreAudio process tap, bidirectionally, in 22 of 27
archived restarts where the sibling was demonstrably live. It could not close
WHERE, because the only timing an archived log carries is the watchdog's 2.0s
``STALENESS_THRESHOLD_SECONDS`` resolution — far too coarse to see inside a
restart that completes in a few hundred milliseconds.

``on_phase`` adds that resolution: both ``restart_stream`` implementations call
it at the four boundaries of their stream cycle, and ``ScarecrowApp``'s hook
samples the SIBLING's callback staleness at each. If the sibling's clock stops
between ``closed`` and ``opened`` — the window where the shared tap is
unclaimed — the mechanism is that window and the cross-kill is a race.

These tests lock the two properties a diagnostic must have to be trustworthy:
the phase boundaries are actually where they claim to be (otherwise the
measurement is attributed to the wrong phase), and the hook cannot break a
recovery (INV-4: never block recording — a diagnostic that can abort a restart
would turn an instrumented session into a worse outage than the bug).
"""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from scarecrow.app import ScarecrowApp
from scarecrow.config import Config

# Reuse the established capture-test environments rather than rebuilding them:
# aec_env installs fake livekit + sounddevice + aggregate builders, and
# mock_sd/mock_sf keep SystemAudioCapture off real hardware and off disk.
from tests.test_aec_capture import aec_env  # noqa: F401
from tests.test_sys_audio import mock_sd, mock_sf, output_path  # noqa: F401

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
# SystemAudioCapture.restart_stream
# ---------------------------------------------------------------------------


def test_sys_hook_fires_all_four_phases_in_order(
    output_path: Path, mock_sd, mock_sf
) -> None:
    from scarecrow.sys_audio import SystemAudioCapture

    capture = SystemAudioCapture(output_path, device=0)
    capture.start()
    seen: list[str] = []

    capture.restart_stream(device_index=0, on_phase=seen.append)

    assert seen == PHASES
    capture.stop()


def test_sys_hook_boundaries_match_actual_stream_state(
    output_path: Path, mock_sd, mock_sf
) -> None:
    from scarecrow.sys_audio import SystemAudioCapture

    capture = SystemAudioCapture(output_path, device=0)
    capture.start()
    old_stream = capture._stream
    state: dict[str, object] = {}

    capture.restart_stream(
        device_index=7, on_phase=lambda p: state.__setitem__(p, capture._stream)
    )

    assert state["pre_close"] is old_stream
    assert state["closed"] is None
    assert state["opened"] is None
    assert state["started"] is capture._stream
    capture.stop()


def test_sys_restart_survives_a_raising_hook(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """INV-4, sys side. This restart runs OFF the event loop via
    ``_run_teardown_off_loop``, so an escaping exception would surface as a
    worker error and leave ``_rotation_pending`` handling to the error path
    rather than completing the recovery."""
    from scarecrow.sys_audio import SystemAudioCapture

    mock_sd_module, _ = mock_sd
    capture = SystemAudioCapture(output_path, device=0)
    capture.start()

    def boom(phase: str) -> None:
        raise RuntimeError(f"hook exploded at {phase}")

    capture.restart_stream(device_index=7, on_phase=boom)

    assert mock_sd_module.InputStream.call_count == 2
    assert capture._device == 7
    capture.stop()


# ---------------------------------------------------------------------------
# ScarecrowApp._restart_phase_logger — the sibling-sampling hook
# ---------------------------------------------------------------------------


def _fake_capture(*, received: bool, age: float) -> SimpleNamespace:
    return SimpleNamespace(
        has_received_callback=received, seconds_since_last_callback=age
    )


def _logger_for(tag: str, *, sys_cap=None, aec_cap=None, recorder=None):
    """Bind the helper to a stand-in rather than a live Textual app.

    The helper touches exactly three attributes, so a namespace is a complete
    and honest stand-in — and it keeps this test off the Textual event loop.
    """
    stub = SimpleNamespace(
        _sys_capture=sys_cap, _aec_capture=aec_cap, _audio_recorder=recorder
    )
    return ScarecrowApp._restart_phase_logger(stub, tag)


def _fields(record_message: str) -> dict[str, str]:
    return dict(part.split("=", 1) for part in record_message.split() if "=" in part)


@pytest.mark.parametrize(("tag", "expected_sibling"), [("aec", "sys"), ("sys", "aec")])
def test_phase_logger_samples_the_other_capture(
    caplog, tag: str, expected_sibling: str
) -> None:
    """An ``aec`` restart must report ``sys``'s staleness and vice versa —
    reporting the restarting capture's own staleness would be self-referential
    and could not detect a cross-kill at all."""
    caplog.set_level(logging.DEBUG, logger="scarecrow.app")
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
    caplog.set_level(logging.DEBUG, logger="scarecrow.app")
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
    """Sys audio is optional and the AEC may be off; a None sibling must log
    the sentinel, not raise. The callee suppresses hook exceptions, so a raise
    here would silently produce a session with NO phase data at all."""
    caplog.set_level(logging.DEBUG, logger="scarecrow.app")
    log_phase = _logger_for("sys", sys_cap=None, aec_cap=None, recorder=None)

    log_phase("started")

    fields = _fields(caplog.records[-1].getMessage())
    assert float(fields["sib_age"]) == -1.0
    assert float(fields["raw_age"]) == -1.0


def test_phase_logger_dt_is_measured_from_hook_construction(caplog) -> None:
    """``dt_ms`` must be relative to the restart's start, so phase durations
    subtract cleanly. A per-call clock would make every phase read 0.0 and the
    unclaimed-tap window unmeasurable."""
    caplog.set_level(logging.DEBUG, logger="scarecrow.app")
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
