"""macOS Process Tap — capture system audio without BlackHole.

Uses the CoreAudio Process Tap API (macOS 14.2+) to capture the system
audio mix.  The tap is wrapped in a private aggregate device that
sounddevice can open as a normal input.

Requires **System Audio Recording** permission (Privacy & Security).
Without it, ``AudioHardwareCreateProcessTap`` succeeds but the stream
delivers silence.  The caller should detect this and warn the user.

Public API
----------
- ``create_mic_tap_aggregate(mic_uid) -> MicTapHandle | None``
- ``destroy_mic_tap_aggregate(handle: MicTapHandle) -> None``
"""

from __future__ import annotations

import atexit
import logging
import math
import platform
import uuid
from dataclasses import dataclass

from scarecrow.audio_tap_allocation import (
    PartialTapAllocation,
    close_failed_allocation,
)

log = logging.getLogger(__name__)

# Minimum macOS version for Process Tap API
_MIN_MACOS = (14, 2)


def _check_macos_version() -> bool:
    """Return True if the running macOS version supports Process Tap."""
    ver = platform.mac_ver()[0]
    if not ver:
        return False
    parts = ver.split(".")
    try:
        major = int(parts[0])
        minor = int(parts[1]) if len(parts) > 1 else 0
    except (ValueError, IndexError):
        return False
    return (major, minor) >= _MIN_MACOS


def _find_sounddevice_index(aggregate_id: int, name: str) -> int | None:
    """Find the sounddevice device index for our aggregate device.

    Matches by name since PortAudio doesn't expose AudioObjectIDs.
    If the device isn't in PortAudio's cached list (because it was created
    after sounddevice was first imported), force a PortAudio re-init.
    """
    import sounddevice as sd

    from scarecrow.devices.identity import find_input_index_by_name

    def _scan() -> int | None:
        return find_input_index_by_name(sd, name)

    idx = _scan()
    if idx is not None:
        return idx

    # Device not found — PortAudio cached its device list before the
    # aggregate was created.  Force a full re-init to pick up the new device.
    # NOTE: this re-init silently kills any other open sounddevice.InputStream
    # in the process; re-verify with scripts/repro_portaudio_reinit_kills_streams.py.
    log.debug("Device '%s' not in PortAudio cache, forcing re-init", name)
    try:
        sd._terminate()
        sd._initialize()
    except Exception:
        log.debug("PortAudio re-init failed", exc_info=True)
        return None

    return _scan()


# ---------------------------------------------------------------------------
# Mic + Process Tap aggregate (signal-level AEC — Stage C)
# ---------------------------------------------------------------------------

# Module-level safety net: tracks the active mic+tap handle so atexit can
# clean up even if the caller never reaches its own teardown path.
_active_mic_tap_handle: MicTapHandle | None = None


@dataclass
class MicTapHandle:
    """Opaque handle for an active mic+tap aggregate device and its Process Tap.

    The aggregate combines a microphone (near-end, clock master) and a
    global system-audio Process Tap (far-end reference, drift-compensated)
    in one private CoreAudio aggregate device, so a single
    ``sounddevice.InputStream`` opened on it delivers mic and tap
    frame-locked — no independent-clock-domain drift between them.
    """

    tap_id: int
    tap_uuid: str
    aggregate_id: int
    aggregate_uid: str
    aggregate_name: str
    device_index: int
    mic_uid: str
    mic_channels: int
    tap_channels: int
    # Aggregate sample rate configured before the device is exposed to
    # sounddevice. Defaulted for older direct/test constructions; factory-
    # created handles always carry the rate passed to set_device_sample_rate.
    sample_rate: float = 48000.0
    # Stopped stream of the previous owner, carried across a transfer. Closing
    # the only stream open on the aggregate leaves it delivering digital silence
    # on every channel for good, although later streams still call back
    # (measured 2026-12-21), so it stays open until the next owner has its own.
    held_stream: object | None = None


def existing_tap_binding(handle: MicTapHandle):
    """Borrow a validated handle identity without resource ownership or HAL I/O."""
    from scarecrow.tap_routing_binding import ExistingTapBinding

    return ExistingTapBinding.from_handle(handle)


def release_held_stream(handle: MicTapHandle) -> None:
    """Close the previous owner's stopped stream, if the handle carries one.

    Never raises: a stopped stream that will not close must not block a working
    replacement or the aggregate's destruction. It is closed at most once.
    """
    held = getattr(handle, "held_stream", None)
    if held is None:
        return
    handle.held_stream = None
    try:
        held.close()
    except Exception:
        log.exception("Transferred AEC stream did not close")


def _find_device_by_uid(uid: str) -> int | None:
    """Return the CoreAudio AudioObjectID whose device UID matches, or None.

    Used to fail fast with a clear log message if ``mic_uid`` doesn't
    resolve to a real device, rather than letting
    ``AudioHardwareCreateAggregateDevice`` fail opaquely with the UID buried
    in a sub-dictionary.
    """
    from scarecrow._coreaudio import PROP_DEVICE_UID, devices_with_string_property

    try:
        return next(devices_with_string_property(PROP_DEVICE_UID, uid), None)
    except OSError:
        log.warning("CoreAudio device enumeration failed", exc_info=True)
        return None


def _create_mic_tap_aggregate(
    mic_uid: str = "BuiltInMicrophoneDevice",
) -> MicTapHandle | None:
    """Create a private aggregate combining a mic and a system-audio Process Tap.

    The mic sub-device is the clock master
    (``kAudioAggregateDeviceMainSubDeviceKey``); the tap is drift-compensated
    (``kAudioSubTapDriftCompensationKey=1``), so the aggregate follows the
    mic's clock and CoreAudio keeps the tap locked to it — eliminating the
    independent-clock-domain drift between a separately-opened mic stream and
    tap stream. Validated in the Stage C / Step 2 spike
    (``benchmarks/aec_spike/mic_tap_aggregate.py``): instantiates cleanly,
    ~87 ppm residual live drift, 6→0 bleed lines / 31.97 dB ERLE with AEC3.

    Uses the global-stereo-mix tap description and creates one private
    aggregate with the mic as a sub-device and clock master.

    Args:
        mic_uid: CoreAudio device UID of the microphone to use as both a
            sub-device and the clock master. Defaults to the built-in mic's
            verified UID.

    Returns:
        A ``MicTapHandle`` on success, or ``None`` if the aggregate cannot be
        created (wrong macOS version, missing PyObjC, ``mic_uid`` not found,
        permission denied, aggregate device creation failure, tap format
        unreadable, etc.). The caller should treat ``None`` as "signal-level
        AEC unavailable" and degrade gracefully (fall back to the raw mic
        recorder). Unproven partial cleanup raises ``PartialTapAllocationError``
        with the exact acquired identity and setup/cleanup evidence.
    """
    global _active_mic_tap_handle

    if not _check_macos_version():
        ver = platform.mac_ver()[0] or "unknown"
        log.warning(
            "Mic+tap aggregate requires macOS %d.%d+ (Process Tap API). Current: %s",
            *_MIN_MACOS,
            ver,
        )
        return None

    try:
        import CoreAudio
    except ImportError:
        log.warning(
            "pyobjc-framework-CoreAudio not installed — mic+tap aggregate unavailable"
        )
        return None

    from scarecrow._coreaudio import (
        cfarray,
        cfarray_append,
        cfdict,
        cfdict_set,
        cfnum,
        cfstr,
        create_aggregate_device,
        get_device_sample_rate,
        get_tap_format,
        set_device_buffer_size,
        set_device_sample_rate,
    )

    mic_device_id = _find_device_by_uid(mic_uid)
    if mic_device_id is None:
        log.warning("Mic device with uid %r not found on this system", mic_uid)
        return None
    log.info("Mic sub-device found: id=%d uid=%s", mic_device_id, mic_uid)
    mic_rate = get_device_sample_rate(mic_device_id)
    if mic_rate is None:
        log.warning("Could not read microphone clock rate — aborting aggregate")
        return None

    # 1. Process Tap (global stereo mix).
    tap_desc = (
        CoreAudio.CATapDescription.alloc().initStereoGlobalTapButExcludeProcesses_([])
    )
    tap_uuid = str(tap_desc.UUID())

    status, tap_id = CoreAudio.AudioHardwareCreateProcessTap(tap_desc, None)
    if status != 0:
        log.warning(
            "AudioHardwareCreateProcessTap failed (status %d) — "
            "check System Audio Recording permission in Privacy & Security",
            status,
        )
        return None

    allocation = PartialTapAllocation(tap_id, tap_uuid, mic_uid)
    try:
        log.info("Process Tap created (id=%d, uuid=%s)", tap_id, tap_uuid)

        tap_fmt = get_tap_format(tap_id)
        if tap_fmt is None:
            log.warning("Could not read tap format — aborting mic+tap aggregate")
            raise RuntimeError("Could not read tap format")
        tap_rate, tap_channels = tap_fmt
        log.info("Tap format: %.0f Hz, %d channel(s)", tap_rate, tap_channels)

        # 2. Aggregate description: mic sub-device (clock master) + drift-
        #    compensated tap. Unique uid/name suffix per instantiation so
        #    sounddevice can disambiguate concurrent/rebuilt aggregates (same
        #    rationale as the unique aggregate identity above).
        uid_suffix = uuid.uuid4().hex[:8]
        agg_uid = f"com.scarecrow.mictap-{uid_suffix}"
        agg_name = f"Scarecrow MicTap {uid_suffix}"

        mic_subdevice_entry = cfdict()
        cfdict_set(mic_subdevice_entry, "uid", cfstr(mic_uid))
        subdevice_list = cfarray()
        cfarray_append(subdevice_list, mic_subdevice_entry)

        tap_entry = cfdict()
        cfdict_set(tap_entry, "uid", cfstr(tap_uuid))
        cfdict_set(tap_entry, "drift", cfnum(1))
        tap_list = cfarray()
        cfarray_append(tap_list, tap_entry)

        desc = cfdict()
        cfdict_set(desc, "uid", cfstr(agg_uid))
        cfdict_set(desc, "name", cfstr(agg_name))
        cfdict_set(desc, "private", cfnum(1))
        cfdict_set(desc, "subdevices", subdevice_list)
        cfdict_set(desc, "master", cfstr(mic_uid))
        cfdict_set(desc, "taps", tap_list)
        cfdict_set(desc, "tapautostart", cfnum(1))

        aggregate_id = create_aggregate_device(desc)
        if aggregate_id is None:
            log.warning("Failed to create mic+tap aggregate device")
            raise RuntimeError("Failed to create mic+tap aggregate device")

        allocation.aggregate_id = aggregate_id
        allocation.aggregate_uid = agg_uid
        allocation.aggregate_name = agg_name

        log.info(
            "Mic+tap aggregate device created (id=%d, name=%s)", aggregate_id, agg_name
        )

        # The microphone owns the clock. A Bluetooth input may run at 24 kHz
        # while the output tap runs at 48 kHz; the drift-compensated tap follows
        # the aggregate, not vice versa. Verify before opening PortAudio so all
        # downstream resamplers and archive clocks receive the delivered rate.
        if not set_device_sample_rate(aggregate_id, mic_rate):
            raise RuntimeError("Could not configure mic+tap sample rate")
        aggregate_rate = get_device_sample_rate(aggregate_id)
        if aggregate_rate is None or not math.isclose(
            aggregate_rate, mic_rate, rel_tol=0, abs_tol=0.001
        ):
            raise RuntimeError("Could not verify mic+tap sample rate")
        if not set_device_buffer_size(aggregate_id, 1024):
            raise RuntimeError("Could not configure mic+tap buffer size")

        # 3. Find the aggregate in sounddevice.
        device_index = _find_sounddevice_index(aggregate_id, agg_name)
        if device_index is None:
            log.warning(
                "Mic+tap aggregate device not visible to sounddevice — falling back"
            )
            raise RuntimeError("Mic+tap aggregate not visible to sounddevice")

        log.info("Mic+tap aggregate visible as sounddevice index %d", device_index)

        # mic_channels = total aggregate channels - tap's own channel count.
        # Channel order is subdevices-then-taps (ch0..mic_channels-1 = mic,
        # the rest = tap), matching the Stage C / Step 2 spike's probe result.
        import sounddevice as sd

        total_channels = int(
            sd.query_devices(device_index).get("max_input_channels", 0)
        )
        mic_channels = total_channels - tap_channels
        if mic_channels <= 0:
            log.warning(
                "Mic+tap aggregate channel count %d <= tap channel count %d — "
                "cannot determine mic channel layout, aborting",
                total_channels,
                tap_channels,
            )
            raise RuntimeError("Cannot determine mic+tap channel layout")

        handle = MicTapHandle(
            tap_id=tap_id,
            tap_uuid=tap_uuid,
            aggregate_id=aggregate_id,
            aggregate_uid=agg_uid,
            aggregate_name=agg_name,
            device_index=device_index,
            mic_uid=mic_uid,
            mic_channels=mic_channels,
            tap_channels=tap_channels,
            sample_rate=aggregate_rate,
        )
        atexit.register(_atexit_mic_tap_cleanup)
    except Exception as setup_error:
        close_failed_allocation(allocation, setup_error, CoreAudio)
        return None

    _active_mic_tap_handle = handle
    return handle


def create_mic_tap_aggregate(
    mic_uid: str = "BuiltInMicrophoneDevice",
) -> MicTapHandle | None:
    """Create the process tap through the shared typed construction seam."""

    from scarecrow.capture_factories import aggregate_factory

    return aggregate_factory(mic_uid=mic_uid)


def destroy_mic_tap_aggregate(handle: MicTapHandle) -> None:
    """Destroy aggregate before tap, retaining ownership on uncertain cleanup.

    Raises:
        RuntimeError: CoreAudio is unavailable or a HAL destruction fails.
        Exception: A destruction call raises; the original error propagates.
    """
    global _active_mic_tap_handle

    try:
        import CoreAudio
    except ImportError as exc:
        raise RuntimeError(
            "Cannot import CoreAudio for mic+tap aggregate cleanup"
        ) from exc

    from scarecrow._coreaudio import destroy_aggregate_device

    release_held_stream(handle)
    # Destroy aggregate first, then tap.
    if not destroy_aggregate_device(handle.aggregate_id):
        raise RuntimeError(
            f"Mic+tap aggregate destruction failed (aggregate={handle.aggregate_id}); "
            "dependent process tap destruction was not attempted"
        )
    status = CoreAudio.AudioHardwareDestroyProcessTap(handle.tap_id)
    if status != 0:
        raise RuntimeError(
            f"Process tap destruction failed (tap={handle.tap_id}, OSStatus={status}); "
            "aggregate destruction already succeeded"
        )
    log.info(
        "Mic+tap aggregate destroyed (tap=%d, aggregate=%d)",
        handle.tap_id,
        handle.aggregate_id,
    )

    if _active_mic_tap_handle is handle:
        _active_mic_tap_handle = None


def _atexit_mic_tap_cleanup() -> None:
    """Safety net: destroy the active mic+tap aggregate on process exit."""
    if _active_mic_tap_handle is not None:
        import contextlib

        with contextlib.suppress(Exception):
            destroy_mic_tap_aggregate(_active_mic_tap_handle)
