"""Typed construction seams for the capture stack.

The capture owners deliberately keep construction in the existing modules.  A
``CaptureFactories`` value only names those construction points so callers can
inject hardware-free implementations without moving ownership or changing the
resource lifecycle.  The bundle is immutable; per-test overrides are made by
constructing a new bundle with :func:`dataclasses.replace`.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

type Factory = Callable[..., Any]
type DeviceProvider = Callable[[], Any]
type InputSwitcher = Callable[..., Any]


def _query_input_devices() -> object:
    """Resolve the legacy native device inventory lazily."""

    import sounddevice as sd

    return sd.query_devices()


def app_session_factory(**kwargs: Any) -> Any:
    """Construct the app session through the typed test seam."""

    from scarecrow.session import Session

    return Session(**kwargs)


def app_recorder_factory(**kwargs: Any) -> Any:
    """Construct the app microphone recorder through the typed test seam."""

    from scarecrow.recorder import AudioRecorder

    return AudioRecorder(**kwargs)


def segment_recorder_factory(**kwargs: Any) -> Any:
    """Construct a segment microphone recorder through the typed test seam."""

    from scarecrow.recorder import AudioRecorder

    return AudioRecorder(**kwargs)


def app_system_capture_factory(**kwargs: Any) -> Any:
    """Construct the app system writer through the typed test seam."""

    from scarecrow.sys_audio import SystemAudioCapture

    return SystemAudioCapture(**kwargs)


def segment_system_capture_factory(**kwargs: Any) -> Any:
    """Construct a segment system writer through the typed test seam."""

    from scarecrow.sys_audio import SystemAudioCapture

    return SystemAudioCapture(**kwargs)


def app_aec_factory(**kwargs: Any) -> Any:
    """Construct the app AEC instance through the typed test seam."""

    return fresh_aec_factory(**kwargs)


def fresh_aec_factory(**kwargs: Any) -> Any:
    """Construct a replacement AEC instance through the typed test seam."""

    from scarecrow.aec_capture import EchoCancelledCapture

    return EchoCancelledCapture(**kwargs)


def aggregate_factory(*args: Any, **kwargs: Any) -> Any:
    """Create the single mic+tap aggregate through the typed test seam."""

    from scarecrow.audio_tap import _create_mic_tap_aggregate

    return _create_mic_tap_aggregate(*args, **kwargs)


def destroy_aggregate_factory(*args: Any, **kwargs: Any) -> Any:
    """Destroy the single mic+tap aggregate through the typed test seam."""

    from scarecrow.audio_tap import destroy_mic_tap_aggregate

    return destroy_mic_tap_aggregate(*args, **kwargs)


def device_recorder_factory(**kwargs: Any) -> Any:
    """Construct a device-switch recorder through the typed test seam."""

    from scarecrow.recorder import AudioRecorder

    return AudioRecorder(**kwargs)


def _default_batch_factory(*args: Any, **kwargs: Any) -> Any:
    """Construct the batching coordinator lazily."""

    from scarecrow.batching import BatchCoordinator

    return BatchCoordinator(*args, **kwargs)


@dataclass(frozen=True, slots=True)
class CaptureFactories:
    """All concrete constructors used by an attended or headless capture.

    The call signatures intentionally stay open because the existing
    constructors have different keyword sets.  Type checking still makes the
    construction roles explicit, while preserving the established patch seams
    and allowing small fakes in hardware-free tests.
    """

    session_factory: Factory
    recorder_factory: Factory
    system_capture_factory: Factory
    aec_factory: Factory
    aggregate_factory: Factory
    batch_factory: Factory
    device_provider: DeviceProvider
    input_switcher: InputSwitcher
    destroy_aggregate_factory: Factory

    # Short role names make call sites read naturally without duplicating
    # storage or weakening the immutable bundle.
    @property
    def session(self) -> Factory:
        return self.session_factory

    @property
    def recorder(self) -> Factory:
        return self.recorder_factory

    @property
    def system_capture(self) -> Factory:
        return self.system_capture_factory

    @property
    def aec(self) -> Factory:
        return self.aec_factory

    @property
    def aggregate(self) -> Factory:
        return self.aggregate_factory

    @property
    def batch(self) -> Factory:
        return self.batch_factory

    @property
    def devices(self) -> DeviceProvider:
        return self.device_provider

    @classmethod
    def defaults(cls) -> CaptureFactories:
        """Return production constructors without opening hardware.

        Imports happen only when the bundle is requested, not while this
        module is imported.  The resulting constructors are the same concrete
        classes used before the bundle existed.
        """

        from scarecrow import devices
        from scarecrow.aec_capture import EchoCancelledCapture
        from scarecrow.batching import BatchCoordinator
        from scarecrow.recorder import AudioRecorder
        from scarecrow.session import Session
        from scarecrow.sys_audio import SystemAudioCapture

        return cls(
            session_factory=Session,
            recorder_factory=AudioRecorder,
            system_capture_factory=SystemAudioCapture,
            aec_factory=EchoCancelledCapture,
            aggregate_factory=aggregate_factory,
            batch_factory=BatchCoordinator,
            device_provider=_query_input_devices,
            input_switcher=devices.switch_input_device,
            destroy_aggregate_factory=destroy_aggregate_factory,
        )

    @classmethod
    def for_app(cls) -> CaptureFactories:
        """Return app-compatible defaults while preserving legacy patch seams.

        The TUI and its tests resolve construction through these named seams;
        no concrete constructor is imported into the presentation module.
        """

        from scarecrow import devices

        return cls(
            session_factory=app_session_factory,
            recorder_factory=app_recorder_factory,
            system_capture_factory=app_system_capture_factory,
            aec_factory=app_aec_factory,
            aggregate_factory=aggregate_factory,
            batch_factory=_default_batch_factory,
            device_provider=_query_input_devices,
            input_switcher=devices.switch_input_device,
            destroy_aggregate_factory=destroy_aggregate_factory,
        )


# Name used by early adopters of the decomposition plan.  Keep it as an alias
# so a caller cannot accidentally create two subtly different bundle types.
CaptureFactoryBundle = CaptureFactories


__all__ = ["CaptureFactories", "CaptureFactoryBundle"]
