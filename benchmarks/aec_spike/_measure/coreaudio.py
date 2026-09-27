"""
Read-only CoreAudio VolumeScalar probe (CR-10 de-confounding): ctypes struct/FourCC
constants, the lazily-cached CoreAudio handle, default input device lookup, and the
public read_input_volume_scalar().
"""

from __future__ import annotations

import ctypes
import ctypes.util

from .constants import LOG


# ---------------------------------------------------------------------------
# CoreAudio: read-only VolumeScalar probe (CR-10 de-confounding)
#
# Mirrors scarecrow/_coreaudio.py's ctypes pattern (AudioObjectPropertyAddress
# struct, AudioObjectGetPropertyData signature, FourCC-via-int.from_bytes
# constants -- see get_default_output_device there) but is self-contained
# here rather than imported: this spike does not import from `scarecrow`
# except for the one deliberate exception (Transcriber, in the bleed
# subcommand -- see _build_transcriber). READ ONLY: never calls
# AudioObjectSetPropertyData.
# ---------------------------------------------------------------------------
class _AudioObjectPropertyAddress(ctypes.Structure):
    _fields_ = [
        ("mSelector", ctypes.c_uint32),
        ("mScope", ctypes.c_uint32),
        ("mElement", ctypes.c_uint32),
    ]


_SYSTEM_OBJECT = 1
_PROP_DEFAULT_INPUT = int.from_bytes(
    b"dIn ", "big"
)  # kAudioHardwarePropertyDefaultInputDevice
_PROP_VOLUME_SCALAR = int.from_bytes(b"volm", "big")  # kAudioDevicePropertyVolumeScalar
_SCOPE_GLOBAL = int.from_bytes(b"glob", "big")  # kAudioObjectPropertyScopeGlobal
_SCOPE_INPUT = int.from_bytes(b"inpt", "big")  # kAudioObjectPropertyScopeInput
_ELEMENT_MAIN = 0  # kAudioObjectPropertyElementMain

_CA_HANDLE: ctypes.CDLL | None = None
_VOLUME_UNAVAILABLE_LOGGED = False


def _get_coreaudio() -> ctypes.CDLL:
    """Lazily load + configure the CoreAudio ctypes handle (first real call only)."""
    global _CA_HANDLE
    if _CA_HANDLE is None:
        lib = ctypes.util.find_library("CoreAudio")
        if lib is None:
            raise RuntimeError("CoreAudio library not found (not macOS?)")
        ca = ctypes.cdll.LoadLibrary(lib)
        ca.AudioObjectGetPropertyData.argtypes = [
            ctypes.c_uint32,
            ctypes.POINTER(_AudioObjectPropertyAddress),
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.c_void_p,
        ]
        ca.AudioObjectGetPropertyData.restype = ctypes.c_int32
        _CA_HANDLE = ca
    return _CA_HANDLE


def _get_default_input_device_id(ca: ctypes.CDLL) -> int | None:
    prop = _AudioObjectPropertyAddress(
        _PROP_DEFAULT_INPUT, _SCOPE_GLOBAL, _ELEMENT_MAIN
    )
    size = ctypes.c_uint32(4)
    dev_id = ctypes.c_uint32(0)
    status = ca.AudioObjectGetPropertyData(
        _SYSTEM_OBJECT,
        ctypes.byref(prop),
        0,
        None,
        ctypes.byref(size),
        ctypes.byref(dev_id),
    )
    if status != 0 or dev_id.value == 0:
        return None
    return dev_id.value


def read_input_volume_scalar() -> float | None:
    """Read the default input device's kAudioDevicePropertyVolumeScalar (input scope).

    Read-only (CR-10 de-confounding probe; never sets device gain). Tries
    the master element first, then channel 1 -- many devices (especially
    VPIO's own private aggregate) only implement volume per-channel, not on
    the master element, and some implement neither. Degrades gracefully on
    any failure: logs "VolumeScalar unavailable" once, then returns None on
    every subsequent call without raising or spamming the log. Never crashes
    the run.
    """
    global _VOLUME_UNAVAILABLE_LOGGED
    try:
        ca = _get_coreaudio()
        dev_id = _get_default_input_device_id(ca)
        if dev_id is None:
            raise RuntimeError("no default input device")
        for element in (_ELEMENT_MAIN, 1):
            prop = _AudioObjectPropertyAddress(
                _PROP_VOLUME_SCALAR, _SCOPE_INPUT, element
            )
            size = ctypes.c_uint32(4)
            value = ctypes.c_float(0.0)
            status = ca.AudioObjectGetPropertyData(
                dev_id,
                ctypes.byref(prop),
                0,
                None,
                ctypes.byref(size),
                ctypes.byref(value),
            )
            if status == 0:
                return float(value.value)
        raise RuntimeError(
            f"kAudioDevicePropertyVolumeScalar not readable on device {dev_id} "
            "(tried master element + channel 1)"
        )
    except Exception as exc:
        if not _VOLUME_UNAVAILABLE_LOGGED:
            LOG.warning(
                "VolumeScalar unavailable (%s) -- CR-10 de-confounding degraded "
                "for this run (treated as 'unavailable', not '0.0')",
                exc,
            )
            _VOLUME_UNAVAILABLE_LOGGED = True
        else:
            LOG.debug("VolumeScalar read failed: %s", exc)
        return None
