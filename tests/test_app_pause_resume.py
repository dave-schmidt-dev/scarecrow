"""Hermetic mid-utterance pause/resume functional test (D.4).

Existing pause coverage (``test_app_recording.py::
test_action_pause_from_idle_is_noop`` and friends) only exercises the
from-IDLE no-op case and unit-level mock assertions on ``.pause()``/
``.resume()`` call counts. Nothing in the suite drives ``action_pause``
through the REAL VAD/``ChunkBuffer``/batching pipeline while an utterance
is still in flight (no silence boundary reached yet) on both audio
sources at once -- this file covers that gap.

Uses the same real-pipeline hermetic harness as
``test_functional_transcription.py`` (``tests/functional_harness.py``):
synthetic PCM is injected through the actual PortAudio callbacks, so the
real VAD, ``BatchCoordinator.pause_drain`` force-flush, and mic/sys
``.pause()``/``.resume()`` all run unmodified. Only the neural RPC seam
(``speech_stack.client.stt_pcm``) is faked.
"""

from __future__ import annotations

import time
from pathlib import Path

from scarecrow.app import AppState
from tests.functional_harness import (
    _MIC_AMPLITUDE,
    _MIC_TEXT,
    _POLL_STEP,
    _POSITIVE_TIMEOUT,
    _SYS_AMPLITUDE,
    _SYS_TEXT,
    _functional_app,
    _inject_mic_burst,
    _inject_sys_burst,
    _is_transcript,
    _wait_for_event,
)
from tests.helpers import _read_jsonl


async def _wait_for_transcript_count(
    pilot, path: Path, source: str, *, count: int, timeout: float
) -> list[dict]:
    """Poll ``path`` until at least ``count`` transcript events for
    ``source`` have been written, or ``timeout`` elapses.

    Mirrors ``_wait_for_event``'s bounded, no-real-sleep polling pattern
    (``await pilot.pause(delay=_POLL_STEP)`` per tick) but needs to
    distinguish "a second, later event for this source arrived" rather
    than just "any matching event exists" -- ``_wait_for_event`` alone
    would immediately re-match the FIRST (pre-pause) event and could not
    tell a genuine post-resume transcript from that stale match. Returns
    whatever matched at the deadline (possibly fewer than ``count``) so
    the caller can assert on the exact list.
    """
    predicate = _is_transcript(source)
    deadline = time.monotonic() + timeout
    while True:
        await pilot.pause(delay=_POLL_STEP)
        matches = (
            [e for e in _read_jsonl(path) if predicate(e)] if path.exists() else []
        )
        if len(matches) >= count:
            return matches
        if time.monotonic() >= deadline:
            return matches


async def test_pause_mid_utterance_then_resume_both_panes() -> None:
    """Pausing mid-utterance force-flushes in-flight audio on BOTH panes;
    resuming and speaking again must still transcribe correctly on both.

    Non-tautological: if ``action_pause``'s force-flush
    (``BatchCoordinator.pause_drain``) dropped a source's buffered audio,
    the pre-pause assertions below would find no transcript event at all.
    If pause instead left a source (or its ``ChunkBuffer``) wedged so it
    could never transcribe again after resume -- e.g. a resume that
    doesn't actually restart draining, or a stale window-start that glues
    post-resume audio to a discarded pre-pause remainder -- the
    post-resume assertions would see only 1 event per source instead of
    2, or a corrupted/duplicated one. A no-op or partially-broken
    pause/resume implementation fails one or both halves of this test.
    """
    async with _functional_app(sys_audio=True) as (app, pilot):
        assert app.state is AppState.RECORDING

        # Mid-utterance: loud chunks only, NO trailing silence, so the
        # real VAD silence-boundary scan (drain_to_silence) finds nothing
        # yet -- this is a genuinely in-flight utterance, not one VAD has
        # already decided to drain.
        _inject_mic_burst(app, amplitude=_MIC_AMPLITUDE, loud_chunks=5, silent_chunks=0)
        _inject_sys_burst(
            app, amplitude=_SYS_AMPLITUDE, loud_chunks=10, silent_chunks=0
        )

        # The harness pauses _tick_timer for hermeticity (see
        # _functional_app's docstring), so app._elapsed never advances on
        # its own -- advance it here to mirror real wall-clock time
        # passing before the pause. Without this, the pre-pause and
        # post-resume submissions would both stamp their batch window as
        # starting at elapsed=0 and collide on _record_transcript's
        # (source, elapsed, text) dedup guard, silently swallowing the
        # second (post-resume) transcript and producing a false pass.
        app._elapsed = 5

        # Pausing mid-utterance must force-flush the still-accumulating
        # buffer on BOTH sources (BatchCoordinator.pause_drain's stage-2
        # hard drain), since the soft VAD drain (stage 1) found no
        # silence boundary to act on.
        app.action_pause()
        assert app.state is AppState.PAUSED

        pre_pause_mic = await _wait_for_event(
            pilot,
            app._runtime_capture.resource_view.session.transcript_path,
            _is_transcript("mic"),
            timeout=_POSITIVE_TIMEOUT,
        )
        pre_pause_sys = await _wait_for_event(
            pilot,
            app._runtime_capture.resource_view.session.transcript_path,
            _is_transcript("sys"),
            timeout=_POSITIVE_TIMEOUT,
        )
        assert pre_pause_mic is not None, (
            "Expected the in-flight mic utterance to be force-flushed on pause"
        )
        assert pre_pause_sys is not None, (
            "Expected the in-flight sys utterance to be force-flushed on pause"
        )
        assert pre_pause_mic["text"] == _MIC_TEXT
        assert pre_pause_sys["text"] == _SYS_TEXT

        # Resume.
        app.action_pause()
        assert app.state is AppState.RECORDING

        # A fresh, complete utterance after resume must transcribe
        # normally on both panes -- proves pause didn't permanently wedge
        # either source's buffer/window bookkeeping.
        _inject_mic_burst(app, amplitude=_MIC_AMPLITUDE)
        _inject_sys_burst(app, amplitude=_SYS_AMPLITUDE)
        app._on_vad_poll()

        mic_events = await _wait_for_transcript_count(
            pilot,
            app._runtime_capture.resource_view.session.transcript_path,
            "mic",
            count=2,
            timeout=_POSITIVE_TIMEOUT,
        )
        sys_events = await _wait_for_transcript_count(
            pilot,
            app._runtime_capture.resource_view.session.transcript_path,
            "sys",
            count=2,
            timeout=_POSITIVE_TIMEOUT,
        )

        # Exactly 2: the pre-pause force-flush plus the post-resume
        # utterance -- not 1 (post-resume lost/frozen) and not 3+
        # (pre-pause audio duplicated across the pause/resume boundary).
        assert len(mic_events) == 2, (
            f"Expected exactly 2 mic transcript events (pre-pause + "
            f"post-resume), got {len(mic_events)}: {mic_events!r}"
        )
        assert len(sys_events) == 2, (
            f"Expected exactly 2 sys transcript events (pre-pause + "
            f"post-resume), got {len(sys_events)}: {sys_events!r}"
        )
        assert mic_events[-1]["text"] == _MIC_TEXT
        assert sys_events[-1]["text"] == _SYS_TEXT
