"""
The mic+tap aggregate handle lifecycle: device/index discovery, construction, teardown,
and the atexit safety net -- owns the module's one piece of mutable state
(_active_handle).
"""

from __future__ import annotations

import atexit
import contextlib
import uuid
from dataclasses import dataclass

from .constants import LOG, MIC_UID_DEFAULT, TARGET_BUFFER_FRAMES, TARGET_SAMPLE_RATE

# Module-level safety net: tracks the active handle so atexit can clean up
# even if a subcommand crashes before reaching its own try/finally.
_active_handle: MicTapHandle | None = None


@dataclass
class MicTapHandle:
    """Opaque handle for an active mic+tap aggregate and its underlying Process Tap."""

    tap_id: int
    tap_uuid: str
    aggregate_id: int
    aggregate_uid: str
    aggregate_name: str
    device_index: int
    mic_uid: str


# ---------------------------------------------------------------------------
# Aggregate construction / teardown
# ---------------------------------------------------------------------------


def _find_device_by_uid(uid: str) -> int | None:
    """Return the CoreAudio AudioObjectID whose device UID matches, or None.

    Used to fail fast with a clear message if `mic_uid` doesn't resolve to a
    real device, rather than letting AudioHardwareCreateAggregateDevice fail
    opaquely with the UID buried in a sub-dictionary.
    """
    from scarecrow._coreaudio import (
        PROP_DEVICE_UID,
        get_string_property,
        list_device_ids,
    )

    for device_id in list_device_ids():
        if get_string_property(device_id, PROP_DEVICE_UID) == uid:
            return device_id
    return None


def _find_sounddevice_index(name: str) -> int | None:
    """Find the sounddevice device index for our aggregate device, by exact name.

    Mirrors `scarecrow/audio_tap.py`'s `_find_sounddevice_index` pattern:
    scan sounddevice's cached device list first; if the aggregate isn't
    there (created after PortAudio's list was cached), force a full
    PortAudio re-init and scan again.
    """
    import sounddevice as sd

    def _scan() -> int | None:
        for i, dev in enumerate(sd.query_devices()):
            if dev.get("max_input_channels", 0) > 0 and dev.get("name", "") == name:
                return i
        return None

    idx = _scan()
    if idx is not None:
        return idx

    LOG.debug("Device %r not in PortAudio cache, forcing re-init", name)
    try:
        sd._terminate()
        sd._initialize()
    except Exception:
        LOG.debug("PortAudio re-init failed", exc_info=True)
        return None

    return _scan()


def build_mic_tap_aggregate(mic_uid: str = MIC_UID_DEFAULT) -> MicTapHandle:
    """Create a private CoreAudio aggregate combining the mic and a system-audio Process Tap.

    The mic sub-device is the clock master (`kAudioAggregateDeviceMainSubDeviceKey`);
    the tap is drift-compensated (`kAudioSubTapDriftCompensationKey=1`), so
    the aggregate follows the mic's clock and CoreAudio itself keeps the tap
    locked to it -- eliminating the independent-clock-domain drift that
    Stage C / Step 1 measured between the mic's PortAudio path and the tap's
    separate CoreAudio path (~-1020ppm, `aec3_ceiling.py` / RESULTS.md).

    Mirrors the Process Tap creation in `scarecrow/audio_tap.py`'s
    `create_system_tap` exactly (same PyObjC calls, same global-stereo-mix
    tap description) -- only the aggregate description differs (adds the
    mic as a sub-device + clock master; `audio_tap.py`'s own aggregate is
    deliberately tap-only, see its comment at lines ~186-188 on why an
    *output* sub-device broke the delivered rate).

    Args:
        mic_uid: CoreAudio device UID of the microphone to use as both a
            sub-device and the clock master. Defaults to the built-in mic's
            verified UID.

    Returns:
        A `MicTapHandle` describing the created tap, aggregate, and the
        sounddevice index it's visible under.

    Raises:
        RuntimeError: if `mic_uid` doesn't resolve to a real device, the
            Process Tap can't be created (e.g. missing System Audio
            Recording permission), the aggregate device can't be created,
            or the aggregate never becomes visible to sounddevice. The
            message includes the CoreAudio status code where one is
            available.
    """
    global _active_handle

    import CoreAudio

    from scarecrow._coreaudio import (
        cfarray,
        cfarray_append,
        cfdict,
        cfdict_set,
        cfnum,
        cfstr,
        create_aggregate_device,
        destroy_aggregate_device,
        set_device_buffer_size,
        set_device_sample_rate,
    )

    mic_device_id = _find_device_by_uid(mic_uid)
    if mic_device_id is None:
        raise RuntimeError(f"mic device with uid {mic_uid!r} not found on this system")
    LOG.info("mic sub-device found: id=%d uid=%s", mic_device_id, mic_uid)

    # 1. Process Tap (global stereo mix) -- mirrors audio_tap.py exactly.
    tap_desc = (
        CoreAudio.CATapDescription.alloc().initStereoGlobalTapButExcludeProcesses_([])
    )
    tap_uuid = str(tap_desc.UUID())
    status, tap_id = CoreAudio.AudioHardwareCreateProcessTap(tap_desc, None)
    if status != 0:
        raise RuntimeError(
            f"AudioHardwareCreateProcessTap failed (status {status}) -- check "
            "System Audio Recording permission in Privacy & Security"
        )
    LOG.info("Process Tap created (id=%d, uuid=%s)", tap_id, tap_uuid)

    # 2. Aggregate description: mic sub-device (clock master) + drift-
    #    compensated tap. Unique uid/name per run so sounddevice can
    #    disambiguate (matches audio_tap.py's own uid_suffix rationale).
    suffix = uuid.uuid4().hex[:8]
    agg_uid = f"com.scarecrow.mictap-{suffix}"
    agg_name = f"Scarecrow MicTap {suffix}"

    mic_subdevice_entry = cfdict()
    cfdict_set(mic_subdevice_entry, "uid", cfstr(mic_uid))  # kAudioSubDeviceUIDKey
    subdevice_list = cfarray()
    cfarray_append(subdevice_list, mic_subdevice_entry)

    tap_entry = cfdict()
    cfdict_set(tap_entry, "uid", cfstr(tap_uuid))  # kAudioSubTapUIDKey
    cfdict_set(tap_entry, "drift", cfnum(1))  # kAudioSubTapDriftCompensationKey
    tap_list = cfarray()
    cfarray_append(tap_list, tap_entry)

    desc = cfdict()
    cfdict_set(desc, "uid", cfstr(agg_uid))
    cfdict_set(desc, "name", cfstr(agg_name))
    cfdict_set(desc, "private", cfnum(1))
    cfdict_set(desc, "subdevices", subdevice_list)
    cfdict_set(desc, "master", cfstr(mic_uid))  # kAudioAggregateDeviceMainSubDeviceKey
    cfdict_set(desc, "taps", tap_list)
    cfdict_set(desc, "tapautostart", cfnum(1))  # kAudioAggregateDeviceTapAutoStartKey

    aggregate_id = create_aggregate_device(desc)
    if aggregate_id is None:
        CoreAudio.AudioHardwareDestroyProcessTap(tap_id)
        raise RuntimeError(
            "AudioHardwareCreateAggregateDevice failed -- see the WARNING log line "
            "above (from scarecrow._coreaudio.create_aggregate_device) for the "
            "CoreAudio OSStatus code"
        )
    LOG.info("Aggregate device created (id=%d, name=%s)", aggregate_id, agg_name)

    # Configure sample rate + buffer size BEFORE sounddevice/PortAudio opens
    # it -- audio_tap.py notes this matters to avoid a wrong delivered rate.
    set_device_sample_rate(aggregate_id, TARGET_SAMPLE_RATE)
    set_device_buffer_size(aggregate_id, TARGET_BUFFER_FRAMES)

    # 3. Find the aggregate in sounddevice.
    device_index = _find_sounddevice_index(agg_name)
    if device_index is None:
        destroy_aggregate_device(aggregate_id)
        CoreAudio.AudioHardwareDestroyProcessTap(tap_id)
        raise RuntimeError(
            f"aggregate device {agg_name!r} (id={aggregate_id}) was created but "
            "never became visible to sounddevice, even after a PortAudio re-init"
        )
    LOG.info("Aggregate visible as sounddevice index %d", device_index)

    handle = MicTapHandle(
        tap_id=tap_id,
        tap_uuid=tap_uuid,
        aggregate_id=aggregate_id,
        aggregate_uid=agg_uid,
        aggregate_name=agg_name,
        device_index=device_index,
        mic_uid=mic_uid,
    )
    _active_handle = handle
    atexit.register(_atexit_cleanup)
    return handle


def destroy_mic_tap_aggregate(handle: MicTapHandle) -> None:
    """Tear down the aggregate device and its Process Tap.

    Always call from a `try`/`finally` -- aggregates and taps persist in
    CoreAudio until explicitly destroyed; a leak requires a reboot to clear.
    Destroys the aggregate before the tap (same order as `audio_tap.py`'s
    `destroy_system_tap`).

    Args:
        handle: the handle returned by `build_mic_tap_aggregate`.
    """
    global _active_handle

    import CoreAudio

    from scarecrow._coreaudio import destroy_aggregate_device

    destroy_aggregate_device(handle.aggregate_id)
    CoreAudio.AudioHardwareDestroyProcessTap(handle.tap_id)
    LOG.info(
        "Destroyed aggregate (id=%d) and Process Tap (id=%d)",
        handle.aggregate_id,
        handle.tap_id,
    )

    if _active_handle is handle:
        _active_handle = None


def _atexit_cleanup() -> None:
    """Safety net: destroy the active aggregate/tap on process exit."""
    if _active_handle is not None:
        with contextlib.suppress(Exception):
            destroy_mic_tap_aggregate(_active_handle)
