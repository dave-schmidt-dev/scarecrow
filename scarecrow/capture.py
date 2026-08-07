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
    exactly. The app delegator unpacks this back to a bare tuple for its
    rotation and device-refresh callers.
    """

    mic_recorder: AudioRecorder | None
    sys_capture: SystemAudioCapture | None


def build_recorders_for_segment(
    session: Session | None,
    cfg: Config,
    segment_number: int,
    *,
    mic_device_id: int | None,
    sys_audio_enabled: bool,
    aggregate_sample_rate: int | float | None = None,
) -> BuiltRecorders:
    """Worker-safe: CONSTRUCT + start() mic and aggregate-fed sys recorders for
    the segment.

    app.py origin: ``ScarecrowApp._build_recorders_for_segment`` (2093-2164),
    verbatim except ``self._session``/``self._cfg`` become the *session*/
    *cfg* parameters (the ONLY two ``self`` reads the original method made)
    and the bare 2-tuple return becomes ``BuiltRecorders``.

    Tolerates individual recorder failures by logging and returning ``None``
    for that slot. Callable from a worker thread: reads only its arguments
    (safe — a rotation in flight holds ``_rotation_pending``, which blocks
    any concurrent mutation of ``_session``/``_cfg``, and those attributes
    are not reassigned mid-session). Called (via ``ScarecrowApp``'s thin
    ``_build_recorders_for_segment`` delegator, which supplies *session*/
    *cfg* from ``self``) by ``finalize_rotation_worker``,
    ``devices.refresh_devices`` — both invoke it from a worker thread.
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
    if sys_audio_enabled:
        sys_path = session.audio_sys_path_for_segment(segment_number)
        try:
            if aggregate_sample_rate is None:
                raise ValueError("aggregate_sample_rate is required for sys capture")
            sys_capture = SystemAudioCapture(
                output_path=sys_path,
                sample_rate=int(aggregate_sample_rate),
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
) -> BuiltRecorders:
    """Worker-thread body of ``ScarecrowApp._finalize_rotation``'s
    ``_blocking`` closure.

    app.py origin: ``_finalize_rotation``'s ``_blocking`` (760-774),
    verbatim: stop the outgoing mic recorder (exception logged, not
    raised), leave the outgoing aggregate-backed writer alive until the on-loop
    holder swap, then build the replacement pair via the injected
    *build_recorders* callable — the exact bound method
    (``ScarecrowApp._build_recorders_for_segment``) the
    closure called pre-extraction, which itself still returns a bare tuple
    (see ``BuiltRecorders``'s docstring), wrapped here into a
    ``BuiltRecorders`` for this function's typed return.
    """
    if old_mic_recorder:
        try:
            old_mic_recorder.stop()
        except Exception:
            log.exception("Failed to stop mic recorder during rotation")
    mic_recorder, sys_capture = build_recorders(next_seg, mic_device_id=mic_device_id)
    return BuiltRecorders(mic_recorder=mic_recorder, sys_capture=sys_capture)
