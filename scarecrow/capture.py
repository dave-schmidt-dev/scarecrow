"""Segment-recorder construction — free functions + a result dataclass.

Owns the pure recorder-building logic ``ScarecrowApp`` used to construct
(and start) the mic/sys recorder pair for a segment, plus the off-loop
worker-thread body that stops the outgoing recorders before building their
replacements during segment rotation.

Extracted from ``scarecrow/app.py`` (Phase 5 of the ScarecrowApp
decomposition — see
``~/Documents/Projects/.plans/scarecrow/scarecrowapp-decomposition-2026-07-18.md``
and ``scarecrowapp-decomposition-2026-07-18-tasks.md`` Task 5.1). Behavior-
preserving over Phase 4 (``devices.py``, commit ``0182963``): every function
body is a verbatim port of the app.py method/closure it replaces — see each
docstring for the exact origin line ranges.

Textual-free (pipeline.py-style free-function module, NOT a stateful
class): ``scarecrow.recorder.AudioRecorder`` is a real, module-level import
(constructed directly by ``build_recorders_for_segment``);
``scarecrow.sys_audio.SystemAudioCapture`` is imported at call time inside
the builder (matching the current method's own local import, and letting
tests patch ``scarecrow.sys_audio.SystemAudioCapture`` unchanged).
``Config``/``Session`` are imported only under ``TYPE_CHECKING`` for type
hints — this module never touches Textual, an App, or a reactive.

Push-per-call DI: every function takes its dependencies (the session, the
config, the outgoing recorders, a ``build_recorders`` callable) as
arguments. Nothing is held across calls; ``ScarecrowApp`` keeps ALL state
(``_session``, ``_cfg``, ``_audio_recorder``, ``_sys_capture``, ...) and the
on-loop ``_done``/``_err`` appliers that mutate it. ``_run_teardown_off_loop``
stays the sole off-loop dispatch chokepoint (INV-3) — this module supplies
only the blocking bodies that already ran on a worker thread pre-extraction.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from scarecrow.recorder import AudioRecorder

if TYPE_CHECKING:
    from scarecrow.config import Config
    from scarecrow.session import Session
    from scarecrow.sys_audio import SystemAudioCapture

log = logging.getLogger(__name__)


@dataclass(slots=True)
class BuiltRecorders:
    """Outcome of a segment recorder-build attempt.

    app.py origin: ``_build_recorders_for_segment``/``_finalize_rotation``'s
    ``_blocking`` both returned a bare ``(mic_recorder_or_None,
    sys_capture_or_None)`` 2-tuple; this dataclass names the fields. Either
    field may be ``None`` — INV-4 per-slot failure tolerance is preserved
    exactly. ``ScarecrowApp``'s thin ``_build_recorders_for_segment``
    delegator unpacks this back to a bare tuple so its three existing
    callers (``_finalize_rotation``, ``devices.refresh_devices``'s
    injection, ``action_sys_focus``) need zero changes.
    """

    mic_recorder: AudioRecorder | None
    sys_capture: SystemAudioCapture | None


def build_recorders_for_segment(
    session: Session | None,
    cfg: Config,
    segment_number: int,
    *,
    mic_device_id: int | None,
    tap_handle,
    tap_device_index: int | None = None,
    tee_active: bool = False,
    aggregate_sample_rate: int | float | None = None,
) -> BuiltRecorders:
    """Worker-safe: CONSTRUCT + start() mic and (if tap) sys recorders for
    the segment.

    app.py origin: ``ScarecrowApp._build_recorders_for_segment`` (2093-2164),
    verbatim except ``self._session``/``self._cfg`` become the *session*/
    *cfg* parameters (the ONLY two ``self`` reads the original method made)
    and the bare 2-tuple return becomes ``BuiltRecorders``.

    ``tap_device_index``, if given, overrides ``tap_handle.device_index`` for
    the sys-capture device (F1 / stale-index guard — the 2026-07-17 bug this
    exact logic fixed). Callers that re-resolve the tap's index off-loop
    (e.g. after cycling PortAudio) must pass the freshly resolved index here
    — ``tap_handle.device_index`` itself isn't updated until the on-loop
    completion runs, so using it directly during the same rebuild would open
    the stale, pre-renumbering index.

    Tolerates individual recorder failures by logging and returning ``None``
    for that slot. Callable from a worker thread: reads only its arguments
    (safe — a rotation in flight holds ``_rotation_pending``, which blocks
    any concurrent mutation of ``_session``/``_cfg``, and those attributes
    are not reassigned mid-session). Called (via ``ScarecrowApp``'s thin
    ``_build_recorders_for_segment`` delegator, which supplies *session*/
    *cfg* from ``self``) by ``finalize_rotation_worker``,
    ``devices.refresh_devices``, and ``action_sys_focus`` — all three
    invoke it from a worker thread.
    """
    from scarecrow.sys_audio import SystemAudioCapture

    if session is None:
        return BuiltRecorders(mic_recorder=None, sys_capture=None)

    mic_recorder: AudioRecorder | None
    mic_path = session.audio_path_for_segment(segment_number)
    try:
        mic_recorder = AudioRecorder(
            output_path=mic_path,
            sample_rate=cfg.RECORDING_SAMPLE_RATE,
            device=mic_device_id,
            cfg=cfg,
        )
        mic_recorder.start()
    except Exception:
        log.exception("Failed to start mic recorder for segment %d", segment_number)
        mic_recorder = None

    sys_capture = None
    if tap_handle is not None or tee_active:
        sys_path = session.audio_sys_path_for_segment(segment_number)
        try:
            if tee_active:
                if aggregate_sample_rate is None:
                    raise ValueError(
                        "aggregate_sample_rate is required for tee capture"
                    )
                sys_capture = SystemAudioCapture(
                    output_path=sys_path,
                    sample_rate=int(aggregate_sample_rate),
                )
            else:
                device_index = (
                    tap_device_index
                    if tap_device_index is not None
                    else tap_handle.device_index
                )
                sys_capture = SystemAudioCapture(
                    output_path=sys_path,
                    device=device_index,
                )
            sys_capture._gain = cfg.SYS_GAIN
            sys_capture.start()
        except Exception:
            log.exception("Failed to start sys capture for segment %d", segment_number)
            sys_capture = None

    return BuiltRecorders(mic_recorder=mic_recorder, sys_capture=sys_capture)


def finalize_rotation_worker(
    old_mic_recorder: AudioRecorder | None,
    old_sys_capture: SystemAudioCapture | None,
    build_recorders: Callable[
        ..., tuple[AudioRecorder | None, SystemAudioCapture | None]
    ],
    next_seg: int,
    mic_device_id: int | None,
    tap_handle,
    *,
    defer_sys_stop: bool = False,
) -> BuiltRecorders:
    """Worker-thread body of ``ScarecrowApp._finalize_rotation``'s
    ``_blocking`` closure.

    app.py origin: ``_finalize_rotation``'s ``_blocking`` (760-774),
    verbatim: stop the outgoing mic recorder (exception logged, not
    raised), stop the outgoing sys capture (same), then build the
    replacement pair via the injected *build_recorders* callable — the
    exact bound method (``ScarecrowApp._build_recorders_for_segment``) the
    closure called pre-extraction, which itself still returns a bare tuple
    (see ``BuiltRecorders``'s docstring), wrapped here into a
    ``BuiltRecorders`` for this function's typed return.
    """
    if old_mic_recorder:
        try:
            old_mic_recorder.stop()
        except Exception:
            log.exception("Failed to stop mic recorder during rotation")
    if old_sys_capture and not defer_sys_stop:
        try:
            old_sys_capture.stop()
        except Exception:
            log.exception("Failed to stop sys capture during rotation")
    mic_recorder, sys_capture = build_recorders(
        next_seg, mic_device_id=mic_device_id, tap_handle=tap_handle
    )
    return BuiltRecorders(mic_recorder=mic_recorder, sys_capture=sys_capture)
