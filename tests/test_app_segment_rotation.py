"""Hermetic segment-rotation functional test (testing-harness plan D.3).

Drives the real segment-rotation timer chain
(``_rotate_segment`` -> ``_poll_rotation_flush`` -> ``_finalize_rotation`` ->
off-loop ``@work(thread=True)`` worker -> ``call_from_thread`` completion)
headlessly to deterministic completion, using the mechanism the D.1
feasibility spike (a throwaway script, since removed after this test
subsumed it) proved works: fabricate the elapsed-time condition and call
the SAME production entry point ``_tick()`` would call
(``_check_segment_boundary()``), then resolve the rest of the chain via a
bounded ``pilot.pause()`` loop -- never ``asyncio.sleep``, never
``future.result()`` (INV-3).

Deviates from the spike's env-var-before-import mechanism for setting
``SEGMENT_DURATION_SECONDS``. The spike is a bare script guaranteed to be
the first thing to import ``scarecrow.config`` (see its own docstring), but
``ScarecrowApp`` actually reads ``self._cfg.SEGMENT_DURATION_SECONDS`` LIVE
on every call (``app.py:969``), and ``_functional_app`` constructs
``ScarecrowApp`` without a ``cfg=`` override, so ``app._cfg`` is the
module-level ``config.config`` singleton -- built once, at whatever moment
some test module first imports ``scarecrow.config``, an ordering this file
cannot control or rely on under pytest collection. Monkeypatching
``app._cfg.SEGMENT_DURATION_SECONDS`` directly, mirroring
``tests/conftest.py``'s own ``_redirect_recordings_dir`` fixture (which
does the identical ``monkeypatch.setattr(config.config, ...)`` for
``DEFAULT_RECORDINGS_DIR``), sidesteps that import-order fragility
entirely -- it runs AFTER the app is constructed and mounted, so nothing
can race it.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from scarecrow import capture
from scarecrow.app import AppState
from tests.functional_harness import (
    _MIC_AMPLITUDE,
    _MIC_TEXT,
    _POSITIVE_TIMEOUT,
    _SYS_AMPLITUDE,
    _SYS_TEXT,
    _functional_app,
    _inject_mic_burst,
    _is_transcript,
    _wait_for_event,
)
from tests.helpers import _read_jsonl

_SEG_DURATION = 2  # seconds -- small, deterministic, no relation to wall clock
_ROTATION_BOUND_SECONDS = 8.0  # generous room for the worker + call_from_thread hop
_ROTATION_POLL_DELAY = 0.05


async def _drive_rotation_to_completion(app, pilot) -> tuple[int, int]:
    """Fabricate the elapsed-time boundary condition and resolve the
    rotation chain via a bounded ``pilot.pause()`` loop (D.1 mechanism).

    Returns ``(start_segment, end_segment)``.
    """
    start_segment = app._current_segment
    assert app._capture_busy is False

    app._elapsed = app._cfg.SEGMENT_DURATION_SECONDS
    capture._check_segment_boundary(app)  # same entry point used by _tick()
    assert app._capture_busy is True, "rotation did not arm"

    steps = int(_ROTATION_BOUND_SECONDS / _ROTATION_POLL_DELAY)
    for _ in range(steps):
        await pilot.pause(delay=_ROTATION_POLL_DELAY)
        if not app._capture_busy:
            break

    assert app._capture_busy is False, (
        f"Rotation did not resolve within {_ROTATION_BOUND_SECONDS}s"
    )
    assert app._current_segment == start_segment + 1, (
        f"Segment did not advance deterministically: "
        f"{start_segment} -> {app._current_segment}"
    )
    return start_segment, app._current_segment


async def test_segment_rotation_transcript_spans_boundary_no_loss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rotation mid-session preserves both pre- and post-boundary
    transcripts with no loss or duplication, resolves deterministically, and
    constructs ZERO real ``sd.InputStream`` -- including for the rebuilt
    recorder segment rotation constructs (testing-harness D.2/D.3).
    """
    with patch(
        "sounddevice.InputStream",
        MagicMock(name="sd.InputStream (spy — must never be called)"),
    ) as input_stream_spy:
        async with _functional_app() as (app, pilot):
            assert app.state is AppState.RECORDING
            monkeypatch.setattr(app._cfg, "SEGMENT_DURATION_SECONDS", _SEG_DURATION)

            # --- Pre-rotation utterance: drain it BEFORE rotating so the
            # rotation's own boundary_drain has nothing left to hard-flush,
            # keeping the pre/post transcript counts unambiguous.
            old_recorder = app._runtime_capture.resource_view.mic
            _inject_mic_burst(app, amplitude=_MIC_AMPLITUDE)
            app._on_vad_poll()
            pre_event = await _wait_for_event(
                pilot,
                app._runtime_capture.resource_view.session.transcript_path,
                _is_transcript("mic"),
                timeout=_POSITIVE_TIMEOUT,
            )
            assert pre_event is not None, "Expected a pre-rotation mic transcript"
            assert pre_event["text"] == _MIC_TEXT

            # --- Drive the rotation itself.
            start_segment, _end_segment = await _drive_rotation_to_completion(
                app, pilot
            )

            # --- The rebuilt recorder must be a NEW fake (proves the D.2
            # segment recorder seam took effect: if rotation had rebuilt
            # through an unpatched real AudioRecorder, its real
            # .start() would have run and the InputStream spy below would
            # have recorded a call).
            assert app._runtime_capture.resource_view.mic is not None
            assert app._runtime_capture.resource_view.mic is not old_recorder, (
                "Rotation did not swap in a new recorder"
            )
            assert isinstance(
                app._runtime_capture.resource_view.mic.start, MagicMock
            ), (
                "Rebuilt recorder is not the harness fake — "
                "segment recorder seam did not take effect"
            )

            # --- Post-rotation utterance, distinguishable content, on the
            # NEW recorder. Predicate matches on TEXT, not just source/type
            # -- the pre-rotation mic event is still in the file and
            # _is_transcript("mic") alone would just re-match it instantly
            # without ever waiting for the new one.
            def _is_sys_text_transcript(event: dict) -> bool:
                return event.get("type") == "transcript" and event.get("text") == (
                    _SYS_TEXT
                )

            app._elapsed = _SEG_DURATION + 1
            _inject_mic_burst(app, amplitude=_SYS_AMPLITUDE)
            app._on_vad_poll()
            post_event = await _wait_for_event(
                pilot,
                app._runtime_capture.resource_view.session.transcript_path,
                _is_sys_text_transcript,
                timeout=_POSITIVE_TIMEOUT,
            )
            assert post_event is not None, "Expected a post-rotation mic transcript"
            assert post_event["source"] == "mic"

        # --- No real sd.InputStream was ever constructed, for either the
        # original recorder or the rotation-rebuilt one.
        assert input_stream_spy.call_count == 0, (
            "A real sd.InputStream was constructed — rotation escaped the "
            "harness's fakes"
        )

    # --- Whole-transcript integrity: exactly the events we expect, in the
    # right order relative to the boundary, no loss or duplication.
    events = _read_jsonl(app._runtime_capture.resource_view.session.transcript_path)
    transcripts = [e for e in events if e["type"] == "transcript"]
    boundaries = [e for e in events if e["type"] == "segment_boundary"]

    assert len(transcripts) == 2, (
        f"Expected exactly 2 transcript events (no loss/duplication), got "
        f"{len(transcripts)}: {transcripts!r}"
    )
    assert len(boundaries) == 1, (
        f"Expected exactly 1 segment_boundary event, got {len(boundaries)}: "
        f"{boundaries!r}"
    )
    assert boundaries[0]["segment"] == start_segment

    boundary_index = events.index(boundaries[0])
    pre_index = events.index(transcripts[0])
    post_index = events.index(transcripts[1])
    assert pre_index < boundary_index < post_index, (
        "Pre/post transcripts are not correctly positioned around the "
        "segment boundary in the transcript log"
    )
    assert transcripts[0]["text"] == _MIC_TEXT
    assert transcripts[1]["text"] == _SYS_TEXT
