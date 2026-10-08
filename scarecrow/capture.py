"""Native segment recorder construction and rotation worker facade."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

from scarecrow import capture_factories
from scarecrow.capture_factories import CaptureFactories
from scarecrow.capture_rotation import BuiltRecorders
from scarecrow.capture_rotation import (
    finalize_rotation_worker as _finalize_rotation_worker,
)

if TYPE_CHECKING:
    from scarecrow.config import Config
    from scarecrow.session import Session

log = logging.getLogger(__name__)


def build_recorders_for_segment(
    session: Session | None,
    cfg: Config,
    segment_number: int,
    *,
    mic_device_id: int | None,
    sys_audio_enabled: bool,
    aggregate_sample_rate: int | float | None = None,
    factories: CaptureFactories | None = None,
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
    recorder_factory = (
        factories.recorder_factory
        if factories
        else capture_factories.segment_recorder_factory
    )
    system_capture_factory = (
        factories.system_capture_factory
        if factories
        else capture_factories.segment_system_capture_factory
    )

    if session is None:
        return BuiltRecorders(mic_recorder=None, sys_capture=None)

    mic_recorder: object | None
    mic_path = session.audio_path_for_segment(segment_number)
    try:
        mic_recorder = recorder_factory(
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
            sys_capture = system_capture_factory(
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
    old_mic_recorder: object | None,
    old_sys_capture: object | None,
    build_recorders: Callable[..., tuple[object | None, object | None]],
    next_seg: int,
    mic_device_id: int | None,
) -> BuiltRecorders:
    """Compatibility facade for the shared worker body.

    app.py origin: ``_finalize_rotation``'s ``_blocking`` (760-774),
    The shared implementation stops the outgoing mic recorder (exception
    logged, not raised), leaves the outgoing aggregate-backed writer alive
    until the on-loop holder swap, then builds the replacement pair via the
    injected
    *build_recorders* callable — the exact bound method
    (``ScarecrowApp._build_recorders_for_segment``) the
    closure called pre-extraction, which itself still returns a bare tuple
    (see ``BuiltRecorders``'s docstring), wrapped here into a
    ``BuiltRecorders`` for this function's typed return.
    """
    return _finalize_rotation_worker(
        old_mic_recorder,
        old_sys_capture,
        build_recorders,
        next_seg,
        mic_device_id,
    )
