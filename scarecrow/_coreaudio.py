"""Low-level CoreAudio / CoreFoundation helpers via ctypes.

Shared by audio_tap.py (Process Tap lifecycle) and any future CoreAudio
callers.  All functions here are C-level CoreAudio — no ObjC runtime.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import logging
import math
import sys
from collections.abc import Iterator

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Library handles
# ---------------------------------------------------------------------------

_ca = ctypes.cdll.LoadLibrary(ctypes.util.find_library("CoreAudio"))
_cf = ctypes.cdll.LoadLibrary(ctypes.util.find_library("CoreFoundation"))

# ---------------------------------------------------------------------------
# CoreAudio constants
# ---------------------------------------------------------------------------

SYSTEM_OBJECT: int = 1
PROP_DEVICES: int = int.from_bytes(b"dev#", "big")
SCOPE_GLOBAL: int = int.from_bytes(b"glob", "big")
SCOPE_INPUT: int = int.from_bytes(b"inpt", "big")
ELEMENT_MAIN: int = 0
PROP_DEVICE_UID: int = int.from_bytes(b"uid ", "big")
PROP_DEVICE_NAME: int = int.from_bytes(b"lnam", "big")
PROP_STREAMS: int = int.from_bytes(b"stm#", "big")
PROP_STREAM_CONFIGURATION: int = int.from_bytes(b"slay", "big")
PROP_NOMINAL_SAMPLE_RATE: int = int.from_bytes(b"nsrt", "big")
PROP_BUFFER_FRAME_SIZE: int = int.from_bytes(b"fsiz", "big")
PROP_TAP_FORMAT: int = int.from_bytes(b"tfmt", "big")
PROP_TAP_DESCRIPTION: int = int.from_bytes(b"tdsc", "big")
PROP_DEVICE_TRANSPORT_TYPE: int = int.from_bytes(b"tran", "big")
TRANSPORT_BLUETOOTH: int = int.from_bytes(b"blue", "big")
TRANSPORT_BLUETOOTH_LE: int = int.from_bytes(b"blea", "big")

# Audio process properties
PROP_PROCESS_OBJECT_LIST: int = int.from_bytes(
    b"prs#", "big"
)  # kAudioHardwarePropertyProcessObjectList (verified against AudioHardware.h)
PROP_TRANSLATE_PID_TO_PROCESS: int = int.from_bytes(
    b"id2p", "big"
)  # kAudioHardwarePropertyTranslatePIDToProcessObject
PROP_PROCESS_PID: int = int.from_bytes(b"ppid", "big")  # kAudioProcessPropertyPID
PROP_PROCESS_BUNDLE_ID: int = int.from_bytes(
    b"pbid", "big"
)  # kAudioProcessPropertyBundleID
PROP_PROCESS_IS_RUNNING_OUTPUT: int = int.from_bytes(
    b"piro", "big"
)  # kAudioProcessPropertyIsRunningOutput

# CoreFoundation constants
CF_UTF8: int = 0x08000100
CF_INT32_TYPE: int = 9
CF_ALLOC = None

# ---------------------------------------------------------------------------
# Structs
# ---------------------------------------------------------------------------


class AudioObjectPropertyAddress(ctypes.Structure):
    _fields_ = [
        ("mSelector", ctypes.c_uint32),
        ("mScope", ctypes.c_uint32),
        ("mElement", ctypes.c_uint32),
    ]


# ---------------------------------------------------------------------------
# CF function signatures
# ---------------------------------------------------------------------------

_cf.CFStringCreateWithCString.argtypes = [
    ctypes.c_void_p,
    ctypes.c_char_p,
    ctypes.c_uint32,
]
_cf.CFStringCreateWithCString.restype = ctypes.c_void_p
_cf.CFStringGetCString.argtypes = [
    ctypes.c_void_p,
    ctypes.c_char_p,
    ctypes.c_long,
    ctypes.c_uint32,
]
_cf.CFStringGetCString.restype = ctypes.c_bool
_cf.CFStringGetLength.argtypes = [ctypes.c_void_p]
_cf.CFStringGetLength.restype = ctypes.c_long
_cf.CFDictionaryCreateMutable.argtypes = [
    ctypes.c_void_p,
    ctypes.c_long,
    ctypes.c_void_p,
    ctypes.c_void_p,
]
_cf.CFDictionaryCreateMutable.restype = ctypes.c_void_p
_cf.CFDictionarySetValue.argtypes = [
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.c_void_p,
]
_cf.CFArrayCreateMutable.argtypes = [
    ctypes.c_void_p,
    ctypes.c_long,
    ctypes.c_void_p,
]
_cf.CFArrayCreateMutable.restype = ctypes.c_void_p
_cf.CFArrayAppendValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
_cf.CFNumberCreate.argtypes = [ctypes.c_void_p, ctypes.c_long, ctypes.c_void_p]
_cf.CFNumberCreate.restype = ctypes.c_void_p
_cf.CFRelease.argtypes = [ctypes.c_void_p]

# ---------------------------------------------------------------------------
# CA function signatures
# ---------------------------------------------------------------------------

_ca.AudioObjectGetPropertyDataSize.argtypes = [
    ctypes.c_uint32,
    ctypes.POINTER(AudioObjectPropertyAddress),
    ctypes.c_uint32,
    ctypes.c_void_p,
    ctypes.POINTER(ctypes.c_uint32),
]
_ca.AudioObjectGetPropertyDataSize.restype = ctypes.c_int32
_ca.AudioObjectGetPropertyData.argtypes = [
    ctypes.c_uint32,
    ctypes.POINTER(AudioObjectPropertyAddress),
    ctypes.c_uint32,
    ctypes.c_void_p,
    ctypes.POINTER(ctypes.c_uint32),
    ctypes.c_void_p,
]
_ca.AudioObjectGetPropertyData.restype = ctypes.c_int32
_ca.AudioObjectSetPropertyData.argtypes = [
    ctypes.c_uint32,
    ctypes.POINTER(AudioObjectPropertyAddress),
    ctypes.c_uint32,
    ctypes.c_void_p,
    ctypes.c_uint32,
    ctypes.c_void_p,
]
_ca.AudioObjectSetPropertyData.restype = ctypes.c_int32
_ca.AudioHardwareCreateAggregateDevice.argtypes = [
    ctypes.c_void_p,
    ctypes.POINTER(ctypes.c_uint32),
]
_ca.AudioHardwareCreateAggregateDevice.restype = ctypes.c_int32
_ca.AudioHardwareDestroyAggregateDevice.argtypes = [ctypes.c_uint32]
_ca.AudioHardwareDestroyAggregateDevice.restype = ctypes.c_int32

# ---------------------------------------------------------------------------
# CF callback struct pointers
# ---------------------------------------------------------------------------

CF_ARRAY_CBS = ctypes.c_void_p.in_dll(_cf, "kCFTypeArrayCallBacks")
CF_DICT_KEY_CBS = ctypes.c_void_p.in_dll(_cf, "kCFTypeDictionaryKeyCallBacks")
CF_DICT_VAL_CBS = ctypes.c_void_p.in_dll(_cf, "kCFTypeDictionaryValueCallBacks")

# ---------------------------------------------------------------------------
# CF helpers
# ---------------------------------------------------------------------------


def cfstr(s: str) -> ctypes.c_void_p:
    """Create a CFString from a Python string."""
    return _cf.CFStringCreateWithCString(CF_ALLOC, s.encode("utf-8"), CF_UTF8)


def cfnum(n: int) -> ctypes.c_void_p:
    """Create a CFNumber (Int32) from a Python int."""
    val = ctypes.c_int32(n)
    return _cf.CFNumberCreate(CF_ALLOC, CF_INT32_TYPE, ctypes.byref(val))


def cfdict() -> ctypes.c_void_p:
    """Create an empty mutable CFDictionary."""
    return _cf.CFDictionaryCreateMutable(
        CF_ALLOC,
        0,
        CF_DICT_KEY_CBS,
        CF_DICT_VAL_CBS,
    )


def cfarray() -> ctypes.c_void_p:
    """Create an empty mutable CFArray."""
    return _cf.CFArrayCreateMutable(CF_ALLOC, 0, CF_ARRAY_CBS)


def cfdict_set(d: ctypes.c_void_p, key: str, value: ctypes.c_void_p) -> None:
    """Set a CFString key in a mutable CFDictionary.

    The key CFString leaks (not released) — this matches how CoreAudio's
    own aggregate creation APIs are typically called via ctypes.  The leak
    is negligible since tap setup is a one-time operation.
    """
    k = cfstr(key)
    _cf.CFDictionarySetValue(d, k, value)


def cfarray_append(a: ctypes.c_void_p, value: ctypes.c_void_p) -> None:
    """Append a value to a mutable CFArray."""
    _cf.CFArrayAppendValue(a, value)


def cfrelease(obj: ctypes.c_void_p) -> None:
    """Release a CoreFoundation object."""
    if obj:
        _cf.CFRelease(obj)


# ---------------------------------------------------------------------------
# CoreAudio property helpers
# ---------------------------------------------------------------------------


def get_string_property(device_id: int, selector: int) -> str | None:
    """Read a CFString property from an AudioObject."""
    prop = AudioObjectPropertyAddress(selector, SCOPE_GLOBAL, ELEMENT_MAIN)
    size = ctypes.c_uint32(0)
    if (
        _ca.AudioObjectGetPropertyDataSize(
            device_id, ctypes.byref(prop), 0, None, ctypes.byref(size)
        )
        != 0
    ):
        return None
    cfstr_val = ctypes.c_void_p()
    if (
        _ca.AudioObjectGetPropertyData(
            device_id,
            ctypes.byref(prop),
            0,
            None,
            ctypes.byref(size),
            ctypes.byref(cfstr_val),
        )
        != 0
    ):
        return None
    # The property getter returns a +1 CFString (Copy rule). Topology polls
    # read names and UIDs every few hundred ms, so an unreleased string here
    # leaks continuously for the whole recording.
    try:
        buf = ctypes.create_string_buffer(256)
        if _cf.CFStringGetCString(cfstr_val, buf, 256, CF_UTF8):
            return buf.value.decode("utf-8")
        return None
    finally:
        cfrelease(cfstr_val)


def get_uint32_property(device_id: int, selector: int) -> int | None:
    """Read a UInt32 property from an AudioObject."""
    prop = AudioObjectPropertyAddress(selector, SCOPE_GLOBAL, ELEMENT_MAIN)
    size = ctypes.c_uint32(4)
    value = ctypes.c_uint32(0)
    if (
        _ca.AudioObjectGetPropertyData(
            device_id,
            ctypes.byref(prop),
            0,
            None,
            ctypes.byref(size),
            ctypes.byref(value),
        )
        != 0
    ):
        return None
    return value.value


def has_input_streams(device_id: int) -> bool:
    """Return True when a device exposes at least one input stream."""
    prop = AudioObjectPropertyAddress(PROP_STREAMS, SCOPE_INPUT, ELEMENT_MAIN)
    size = ctypes.c_uint32(0)
    status = _ca.AudioObjectGetPropertyDataSize(
        device_id, ctypes.byref(prop), 0, None, ctypes.byref(size)
    )
    return status == 0 and size.value > 0


def input_channel_count(device_id: int) -> int | None:
    """Total input channels the device exposes now, or None on a failed read.

    Reads ``kAudioDevicePropertyStreamConfiguration`` (an AudioBufferList), so
    a live layout change (macOS voice processing switching the built-in mic to
    its raw array) shows up without reopening any stream.
    """
    prop = AudioObjectPropertyAddress(PROP_STREAM_CONFIGURATION, SCOPE_INPUT, 0)
    size = ctypes.c_uint32(0)
    if _ca.AudioObjectGetPropertyDataSize(
        device_id, ctypes.byref(prop), 0, None, ctypes.byref(size)
    ):
        return None
    if size.value < 4:
        return None
    buf = (ctypes.c_ubyte * size.value)()
    if _ca.AudioObjectGetPropertyData(
        device_id, ctypes.byref(prop), 0, None, ctypes.byref(size), buf
    ):
        return None
    # AudioBufferList: UInt32 mNumberBuffers, then AudioBuffer entries
    # {UInt32 mNumberChannels, UInt32 mDataByteSize, void *mData} at offset 8.
    count = ctypes.c_uint32.from_buffer(buf, 0).value
    entry = 8 + ctypes.sizeof(ctypes.c_void_p)
    if 8 + count * entry > size.value:
        return None
    return sum(
        ctypes.c_uint32.from_buffer(buf, 8 + index * entry).value
        for index in range(count)
    )


# ---------------------------------------------------------------------------
# Device enumeration
# ---------------------------------------------------------------------------


def list_device_ids() -> list[int]:
    """Return all AudioObjectIDs for audio devices on the system.

    Raises:
        OSError: CoreAudio refused the query. An empty list always means the
            system reported no devices, never a failed read.
    """
    prop = AudioObjectPropertyAddress(PROP_DEVICES, SCOPE_GLOBAL, ELEMENT_MAIN)
    size = ctypes.c_uint32(0)
    status = _ca.AudioObjectGetPropertyDataSize(
        SYSTEM_OBJECT, ctypes.byref(prop), 0, None, ctypes.byref(size)
    )
    if status != 0:
        raise OSError(f"CoreAudio device-list size query failed (status {status})")
    n = size.value // 4
    devs = (ctypes.c_uint32 * n)()
    status = _ca.AudioObjectGetPropertyData(
        SYSTEM_OBJECT, ctypes.byref(prop), 0, None, ctypes.byref(size), devs
    )
    if status != 0:
        raise OSError(f"CoreAudio device-list query failed (status {status})")
    return list(devs)


def devices_with_string_property(selector: int, value: str) -> Iterator[int]:
    """Yield device IDs whose string property *selector* equals *value*."""
    for device_id in list_device_ids():
        if get_string_property(device_id, selector) == value:
            yield device_id


def mic_is_bluetooth(mic_uid: str | None) -> bool:
    """Return True only if the microphone uses a Bluetooth transport.

    Reads the device transport type (``tran``) through ``get_uint32_property``
    and returns True only for Bluetooth (``blue``) or Bluetooth LE (``blea``).
    Unknown device or unreadable value returns False.
    """
    if not mic_uid:
        return False
    try:
        device_id = next(devices_with_string_property(PROP_DEVICE_UID, mic_uid), None)
        if device_id is None:
            return False
        transport = get_uint32_property(device_id, PROP_DEVICE_TRANSPORT_TYPE)
        return transport in (TRANSPORT_BLUETOOTH, TRANSPORT_BLUETOOTH_LE)
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Aggregate device creation / destruction
# ---------------------------------------------------------------------------


def create_aggregate_device(desc: ctypes.c_void_p) -> int | None:
    """Create an aggregate device from a CFDictionary description.

    Returns the AudioObjectID on success, or None on failure.
    """
    dev_id = ctypes.c_uint32(0)
    status = _ca.AudioHardwareCreateAggregateDevice(desc, ctypes.byref(dev_id))
    if status != 0:
        log.warning("AudioHardwareCreateAggregateDevice failed: %d", status)
        return None
    return dev_id.value


def get_device_sample_rate(device_id: int) -> float | None:
    """Read a device's nominal clock rate, rejecting missing or invalid values."""
    prop = AudioObjectPropertyAddress(
        PROP_NOMINAL_SAMPLE_RATE, SCOPE_GLOBAL, ELEMENT_MAIN
    )
    value = ctypes.c_double()
    size = ctypes.c_uint32(ctypes.sizeof(value))
    status = _ca.AudioObjectGetPropertyData(
        device_id, ctypes.byref(prop), 0, None, ctypes.byref(size), ctypes.byref(value)
    )
    if status != 0 or size.value != ctypes.sizeof(value):
        return None
    return value.value if math.isfinite(value.value) and value.value > 0 else None


def set_device_sample_rate(device_id: int, rate: float) -> bool:
    """Set the nominal sample rate on a CoreAudio device. Returns True on success."""
    prop = AudioObjectPropertyAddress(
        PROP_NOMINAL_SAMPLE_RATE, SCOPE_GLOBAL, ELEMENT_MAIN
    )
    val = ctypes.c_double(rate)
    status = _ca.AudioObjectSetPropertyData(
        device_id, ctypes.byref(prop), 0, None, ctypes.sizeof(val), ctypes.byref(val)
    )
    if status != 0:
        log.warning(
            "Failed to set sample rate to %g on device %d: %d", rate, device_id, status
        )
        return False
    return True


def set_device_buffer_size(device_id: int, frames: int) -> bool:
    """Set the buffer frame size on a CoreAudio device. Returns True on success."""
    prop = AudioObjectPropertyAddress(
        PROP_BUFFER_FRAME_SIZE, SCOPE_GLOBAL, ELEMENT_MAIN
    )
    val = ctypes.c_uint32(frames)
    status = _ca.AudioObjectSetPropertyData(
        device_id, ctypes.byref(prop), 0, None, ctypes.sizeof(val), ctypes.byref(val)
    )
    if status != 0:
        log.warning(
            "Failed to set buffer size to %d on device %d: %d",
            frames,
            device_id,
            status,
        )
        return False
    return True


def get_tap_format(tap_id: int) -> tuple[float, int] | None:
    """Read the AudioStreamBasicDescription from a Process Tap.

    Returns ``(sample_rate, channels)`` or ``None`` on failure.
    """
    import struct

    prop = AudioObjectPropertyAddress(PROP_TAP_FORMAT, SCOPE_GLOBAL, ELEMENT_MAIN)
    size = ctypes.c_uint32(0)
    if (
        _ca.AudioObjectGetPropertyDataSize(
            tap_id, ctypes.byref(prop), 0, None, ctypes.byref(size)
        )
        != 0
        or size.value < 40
    ):
        return None
    buf = (ctypes.c_char * size.value)()
    if (
        _ca.AudioObjectGetPropertyData(
            tap_id, ctypes.byref(prop), 0, None, ctypes.byref(size), buf
        )
        != 0
    ):
        return None
    raw = bytes(buf)
    sr = struct.unpack_from("<d", raw, 0)[0]
    ch = struct.unpack_from("<I", raw, 28)[0]
    return sr, ch


def destroy_aggregate_device(device_id: int) -> bool:
    """Destroy a previously-created aggregate device. Returns True on success."""
    status = _ca.AudioHardwareDestroyAggregateDevice(device_id)
    if status != 0:
        log.warning("AudioHardwareDestroyAggregateDevice failed: %d", status)
        return False
    return True


# ---------------------------------------------------------------------------
# Audio process enumeration
# ---------------------------------------------------------------------------


def get_audio_process_list(*, require_complete: bool = False) -> list[int]:
    """Return audio-process AudioObjectIDs; strict reads reject partial/capped lists."""
    from scarecrow.audio_app_inventory import process_object_list

    return process_object_list(sys.modules[__name__], require_complete=require_complete)


def get_audio_process_pid(object_id: int) -> int | None:
    """Return the PID for an audio process AudioObject, or None on failure."""
    return get_uint32_property(object_id, PROP_PROCESS_PID)


def get_audio_process_bundle_id(object_id: int) -> str | None:
    """Return the bundle ID for an audio process AudioObject, or None on failure."""
    return get_string_property(object_id, PROP_PROCESS_BUNDLE_ID)


def get_audio_process_is_running_output(object_id: int) -> bool:
    """Return True when the audio process has active output IO registered."""
    return bool(get_uint32_property(object_id, PROP_PROCESS_IS_RUNNING_OUTPUT))


def translate_pid_to_audio_object(pid: int) -> int | None:
    """Return the AudioObjectID for a PID, or None on failure/not found."""
    from scarecrow.audio_app_inventory import translate_process_pid

    return translate_process_pid(sys.modules[__name__], pid)


def get_tap_description_pointer(tap_id: int) -> int:
    """Read tdsc using the shared property-only binding seam."""
    from scarecrow.tap_routing_binding import read_existing_description_pointer

    return read_existing_description_pointer(_ca, AudioObjectPropertyAddress, tap_id)


def set_tap_description_pointer(tap_id: int, pointer_value: int) -> None:
    """Set tdsc without creating or destroying a tap."""
    from scarecrow.tap_routing_binding import set_existing_description_pointer

    set_existing_description_pointer(
        _ca, AudioObjectPropertyAddress, tap_id, pointer_value
    )


def get_audio_process_bundle_identity(object_id: int) -> str | None:
    """Read identity strictly; successful NULL/empty is unattributed, not failure.

    HAL CF-valued property getters transfer a retained reference to the caller.
    Release it after decoding, including failed string conversion.
    """
    prop = AudioObjectPropertyAddress(
        PROP_PROCESS_BUNDLE_ID, SCOPE_GLOBAL, ELEMENT_MAIN
    )
    size = ctypes.c_uint32(ctypes.sizeof(ctypes.c_void_p))
    value = ctypes.c_void_p()
    status = _ca.AudioObjectGetPropertyData(
        object_id, ctypes.byref(prop), 0, None, ctypes.byref(size), ctypes.byref(value)
    )
    try:
        if status or size.value != ctypes.sizeof(value):
            raise RuntimeError("process identity unavailable")
        if not value.value:
            return None
        # Oversized identities are observed but unsupported, not a HAL read
        # failure. The cache maps this empty sentinel to a diagnostic row.
        if _cf.CFStringGetLength(value) > 255:
            return ""
        buffer = ctypes.create_string_buffer(1024)
        if not _cf.CFStringGetCString(value, buffer, len(buffer), CF_UTF8):
            raise RuntimeError("process identity conversion unavailable")
        return buffer.value.decode("utf-8") or None
    finally:
        cfrelease(value)
