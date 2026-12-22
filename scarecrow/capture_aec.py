"""Shared native AEC replacement transaction effects."""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable
from dataclasses import dataclass

from scarecrow.audio_tap import release_held_stream
from scarecrow.capture_devices import DeviceRebuildTransaction

log = logging.getLogger(__name__)


class AECReplacementError(RuntimeError):
    """A replacement could not become a live AEC capture."""

    def __init__(self, message, *, mic_tap_handle=None, capture=None):
        super().__init__(message)
        self.mic_tap_handle = mic_tap_handle
        self.capture = capture


_UNSET_HANDLE = object()


@dataclass(frozen=True, slots=True)
class PreparedAECReplacement:
    """One replacement AEC and the handle transferred into it."""

    capture: object
    mic_tap_handle: object

    def resources(self) -> tuple[object, ...]:
        return (self.capture,)


class AECReplacementTransaction(DeviceRebuildTransaction):
    """Device transaction specialized for one aggregate-backed AEC swap."""

    def __init__(self, *, prepare: Callable[[], object]) -> None:
        super().__init__(
            prepare=prepare,
            resources=lambda result: (
                result.resources()
                if isinstance(result, PreparedAECReplacement)
                else (() if result is None else (result,))
            ),
            label="AEC replacement",
        )


def prepare_aec_replacement(
    old_aec: object | None,
    build: Callable[[object], object],
    *,
    mic_muted: bool = False,
    mic_tap_handle: object = _UNSET_HANDLE,
    deadline: float | None = None,
    admission: Callable[[object | None], None] | None = None,
    retain_on_failure: bool = False,
) -> PreparedAECReplacement | None:
    """Transfer the existing tap handle into one fresh, started AEC.

    ``None`` is a deliberate degraded result when no old capture or handle is
    available.  It never creates a second aggregate as a fallback.
    """
    if mic_tap_handle is _UNSET_HANDLE and old_aec is None:
        log.warning("AEC replacement has no old capture/aggregate")
        return None
    if mic_tap_handle is _UNSET_HANDLE:
        try:
            from scarecrow.aec_capture import EchoCancelledCapture

            if isinstance(old_aec, EchoCancelledCapture):
                handle = old_aec.detach_mic_tap_handle(deadline=deadline)
            else:
                handle = old_aec.detach_mic_tap_handle()
        except Exception:
            if not retain_on_failure:
                with contextlib.suppress(Exception):
                    old_aec.stop()
            raise
    else:
        handle = mic_tap_handle
    if handle is None:
        log.warning("AEC replacement has no aggregate handle")
        return None
    try:
        fresh = build(handle)
    except Exception as error:
        if retain_on_failure:
            raise AECReplacementError(
                "AEC replacement build failed",
                mic_tap_handle=handle,
            ) from error
        # The handle has already left the old object.  Give the old adapter a
        # chance to close any remaining stream state before the failed handoff
        # is reported; never leave a detached aggregate owner behind.
        release_held_stream(handle)
        with contextlib.suppress(Exception):
            old_aec.stop()
        raise
    try:
        if admission is not None:
            admission(fresh)
        if mic_muted:
            # Before start: a muted mic must not reach the first callbacks.
            fresh.pause(mic=True, far=False)
        fresh.start()
        if admission is not None:
            admission(fresh)
        if not bool(getattr(fresh, "is_alive", False)):
            raise AECReplacementError("AEC replacement did not open a live stream")
    except Exception as error:
        if retain_on_failure:
            raise AECReplacementError(
                "AEC replacement start failed",
                mic_tap_handle=handle,
                capture=fresh,
            ) from error
        with contextlib.suppress(Exception):
            fresh.stop()
        raise
    return PreparedAECReplacement(capture=fresh, mic_tap_handle=handle)


__all__ = [
    "AECReplacementError",
    "AECReplacementTransaction",
    "PreparedAECReplacement",
    "prepare_aec_replacement",
]


# Stateful AEC recovery effects receive the app as an explicit adapter.
