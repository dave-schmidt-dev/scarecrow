"""Lazy existing-tap CATapDescription binding, independent of audio ownership.

Constructing this module or its adapters never loads a framework. Production
receipts require unchanged declared native methods and independent owner context;
activation additionally requires producer evidence and the owner-held host gate.
"""

from __future__ import annotations

import ctypes
from collections import Counter
from dataclasses import dataclass

from scarecrow.audio_app_inventory import (
    MAX_APP_OBSERVATIONS,
    AppObservation,
    AudioAppInventory,
)


def native_macos_version() -> tuple[int, int, int] | None:
    """Resolve the real native OS version lazily, bypassing SDK compatibility."""
    try:
        from Foundation import NSProcessInfo

        major, minor, patch = NSProcessInfo.processInfo().operatingSystemVersion()
        values = (major, minor, patch)
        if any(type(value) is not int or value < 0 for value in values):
            return None
        return values
    except Exception:
        return None


READBACK_MISMATCH_LABELS = frozenset(
    {
        "bundle_membership",
        "bundle_multiplicity",
        "uuid",
        "exclusive",
        "restore",
        "mute",
        "preserved",
        "type",
        "unknown",
    }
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


_DESCRIPTION_FIELDS = (
    ("name", "setName_"),
    ("UUID", "setUUID_"),
    ("processes", "setProcesses_"),
    ("bundleIDs", "setBundleIDs_"),
    ("isMono", "setMono_"),
    ("isExclusive", "setExclusive_"),
    ("isMixdown", "setMixdown_"),
    ("isPrivate", "setPrivate_"),
    ("isProcessRestoreEnabled", "setProcessRestoreEnabled_"),
    ("isMuted", "setMuteBehavior_"),
    ("deviceUID", "setDeviceUID_"),
    ("stream", "setStream_"),
)


def clone_tap_description(description):
    """Create an owned description with all twelve SDK fields, without NSCopying."""
    clone = type(description).alloc().initStereoGlobalTapButExcludeProcesses_([])
    if clone is None or clone is description:
        raise RoutingBindingUnavailableError("description clone aliases original")
    for getter, setter in _DESCRIPTION_FIELDS:
        value = getattr(description, getter)()
        if getter in ("processes", "bundleIDs"):
            value = list(value)
        getattr(clone, setter)(value)
    return clone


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
        try:
            # The HAL getter owns +1; the copied proxy survives its release.
            return clone_tap_description(objc.objc_object(c_void_p=pointer))
        finally:
            _coreaudio.cfrelease(pointer)

    def set_description(self, tap_id: int, description) -> None:
        """Set tdsc on the same supplied AudioObjectID."""
        import objc

        from scarecrow import _coreaudio

        _coreaudio.set_tap_description_pointer(tap_id, objc.pyobjc_id(description))

    def supports_bundle_routing(self) -> bool:
        """Check the OS before loading ObjC's 26-only selectors."""
        version = native_macos_version()
        return version is not None and version >= (26, 0, 0)

    def aggregate_tap_uuids(self, aggregate_id: int) -> tuple[str, ...]:
        """Read aggregate membership, releasing the caller-owned CFArray."""
        import objc

        from scarecrow import _coreaudio

        pointer = read_existing_description_pointer(
            _coreaudio._ca,
            _coreaudio.AudioObjectPropertyAddress,
            aggregate_id,
            selector=b"tap#",
        )
        try:
            return tuple(str(value) for value in objc.objc_object(c_void_p=pointer))
        finally:
            _coreaudio.cfrelease(pointer)

    def aggregate_composition(self, aggregate_id: int) -> dict:
        """Copy the full aggregate composition while its CF owner is retained."""
        import objc

        from scarecrow import _coreaudio

        pointer = read_existing_description_pointer(
            _coreaudio._ca,
            _coreaudio.AudioObjectPropertyAddress,
            aggregate_id,
            selector=b"acom",
        )
        try:

            def plain(value):
                if hasattr(value, "items"):
                    return {str(key): plain(item) for key, item in value.items()}
                if not isinstance(
                    value, (str, bytes, int, float, bool, type(None))
                ) and hasattr(value, "__iter__"):
                    return tuple(plain(item) for item in value)
                return value

            return plain(objc.objc_object(c_void_p=pointer))
        finally:
            _coreaudio.cfrelease(pointer)


# Freeze the declared implementations before any test/consumer overrides. These
# distinguish ordinary injected adapters from native evidence, not hostile Python.
_DECLARED_API_METHODS = tuple(
    (name, getattr(LazyCoreAudioTapAPI, name))
    for name in (
        "read_description",
        "set_description",
        "aggregate_composition",
        "aggregate_tap_uuids",
        "supports_bundle_routing",
    )
)


def _declared_native_api(api) -> bool:
    """Deny production provenance after any instance/class method substitution."""
    return type(api) is LazyCoreAudioTapAPI and all(
        name not in vars(api)
        and vars(LazyCoreAudioTapAPI).get(name) is declared
        and getattr(getattr(api, name), "__func__", None) is declared
        for name, declared in _DECLARED_API_METHODS
    )


class CATapRoutingBinding:
    """Copy/edit/read back CATapDescription through injected property functions.

    An explicit owned clone preserves all twelve SDK fields before routing edits.
    No NSCopying support is assumed. This adapter is not a runtime capability.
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
                description.name(),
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

    @staticmethod
    def _bundle_counts(values):
        """Count exact validated identities without coercing or losing repeats."""
        if not isinstance(values, (tuple, list)) or len(values) > MAX_APP_OBSERVATIONS:
            return None
        if any(
            not isinstance(value, str)
            or not value
            or len(value) > 255
            or value.strip() != value
            or any(char.isspace() or ord(char) < 32 for char in value)
            for value in values
        ):
            return None
        return Counter(values)

    @classmethod
    def _policy_fields_match(cls, actual, expected):
        """Compare bundle criteria as a multiset; all other policy fields stay exact.

        CATapDescription bundleIDs names inclusion/exclusion criteria, not an
        ordered route. Observed order is retained separately in binding output.
        """
        try:
            keys = {"tap_uuid", "bundle_ids", "exclusive", "restore", "mute"}
            if type(actual) is not dict or type(expected) is not dict:
                return False
            if actual.keys() != keys or expected.keys() != keys:
                return False
            bundles, wanted = (
                cls._bundle_counts(actual["bundle_ids"]),
                cls._bundle_counts(expected["bundle_ids"]),
            )
            return (
                bundles is not None
                and wanted is not None
                and bundles == wanted
                and isinstance(actual["tap_uuid"], str)
                and isinstance(expected["tap_uuid"], str)
                and actual["tap_uuid"] == expected["tap_uuid"]
                and type(actual["exclusive"]) is bool
                and type(expected["exclusive"]) is bool
                and actual["exclusive"] == expected["exclusive"]
                and actual["restore"] is True
                and expected["restore"] is True
                and type(actual["mute"]) is int
                and type(expected["mute"]) is int
                and actual["mute"] == expected["mute"]
            )
        except Exception:
            return False

    def _readback_mismatches(self, actual, expected, readback, preserved):
        """Describe an already rejected readback without exposing any values.

        Metadata is best effort: malformed fields cannot replace the original
        binding failure. This function never decides whether policy is accepted.
        """
        labels = []
        try:
            if actual["tap_uuid"] != expected["tap_uuid"]:
                labels.append("uuid")
            counts = self._bundle_counts(actual["bundle_ids"])
            wanted_counts = self._bundle_counts(expected["bundle_ids"])
            if counts is None or wanted_counts is None:
                labels.extend(("type", "unknown"))
            elif counts != wanted_counts:
                if counts.keys() != wanted_counts.keys():
                    labels.append("bundle_membership")
                if counts.keys() == wanted_counts.keys() or any(
                    counts[key] != wanted_counts[key]
                    for key in counts.keys() & wanted_counts.keys()
                ):
                    labels.append("bundle_multiplicity")
            for field, kind in (("exclusive", bool), ("restore", bool), ("mute", int)):
                wrong_type = type(actual[field]) is not kind
                if actual[field] != expected[field] or wrong_type:
                    labels.append(field)
                if wrong_type:
                    labels.append("type")
            kept = self._preserved_fields(readback)
            if kept != preserved:
                labels.append("preserved")
            if any(
                type(a) is not type(b) for a, b in zip(kept, preserved, strict=True)
            ):
                labels.append("type")
        except Exception:
            labels.append("unknown")
        return tuple(dict.fromkeys(labels or ("unknown",)))

    def verify(self, binding, desired, current):
        """Exercise property application only in an explicitly injected fixture."""
        if not self.fixture_only:
            raise RoutingBindingUnavailableError("production activation unavailable")
        return self._verify(binding, desired, current)

    def verify_production(self, binding, desired, current, *, expected):
        """Normalize native property failures without publishing partial proof."""
        try:
            return self._verify_production(binding, desired, current, expected=expected)
        except RoutingBindingUnavailableError:
            raise
        except Exception as exc:
            raise RoutingBindingUnavailableError(
                "production binding unavailable"
            ) from exc

    def _verify_production(self, binding, desired, current, *, expected):
        """Read back this owned tap; this does not qualify acoustic live effect.

        Expected context is independently captured by the owner, never derived
        from the receipt. Injection exercises the same algorithm but cannot mint
        real-path production evidence.
        """
        from scarecrow.routing_activation import BindingReceipt, _issue_binding_receipt

        native_before = _declared_native_api(self.api)
        if self.fixture_only or not self.api.supports_bundle_routing():
            raise RoutingBindingUnavailableError(
                "macOS 26 bundle selectors unavailable"
            )
        if not isinstance(expected, BindingReceipt) or (
            expected.tap_id != binding.tap_id
            or expected.tap_uuid != binding.tap_uuid
            or expected.aggregate_id != binding.aggregate_id
            or expected.preferences_revision != desired.preferences_revision
            or expected.inventory_revision != desired.inventory_revision
            or expected.inventory_generation != desired.inventory_generation
            or expected.operation_generation != desired.operation_generation
            or not expected.candidate_id
            or not expected.operation_id
            or expected.restoration_verified is not True
        ):
            raise RoutingBindingUnavailableError("independent owner context mismatch")

        if not current():
            raise RoutingBindingUnavailableError("stale before topology read")
        topology = self.api.aggregate_composition(binding.aggregate_id)
        if (
            topology.get("uid") != getattr(binding.resource, "aggregate_uid", None)
            or topology.get("master") != getattr(binding.resource, "mic_uid", None)
            or tuple(item.get("uid") for item in topology.get("subdevices", ()))
            != (getattr(binding.resource, "mic_uid", None),)
            or tuple(item.get("uid") for item in topology.get("taps", ()))
            != (binding.tap_uuid,)
            or not current()
        ):
            raise RoutingBindingUnavailableError("owned aggregate topology mismatch")

        def fenced():
            if not current():
                return False
            members = self.api.aggregate_tap_uuids(binding.aggregate_id)
            actual_topology = self.api.aggregate_composition(binding.aggregate_id)
            return (
                members == (binding.tap_uuid,)
                and actual_topology == topology
                and current()
            )

        result = self._verify(binding, desired, fenced, production=True)
        if not fenced():
            raise RoutingBindingUnavailableError("stale production publication")
        real = native_before and _declared_native_api(self.api)
        result["evidence_kind"] = (
            "catap-readback" if real else "synthetic-catap-readback"
        )
        result["receipt"] = _issue_binding_receipt(expected) if real else None
        return result

    def _verify(self, binding, desired, current, *, production=False) -> dict:
        """Copy, set and read back without any graph creation/destruction."""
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
            changed = clone_tap_description(original)
            if changed is original:
                raise ValueError("description copy aliases original")
            if production:
                changed.setProcesses_([])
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
            or not self._policy_fields_match(self._read_fields(changed), expected)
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
            not self._policy_fields_match(actual, expected)
            or self._preserved_fields(readback) != preserved
            or type(actual["exclusive"]) is not bool
            or actual["restore"] is not True
            or type(actual["mute"]) is not int
        ):
            error = RoutingBindingUnavailableError(
                "existing tap description readback mismatch"
            )
            error.readback_mismatches = self._readback_mismatches(
                actual, expected, readback, preserved
            )
            raise error
        if (
            production
            and not desired.bundle_ids
            and desired.exclusive
            and tuple(readback.processes())
        ):
            raise RoutingBindingUnavailableError("legacy all-mode exclusions remain")
        return {
            "state": "verified",
            "evidence_kind": "injected-hal-fixture",
            "tap_id": binding.tap_id,
            "tap_uuid": actual["tap_uuid"],
            "aggregate_id": binding.aggregate_id,
            "bundle_ids": list(actual["bundle_ids"]),
            "exclusive": actual["exclusive"],
            "process_restore_enabled": actual["restore"],
            "mute_behavior": actual["mute"],
        }


def strict_process_observations(api=None, *, app_resolver=None) -> list[AppObservation]:
    """Observe complete process identities, retaining nullable output activity.

    Injection is mandatory in hermetic checks. The default library is loaded
    only if a separately qualified caller explicitly invokes this function.

    Each row also carries its top-level ``.app`` bundle identity when the process
    path resolves (REAL-ROUTE M5 grouping). ``app_resolver`` maps a pid to
    ``(bundle id, name)`` or ``None``; it defaults to the real libproc lookup only
    with the real HAL, and an injected ``api`` may supply
    ``get_audio_process_app_bundle``. A failed lookup leaves the row ungrouped.
    """
    if api is None:
        from scarecrow import _coreaudio as api
        from scarecrow.app_bundle_resolver import make_app_resolver

        app_resolver = app_resolver or make_app_resolver()
    else:
        app_resolver = app_resolver or getattr(
            api, "get_audio_process_app_bundle", None
        )
    try:
        objects = api.get_audio_process_list(require_complete=True)
        if len(objects) > MAX_APP_OBSERVATIONS:
            raise ValueError("process inventory exceeds capacity")
        if len(set(objects)) != len(objects):
            raise ValueError("duplicate process object identity")
        rows = []
        for object_id in objects:
            if type(object_id) is not int or object_id <= 0:
                raise ValueError("invalid process object identity")
            pid = api.get_audio_process_pid(object_id)
            strict_identity = getattr(api, "get_audio_process_bundle_identity", None)
            if strict_identity is not None:
                bundle_id = strict_identity(object_id)
            else:
                bundle_id = api.get_audio_process_bundle_id(object_id)
                if bundle_id is None:
                    raise ValueError("process identity read failed")
                bundle_id = bundle_id or None
            activity = api.get_uint32_property(
                object_id, api.PROP_PROCESS_IS_RUNNING_OUTPUT
            )
            container = None
            if app_resolver is not None and type(pid) is int and pid > 0:
                try:
                    container = app_resolver(pid)
                except Exception:
                    container = None  # grouping is best effort, never fatal
            rows.append(
                AppObservation.parse(
                    {
                        "pid": pid,
                        "bundle_id": bundle_id,
                        "running": True,
                        "output_active": None if activity is None else bool(activity),
                        "app_bundle_id": container[0] if container else None,
                        "app_name": container[1] if container else None,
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


def read_existing_description_pointer(
    library, address_type, tap_id: int, *, selector=b"tdsc"
) -> int:
    """Read pointer-sized tdsc through explicitly supplied C property symbols."""
    if type(tap_id) is not int or tap_id <= 0:
        raise RoutingBindingUnavailableError("invalid existing tap ID")
    prop = address_type(
        int.from_bytes(selector, "big"), int.from_bytes(b"glob", "big"), 0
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
