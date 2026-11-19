"""
Device-name formatting, input-device switching, and the stale-topology refresh check.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from scarecrow import capture_factories
from scarecrow import devices as _devices_facade
from scarecrow.capture_factories import CaptureFactories

from .identity import find_input_index_by_name, log

if TYPE_CHECKING:
    from concurrent.futures import Future

    from scarecrow.config import Config
    from scarecrow.recorder import AudioRecorder
    from scarecrow.sys_audio import SystemAudioCapture


def device_name(sd, index: int | None) -> str | None:
    """Return the PortAudio device name for *index*, or None.

    app.py origin: ``_device_name`` staticmethod (1795-1804), verbatim
    (``self`` dropped; ``sd`` stays a plain parameter as before).
    """
    if index is None:
        return None
    try:
        info = sd.query_devices(index)
        return info.get("name") if isinstance(info, dict) else None
    except Exception:
        return None


@dataclass(slots=True)
class InputSwitchResult:
    """Outcome of ``switch_input_device``'s worker-thread body.

    app.py origin: ``_switch_input_device``'s ``_done`` (1753-1770) consumes
    only the new recorder — a thin one-field wrapper (rather than returning
    the bare ``AudioRecorder``) so this result shape matches
    ``DeviceRefreshResult``'s and can grow a field later without changing
    the call signature.
    """

    mic_recorder: AudioRecorder


def switch_input_device(
    *,
    new_mic_path: Path,
    device_id: int,
    device_name: str | None = None,
    cfg: Config,
    mic_muted: bool,
    pre_futures: list[Future[str | None]],
    old_recorder: AudioRecorder,
    start_recorder: bool = True,
    require_old_stop: bool = False,
    factories: CaptureFactories | None = None,
) -> InputSwitchResult:
    """Worker-thread body of ``ScarecrowApp._switch_input_device``.

    app.py origin: ``_switch_input_device``'s ``_blocking`` (1733-1751),
    verbatim. Waits (bounded, ``timeout=5``) on the futures that were
    already in flight before the caller's on-loop drain; a timeout is
    logged and otherwise ignored (matching the original — the new recorder
    still starts). Stops the old recorder, then constructs a new
    ``AudioRecorder`` on *device_id*. Legacy callers retain best-effort stop
    behavior by leaving ``require_old_stop`` false. The device-switch
    aggregate handover sets it true: a stop failure must abort before
    aggregate creation because creation is only safe with zero open
    ``InputStream`` objects. With ``start_recorder=False`` the returned
    recorder is deliberately unstarted so the caller can rebuild the
    aggregate while no replacement ``InputStream`` is open. The caller then
    invokes :func:`start_input_device` after the rebuild. A constructor or
    ``AudioRecorder.start()`` failure propagates through
    ``_run_teardown_off_loop`` to the caller's ``_err``, which never advances
    ``_mic_device_id``/``_audio_recorder``. If *device_name* is supplied, the
    deferred start resolves that name against the post-rebuild device table
    before opening the replacement stream.
    """
    for fut in pre_futures:
        try:
            fut.result(timeout=5)
        except Exception:
            log.warning("In-flight batch timed out during device switch")
    try:
        old_recorder.stop()
    except Exception:
        if require_old_stop:
            raise
        log.warning(
            "Old input recorder stop failed during device switch",
            exc_info=True,
        )
    recorder_factory = (
        factories.recorder_factory
        if factories
        else capture_factories.device_recorder_factory
    )
    new_recorder = recorder_factory(
        output_path=new_mic_path,
        sample_rate=cfg.RECORDING_SAMPLE_RATE,
        device=device_id,
        cfg=cfg,
    )
    if start_recorder:
        _devices_facade.start_input_device(
            new_recorder,
            mic_muted=mic_muted,
            device_id=device_id,
            device_name=device_name,
        )
    return InputSwitchResult(mic_recorder=new_recorder)


def start_input_device(
    recorder: AudioRecorder,
    *,
    mic_muted: bool,
    device_id: int,
    device_name: str | None = None,
) -> int:
    """Resolve and start a constructed replacement recorder.

    A supplied *device_name* is resolved immediately before opening the
    stream, after any aggregate/AEC creation that may have reinitialized
    PortAudio. Returns the actual index opened.
    """
    resolved_device_id = device_id
    if device_name is not None:
        import sounddevice as sd

        resolved_device_id = find_input_index_by_name(sd, device_name)
        if resolved_device_id is None:
            raise RuntimeError(
                f"Requested input device disappeared during switch: {device_name}"
            )
    recorder.set_device(resolved_device_id)
    if mic_muted:
        recorder.start(paused=True)
        recorder.pause()
    else:
        recorder.start()
    return resolved_device_id


@dataclass(slots=True)
class DeviceRefreshResult:
    """Outcome of ``refresh_devices``'s worker-thread body.

    app.py origin: ``_sync_audio_devices_if_stale``'s ``_done`` (1959-1993)
    consumes exactly these four fields (previously an unpacked 4-tuple).
    """

    new_mic_device_id: int | None
    mic_recorder: AudioRecorder | None
    sys_capture: SystemAudioCapture | None


def refresh_devices(
    *,
    old_mic_recorder: AudioRecorder | None,
    old_sys_capture: SystemAudioCapture | None,
    pinned_mic_name: str | None,
    next_seg: int,
    build_recorders: Callable[
        ..., tuple[AudioRecorder | None, SystemAudioCapture | None]
    ],
    skip_reinit: bool = False,
) -> DeviceRefreshResult:
    """Worker-thread body of ``ScarecrowApp._sync_audio_devices_if_stale``.

    app.py origin: ``_sync_audio_devices_if_stale``'s ``_blocking``
    (1922-1957), verbatim except ``self._find_input_index_by_name`` becomes a
    direct call to this module's ``find_input_index_by_name``, and
    ``self._build_recorders_for_segment`` is injected as *build_recorders*
    (that builder stays on ``ScarecrowApp`` this phase — Phase 5.1 moves it
    to ``capture.py``).

    PM-1/CR-1 (INV-6): the PortAudio re-init (``sd._terminate()`` /
    ``sd._initialize()``) is deliberately NOT wrapped in
    ``contextlib.suppress`` — a failure here MUST raise so it propagates
    through ``_run_teardown_off_loop`` to the caller's ``_err``, which
    leaves ``_ca_device_count`` at its stale value for the next tick's
    retry, instead of this being silently marked "refreshed".

    When *skip_reinit* is ``True``, only this later PortAudio cycle is
    bypassed. It never protected the raw mic from aggregate creation's own
    PortAudio reinitialization, so callers must stop creation-sensitive input
    streams before they create a fresh aggregate. This worker still accepts
    ``None`` for already-stopped resources so the later refresh cannot stop
    them twice.
    """
    import sounddevice as sd

    if old_mic_recorder is not None:
        with contextlib.suppress(Exception):
            old_mic_recorder.stop()
    if old_sys_capture is not None:
        with contextlib.suppress(Exception):
            old_sys_capture.stop()

    # Cycle PortAudio so it re-enumerates the live CoreAudio device list.
    if not skip_reinit:
        sd._terminate()
        sd._initialize()

    # Re-resolve the pinned microphone index after the cycle.
    new_mic_device_id = None
    if pinned_mic_name is not None:
        # None here means the pinned mic is gone → fall back to default.
        new_mic_device_id = find_input_index_by_name(sd, pinned_mic_name)

    mic_recorder, sys_capture = build_recorders(
        next_seg,
        mic_device_id=new_mic_device_id,
    )
    return DeviceRefreshResult(
        new_mic_device_id=new_mic_device_id,
        mic_recorder=mic_recorder,
        sys_capture=sys_capture,
    )
