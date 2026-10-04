"""Lazy existing-tap CATapDescription binding, independent of audio ownership.

Constructing this module or its adapters never loads a framework. The owner
checkpoint can verify injected bindings, but cannot activate production routing.
"""

from __future__ import annotations

import ctypes
from collections.abc import Callable
from dataclasses import dataclass

from scarecrow.audio_app_inventory import (
    MAX_APP_OBSERVATIONS,
    AppObservation,
    AudioAppInventory,
)


class RoutingBindingUnavailableError(RuntimeError):
    """Required existing-tap property or complete process evidence is missing."""


@dataclass(frozen=True, slots=True)
class ExistingTapBinding:
    """Borrowed identity; this object never destroys a tap or aggregate."""

    tap_id: int
    tap_uuid: str
    aggregate_id: int
    resource: object

    @classmethod
    def from_handle(cls, handle: object) -> ExistingTapBinding:
        """Validate an already owned MicTapHandle without calling a factory."""
        tap_id = getattr(handle, "tap_id", None)
        aggregate_id = getattr(handle, "aggregate_id", None)
        tap_uuid = getattr(handle, "tap_uuid", None)
        if (
            type(tap_id) is not int
            or tap_id <= 0
            or type(aggregate_id) is not int
            or aggregate_id <= 0
            or not isinstance(tap_uuid, str)
            or not tap_uuid.strip()
        ):
            raise RoutingBindingUnavailableError("existing tap identity unavailable")
        return cls(tap_id, tap_uuid, aggregate_id, handle)


class LazyCoreAudioTapAPI:
    """Property-only bridge; callers must explicitly enter a qualified host seam.

    No creation, destruction, stream opening or inventory call occurs here.
    Returned ObjC descriptions are copied immediately by CATapRoutingBinding.
    """

    def read_description(self, tap_id: int):
        """Read tdsc only when explicitly invoked by a qualified caller."""
        import objc

        from scarecrow import _coreaudio

        pointer = _coreaudio.get_tap_description_pointer(tap_id)
        return objc.objc_object(c_void_p=pointer)

    def set_description(self, tap_id: int, description) -> None:
        """Set tdsc on the same supplied AudioObjectID."""
        import objc

        from scarecrow import _coreaudio

        _coreaudio.set_tap_description_pointer(tap_id, objc.pyobjc_id(description))


class CATapRoutingBinding:
    """Copy/edit/read back CATapDescription through injected property functions.

    The description's UUID, private/mixdown/channel/device/stream properties
    and unknown fields are preserved by its own copy operation. Only the four
    routing properties are changed. This adapter is not a runtime capability.
    """

    def __init__(self, api=None, *, fixture_only: bool = False) -> None:
        self.api = api if api is not None else LazyCoreAudioTapAPI()
        self.fixture_only = fixture_only is True and api is not None
        if isinstance(self.api, LazyCoreAudioTapAPI):
            self.fixture_only = False

    @staticmethod
    def _read_fields(description) -> dict:
        try:
            return {
                "tap_uuid": str(description.UUID()),
                "bundle_ids": tuple(description.bundleIDs()),
                "exclusive": description.isExclusive(),
                "restore": description.isProcessRestoreEnabled(),
                "mute": description.isMuted(),
            }
        except Exception as exc:
            raise RoutingBindingUnavailableError(
                "bundle restoration properties unavailable"
            ) from exc

    @staticmethod
    def _preserved_fields(description):
        try:
            return (
                description.isPrivate(),
                description.isMono(),
                description.isMixdown(),
                description.deviceUID(),
                description.stream(),
            )
        except Exception as exc:
            raise RoutingBindingUnavailableError(
                "tap topology properties unavailable"
            ) from exc

    def verify(
        self, binding: ExistingTapBinding, desired, current: Callable[[], bool]
    ) -> dict:
        """Exercise property application only in an explicitly injected fixture."""
        if not self.fixture_only:
            raise RoutingBindingUnavailableError("production activation unavailable")
        if not current():
            raise RoutingBindingUnavailableError("stale before description read")
        original = self.api.read_description(binding.tap_id)
        if not current():
            raise RoutingBindingUnavailableError("stale after description read")
        fields = self._read_fields(original)
        preserved = self._preserved_fields(original)
        if fields["tap_uuid"] != binding.tap_uuid:
            raise RoutingBindingUnavailableError("existing tap UUID mismatch")
        try:
            changed = original.copy()
            if changed is original:
                raise ValueError("description copy aliases original")
            changed.setBundleIDs_(list(desired.bundle_ids))
            changed.setExclusive_(desired.exclusive)
            changed.setProcessRestoreEnabled_(True)
            changed.setMuteBehavior_(0)
        except Exception as exc:
            raise RoutingBindingUnavailableError(
                "description copy/setters unavailable"
            ) from exc
        expected = {
            "tap_uuid": binding.tap_uuid,
            "bundle_ids": desired.bundle_ids,
            "exclusive": desired.exclusive,
            "restore": True,
            "mute": 0,
        }
        if (
            not current()
            or self._read_fields(changed) != expected
            or self._preserved_fields(changed) != preserved
        ):
            raise RoutingBindingUnavailableError(
                "stale or invalid prepared description"
            )
        self.api.set_description(binding.tap_id, changed)
        if not current():
            raise RoutingBindingUnavailableError("stale before readback")
        readback = self.api.read_description(binding.tap_id)
        actual = self._read_fields(readback)
        if not current():
            raise RoutingBindingUnavailableError("stale before publication")
        if (
            actual != expected
            or self._preserved_fields(readback) != preserved
            or type(actual["exclusive"]) is not bool
            or actual["restore"] is not True
            or type(actual["mute"]) is not int
        ):
            raise RoutingBindingUnavailableError(
                "existing tap description readback mismatch"
            )
        return {
            "state": "verified",
            "evidence_kind": "injected-hal-fixture",
            "tap_id": binding.tap_id,
            "tap_uuid": binding.tap_uuid,
            "aggregate_id": binding.aggregate_id,
            "bundle_ids": list(desired.bundle_ids),
            "exclusive": desired.exclusive,
            "process_restore_enabled": True,
            "mute_behavior": 0,
        }


def strict_process_observations(api=None) -> list[AppObservation]:
    """Observe complete process identities, retaining nullable output activity.

    Injection is mandatory in hermetic checks. The default library is loaded
    only if a separately qualified caller explicitly invokes this function.
    """
    if api is None:
        from scarecrow import _coreaudio as api
    try:
        objects = api.get_audio_process_list(require_complete=True)
        if len(objects) > MAX_APP_OBSERVATIONS:
            raise ValueError("process inventory exceeds capacity")
        rows = []
        for object_id in objects:
            if type(object_id) is not int or object_id <= 0:
                raise ValueError("invalid process object identity")
            pid = api.get_audio_process_pid(object_id)
            bundle_id = api.get_audio_process_bundle_id(object_id)
            activity = api.get_uint32_property(
                object_id, api.PROP_PROCESS_IS_RUNNING_OUTPUT
            )
            rows.append(
                AppObservation.parse(
                    {
                        "pid": pid,
                        "bundle_id": bundle_id,
                        "running": True,
                        "output_active": None if activity is None else bool(activity),
                    }
                )
            )
        if len({row.pid for row in rows}) != len(rows):
            raise ValueError("duplicate process identity")
        return rows
    except Exception as exc:
        raise RoutingBindingUnavailableError(
            "complete process observation unavailable"
        ) from exc


def observed_inventory(
    *, provider, process_subscribe, workspace_subscribe, on_change, self_bundle_ids=()
) -> AudioAppInventory:
    """Build the existing cache with non-querying invalidation callbacks.

    Provider refresh runs inside owner admission, not inside a HAL/workspace
    callback. Cleanup also fences retained callbacks after unsubscribe.
    """

    def wrap(subscribe):
        def attach(_refresh_callback):
            alive = [True]

            def changed(*_args):
                if alive[0]:
                    inventory.invalidate()
                    on_change()

            unsubscribe = subscribe(changed)
            if not callable(unsubscribe):
                raise RoutingBindingUnavailableError("observer cleanup unavailable")

            def cleanup():
                alive[0] = False
                unsubscribe()

            return cleanup

        return attach

    inventory = AudioAppInventory(
        provider,
        self_bundle_ids=self_bundle_ids,
        process_subscribe=wrap(process_subscribe),
        workspace_subscribe=wrap(workspace_subscribe),
    )
    return inventory


def read_existing_description_pointer(library, address_type, tap_id: int) -> int:
    """Read pointer-sized tdsc through explicitly supplied C property symbols."""
    if type(tap_id) is not int or tap_id <= 0:
        raise RoutingBindingUnavailableError("invalid existing tap ID")
    prop = address_type(
        int.from_bytes(b"tdsc", "big"), int.from_bytes(b"glob", "big"), 0
    )
    pointer = ctypes.c_void_p()
    size = ctypes.c_uint32(ctypes.sizeof(pointer))
    status = library.AudioObjectGetPropertyData(
        tap_id, ctypes.byref(prop), 0, None, ctypes.byref(size), ctypes.byref(pointer)
    )
    if status or size.value != ctypes.sizeof(pointer) or not pointer.value:
        raise RoutingBindingUnavailableError("existing tap description unavailable")
    return pointer.value


def set_existing_description_pointer(library, address_type, tap_id, pointer_value):
    """Set pointer-sized tdsc, preserving the existing integer tap identity."""
    if (
        type(tap_id) is not int
        or tap_id <= 0
        or type(pointer_value) is not int
        or pointer_value <= 0
    ):
        raise RoutingBindingUnavailableError("invalid existing tap description pointer")
    prop = address_type(
        int.from_bytes(b"tdsc", "big"), int.from_bytes(b"glob", "big"), 0
    )
    pointer = ctypes.c_void_p(pointer_value)
    status = library.AudioObjectSetPropertyData(
        tap_id,
        ctypes.byref(prop),
        0,
        None,
        ctypes.sizeof(pointer),
        ctypes.byref(pointer),
    )
    if status:
        raise RoutingBindingUnavailableError(
            "existing tap description setter unavailable"
        )
