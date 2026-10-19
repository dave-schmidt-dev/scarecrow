"""Bluetooth-input detection, device-index lookup, and the device-topology snapshot."""

from __future__ import annotations

import logging
from dataclasses import dataclass

log = logging.getLogger("scarecrow.devices")


_BT_KEYWORDS = (
    "airpod",
    "beats",
    "bose",
    "jabra",
    "sony",
    "jbl",
    "sennheiser",
    "plantronics",
    "poly",
    "anker",
    "nothing ear",
    "galaxy bud",
)


def is_bluetooth_input() -> tuple[bool, str]:
    """Return (is_bt, device_name) for the current default input device.

    app.py origin: ``_is_bluetooth_input`` (64-108), verbatim (already a
    module-level function pre-extraction, just relocated).

    Uses system_profiler SPBluetoothDataType for reliable transport-type
    detection; falls back to keyword matching if that fails.
    """
    import json as _json
    import subprocess

    import sounddevice as sd

    try:
        dev_info = sd.query_devices(sd.default.device[0])
        dev_name: str = (
            dev_info.get("name", "") if isinstance(dev_info, dict) else str(dev_info)
        )
    except Exception:
        return False, ""

    # Primary: CoreAudio transport type via system_profiler
    try:
        result = subprocess.run(
            ["system_profiler", "SPBluetoothDataType", "-json"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        data = _json.loads(result.stdout)
        bt_section = data.get("SPBluetoothDataType", [{}])[0]
        # Devices appear under various keys; check all device_title entries
        bt_devices = bt_section.get("device_title", [])
        bt_names = [next(iter(d.keys())) for d in bt_devices if isinstance(d, dict)]
        for bt_name in bt_names:
            if dev_name.startswith(bt_name) or bt_name.startswith(dev_name):
                return True, dev_name
        # system_profiler succeeded but device not found in BT list
        return False, dev_name
    except Exception:
        pass

    # Fallback: keyword match on device name
    low = dev_name.lower()
    if any(kw in low for kw in _BT_KEYWORDS):
        return True, dev_name
    return False, dev_name


def find_input_index_by_name(sd, name: str) -> int | None:
    """Return the index of an input device whose name matches *name* exactly.

    app.py origin: ``_find_input_index_by_name`` staticmethod (1806-1819),
    verbatim.
    """
    try:
        for i, dev in enumerate(sd.query_devices()):
            if (
                isinstance(dev, dict)
                and dev.get("max_input_channels", 0) > 0
                and dev.get("name", "") == name
            ):
                return i
    except Exception:
        return None
    return None


# app.py origin: ScarecrowApp._SELF_OWNED_AUDIO_UID_PREFIXES (3469-3472).
# Moved to module scope with the two classmethods that were its only readers.
SELF_OWNED_AUDIO_UID_PREFIXES: tuple[str, ...] = (
    "com.scarecrow.mictap-",
    "com.scarecrow.tap-",
)


def input_device_uid(name: str | None) -> str | None:
    """Resolve the CoreAudio UID of the PortAudio input device named *name*.

    Args:
        name: PortAudio device name, or ``None`` for the default input device
            an unpinned ``AudioRecorder(device=None)`` would open.

    Returns:
        The first input-capable device's non-empty CoreAudio UID that matches
        *name* and is not a Scarecrow-owned virtual device, or ``None`` when
        the name cannot be resolved.
    """
    try:
        import sounddevice as sd

        from scarecrow import _coreaudio

        if name is None:
            default = sd.query_devices(kind="input")
            if not isinstance(default, dict):
                raise TypeError("default input query did not return a mapping")
            name = default.get("name")
        for device_id in _coreaudio.list_device_ids():
            if (
                _coreaudio.get_string_property(device_id, _coreaudio.PROP_DEVICE_NAME)
                != name
            ):
                continue
            if not _coreaudio.has_input_streams(device_id):
                continue
            uid = _coreaudio.get_string_property(device_id, _coreaudio.PROP_DEVICE_UID)
            if (
                isinstance(uid, str)
                and uid
                and not uid.startswith(SELF_OWNED_AUDIO_UID_PREFIXES)
            ):
                return uid
    except Exception:
        log.warning(
            "Could not resolve CoreAudio UID for input device %r",
            name,
            exc_info=True,
        )
        return None
    log.warning("Could not resolve CoreAudio UID for input device %r", name)
    return None


@dataclass(frozen=True, slots=True)
class DeviceTopology:
    """Immutable snapshot of the live CoreAudio device set.

    ``count`` is the number of input-capable CoreAudio devices when the current
    PortAudio table can classify names, with a conservative all-device fallback
    if that secondary query fails. It is sourced independently of ``uids`` —
    never ``len(uids)`` — so a per-device UID-read failure (which falls back to
    a stable ``f"id:{device_id}"`` sentinel) can never desync the two. ``uids``
    is a ``frozenset`` so topology snapshots compare by value and are safe to
    stash on the app as a staleness baseline.
    """

    count: int
    uids: frozenset[str]


def _output_only_device_names() -> frozenset[str]:
    """Return names that have no input-capable PortAudio endpoint.

    CoreAudio's global device list includes output-only display endpoints. On
    this machine those endpoints can appear/disappear while a private process
    tap is rebuilt, even though the input topology is unchanged. PortAudio's
    already-cached table is sufficient to classify those names; any failure or
    unexpected table shape returns an empty set so the caller keeps the old
    conservative all-device behavior.
    """
    try:
        import sounddevice as sd

        entries = list(sd.query_devices())
    except Exception:
        return frozenset()

    has_input: dict[str, bool] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            continue
        has_input[name] = has_input.get(name, False) or bool(
            entry.get("max_input_channels", 0)
        )
    return frozenset(
        name for name, input_capable in has_input.items() if not input_capable
    )


def snapshot_device_topology() -> DeviceTopology | None:
    """Return the live CoreAudio device topology, or None on enumeration failure.

    Exactly ONE ``list_device_ids()`` call. Returns ``None`` ONLY when that
    enumeration raises (preserving the old ``snapshot_device_count`` contract of
    None-on-exception); an empty device list is a real, valid topology
    (``DeviceTopology(0, frozenset())``), NOT ``None``.

    Output-only names are excluded from both fields when PortAudio can classify
    them. Each remaining device's UID is resolved via
    ``get_string_property(id, PROP_DEVICE_UID)``; a per-device read that
    returns ``None`` or raises falls back to a stable ``f"id:{device_id}"``
    sentinel so the device is never silently dropped from the set — but
    ``count`` is NEVER derived from ``len(uids)``, the two are sourced
    independently.
    """
    try:
        from scarecrow import _coreaudio

        ids = _coreaudio.list_device_ids()
    except Exception:
        log.debug("CoreAudio enumeration failed; device baseline unset", exc_info=True)
        return None

    output_only_names = _output_only_device_names()
    filtered_ids = []
    for device_id in ids:
        try:
            name = _coreaudio.get_string_property(
                device_id, _coreaudio.PROP_DEVICE_NAME
            )
        except Exception:
            name = None
        if name not in output_only_names:
            filtered_ids.append(device_id)

    uids: set[str] = set()
    for device_id in filtered_ids:
        try:
            uid = _coreaudio.get_string_property(device_id, _coreaudio.PROP_DEVICE_UID)
        except Exception:
            uid = None
        uids.add(uid if uid else f"id:{device_id}")
    return DeviceTopology(count=len(filtered_ids), uids=frozenset(uids))


@dataclass(frozen=True, slots=True)
class DeviceBaseline:
    """One CoreAudio topology baseline: external count + self-excluded UIDs.

    app.py origin: ``_snapshot_device_topology`` assigned ``_ca_device_count``
    and ``_ca_device_uids`` directly. This names the pair so the computation
    can move while the app keeps owning the two attributes. A ``None`` return
    from ``snapshot_device_topology`` (not a ``DeviceBaseline`` with ``None``
    fields) is the enumeration-failure case, preserving the original
    reset-BOTH-baselines-to-None contract.
    """

    count: int
    uids: frozenset[str]


def self_excluded_uids(
    topo: DeviceTopology,
    self_uid: str | None,
    self_device_id: int | None = None,
) -> frozenset[str]:
    """Exclude all known Scarecrow virtual-device UIDs from *topo*.

    app.py origin: ``ScarecrowApp._self_excluded_uids`` (3474-3498), a
    classmethod whose only ``cls`` use was the prefix tuple now at module
    scope.

    The aggregate is deliberately re-minted on every refresh. Filtering
    only the currently installed UID leaves the replacement UID looking
    like an external hot-plug during the handover. The namespace filter
    covers current and legacy Scarecrow virtual devices, while
    *self_uid* and *self_device_id* keep duck-typed/test handles and the
    temporary ``id:<device_id>`` fallback safe.
    """
    fallback_uid = f"id:{self_device_id}" if self_device_id is not None else None
    return frozenset(
        uid
        for uid in topo.uids
        if uid != self_uid
        and uid != fallback_uid
        and not uid.startswith(SELF_OWNED_AUDIO_UID_PREFIXES)
    )


def external_device_count(
    topo: DeviceTopology,
    self_device_id: int | None = None,
) -> int:
    """Return the topology count after removing Scarecrow virtual devices.

    app.py origin: ``ScarecrowApp._external_device_count`` (3499-3515).
    """
    excluded = {
        uid for uid in topo.uids if uid.startswith(SELF_OWNED_AUDIO_UID_PREFIXES)
    }
    if self_device_id is not None:
        fallback_uid = f"id:{self_device_id}"
        if fallback_uid in topo.uids:
            excluded.add(fallback_uid)
    return max(0, topo.count - len(excluded))
