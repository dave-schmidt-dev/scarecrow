"""macOS Process Tap — capture system audio without BlackHole.

Uses the CoreAudio Process Tap API (macOS 14.2+) to capture the system
audio mix.  The tap is wrapped in a private aggregate device that
sounddevice can open as a normal input.

Requires **System Audio Recording** permission (Privacy & Security).
Without it, ``AudioHardwareCreateProcessTap`` succeeds but the stream
delivers silence.  The caller should detect this and warn the user.

Public API
----------
- ``create_system_tap() -> TapHandle | None``
- ``destroy_system_tap(handle: TapHandle) -> None``
- ``create_mic_tap_aggregate(mic_uid) -> MicTapHandle | None``
- ``destroy_mic_tap_aggregate(handle: MicTapHandle) -> None``
"""

from __future__ import annotations

import atexit
import logging
import platform
import uuid
from dataclasses import dataclass

log = logging.getLogger(__name__)

# Minimum macOS version for Process Tap API
_MIN_MACOS = (14, 2)

# Module-level safety net: tracks the active handle so atexit can clean up
_active_handle: TapHandle | None = None


@dataclass
class TapHandle:
    """Opaque handle for an active Process Tap + aggregate device."""

    tap_id: int  # AudioObjectID from AudioHardwareCreateProcessTap
    aggregate_id: int  # AudioObjectID from AudioHardwareCreateAggregateDevice
    device_index: int  # sounddevice device index
    # PortAudio device name backing device_index, e.g. "Scarecrow Tap ab12cd34".
    # Empty for handles built without it (older call sites, most tests) --
    # only needed by revalidate_tap_index. Defaulted so those call sites
    # don't need updating.
    device_name: str = ""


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

    def _scan() -> int | None:
        for i, dev in enumerate(sd.query_devices()):
            if dev.get("max_input_channels", 0) > 0 and dev.get("name", "") == name:
                return i
        return None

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


def revalidate_tap_index(handle: TapHandle) -> TapHandle | None:
    """Re-check ``handle.device_index`` against the current device list.

    ``_find_sounddevice_index``'s re-init (``sd._terminate()``/``sd._initialize()``)
    rebuilds PortAudio's ENTIRE device list, which can silently renumber a
    device index resolved *before* the re-init -- including one belonging to
    an unrelated aggregate created earlier in the same startup sequence.
    Confirmed via headless repro (2026-07-22 sys-audio-silence follow-up):
    creating the system tap first, then the mic+tap aggregate, left the
    system tap's already-resolved index pointing at the NEW mic+tap device
    instead, with the tap silently relocated elsewhere.

    Call this after creating a second aggregate (e.g. the mic+tap
    aggregate) whose own index resolution may have forced a re-init. No
    re-init is forced here -- by the time this runs, the other aggregate's
    creation has already produced a fresh, complete device list, so a plain
    re-scan by name is enough to relocate (or confirm) ``handle``.

    Returns the same handle if ``device_index`` is still correct, an
    updated handle (new ``device_index``) if it moved, or ``None`` if the
    device can no longer be found at all (should not normally happen, since
    the aggregate itself hasn't been destroyed).
    """
    import dataclasses

    import sounddevice as sd

    # Always scan the no-arg device list rather than querying
    # handle.device_index directly: a stale index past the end of a
    # shrunken list raises PortAudioError (confirmed empirically) instead of
    # returning gracefully, which would crash startup instead of degrading.
    for i, dev in enumerate(sd.query_devices()):
        if (
            dev.get("max_input_channels", 0) > 0
            and dev.get("name") == handle.device_name
        ):
            if i == handle.device_index:
                return handle
            log.warning(
                "Tap device '%s' index moved from %d to %d "
                "(a later PortAudio re-init reshuffled indices)",
                handle.device_name,
                handle.device_index,
                i,
            )
            return dataclasses.replace(handle, device_index=i)

    log.warning(
        "Tap device '%s' no longer found after re-init -- degrading",
        handle.device_name,
    )
    return None


def create_system_tap(focus_pid: int | None = None) -> TapHandle | None:
    """Create a Process Tap capturing the global system audio mix.

    Args:
        focus_pid: If ``None`` (default), captures the global system mix
            (all processes).  If an ``int``, captures only the audio from
            the process with that PID.  When a PID is given but cannot be
            translated to an AudioObjectID (process not found or not
            audio-capable), the function returns ``None`` so the caller can
            fall back.

    Returns a ``TapHandle`` on success, or ``None`` if the tap cannot be
    created (wrong macOS version, permission denied, missing PyObjC,
    PID translation failure, etc.).
    The caller should treat ``None`` as "system audio unavailable" and
    degrade gracefully.
    """
    global _active_handle

    if not _check_macos_version():
        ver = platform.mac_ver()[0] or "unknown"
        log.warning(
            "System audio requires macOS %d.%d+ (Process Tap API). Current: %s",
            *_MIN_MACOS,
            ver,
        )
        return None

    try:
        import CoreAudio
    except ImportError:
        log.warning(
            "pyobjc-framework-CoreAudio not installed — system audio unavailable"
        )
        return None

    from scarecrow._coreaudio import (
        PROP_DEVICE_UID,
        cfarray,
        cfarray_append,
        cfdict,
        cfdict_set,
        cfnum,
        cfstr,
        create_aggregate_device,
        destroy_aggregate_device,
        get_default_output_device,
        get_string_property,
        get_tap_format,
        set_device_buffer_size,
        set_device_sample_rate,
        translate_pid_to_audio_object,
    )

    # 1. Get the default output device UID (needed for fallback only)
    output_id, output_uid = get_default_output_device()
    if not output_uid:
        output_uid = get_string_property(output_id, PROP_DEVICE_UID)

    # 2. Create the CATapDescription via PyObjC
    if focus_pid is None:
        tap_desc = (
            CoreAudio.CATapDescription.alloc().initStereoGlobalTapButExcludeProcesses_(
                []
            )
        )
    else:
        audio_object_id = translate_pid_to_audio_object(focus_pid)
        if audio_object_id is None:
            log.warning(
                "Cannot focus on PID %d — not an audio-capable process",
                focus_pid,
            )
            return None
        tap_desc = CoreAudio.CATapDescription.alloc().initStereoMixdownOfProcesses_(
            [audio_object_id]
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

    log.info("Process Tap created (id=%d, uuid=%s)", tap_id, tap_uuid)

    # Check the tap's native format
    tap_fmt = get_tap_format(tap_id)
    if tap_fmt:
        log.info("Tap format: %.0f Hz, %d channels", *tap_fmt)

    # 3. Build the aggregate device description
    #    Tap-only aggregate — do NOT include sub-device list or master device.
    #    Including the output device as a sub-device causes a 3x sample rate
    #    mismatch where the device reports 48kHz but delivers at ~16kHz.
    #    Reference: Chromium catap_audio_input_stream.mm, Sunshine av_audio.mm
    # Use a unique display name per aggregate so PortAudio can disambiguate
    # the new and old devices during a rebuild (create-new-then-destroy-old
    # in rebuild_system_tap means both exist briefly with PortAudio enumerating
    # them as separate entries). Without the suffix, _find_sounddevice_index
    # would match by name and return the OLD aggregate's index.
    uid_suffix = uuid.uuid4().hex[:8]
    agg_uid = f"com.scarecrow.tap-{uid_suffix}"
    agg_name = f"Scarecrow Tap {uid_suffix}"

    # Tap list: our process tap with drift compensation
    tap_entry = cfdict()
    cfdict_set(tap_entry, "uid", cfstr(tap_uuid))
    cfdict_set(tap_entry, "drift", cfnum(1))

    tap_list = cfarray()
    cfarray_append(tap_list, tap_entry)

    # Top-level aggregate description (tap only, no sub-devices)
    desc = cfdict()
    cfdict_set(desc, "uid", cfstr(agg_uid))
    cfdict_set(desc, "name", cfstr(agg_name))
    cfdict_set(desc, "private", cfnum(1))
    cfdict_set(desc, "taps", tap_list)

    aggregate_id = create_aggregate_device(desc)

    if aggregate_id is None:
        log.warning("Failed to create tap aggregate device")
        CoreAudio.AudioHardwareDestroyProcessTap(tap_id)
        return None

    log.info("Tap aggregate device created (id=%d, name=%s)", aggregate_id, agg_name)

    # Configure aggregate sample rate and buffer size BEFORE PortAudio sees it.
    # Without this, the aggregate may deliver at a wrong rate.
    target_rate = tap_fmt[0] if tap_fmt else 48000.0
    set_device_sample_rate(aggregate_id, target_rate)
    set_device_buffer_size(aggregate_id, 1024)

    # 4. Find the aggregate in sounddevice
    device_index = _find_sounddevice_index(aggregate_id, agg_name)
    if device_index is None:
        log.warning("Tap aggregate device not visible to sounddevice — falling back")
        destroy_aggregate_device(aggregate_id)
        CoreAudio.AudioHardwareDestroyProcessTap(tap_id)
        return None

    log.info("Tap aggregate visible as sounddevice index %d", device_index)

    handle = TapHandle(
        tap_id=tap_id,
        aggregate_id=aggregate_id,
        device_index=device_index,
        device_name=agg_name,
    )
    _active_handle = handle
    atexit.register(_atexit_cleanup)
    return handle


def destroy_system_tap(handle: TapHandle) -> None:
    """Tear down a Process Tap and its aggregate device."""
    global _active_handle

    try:
        import CoreAudio
    except ImportError:
        log.warning("Cannot import CoreAudio for tap cleanup")
        return

    from scarecrow._coreaudio import destroy_aggregate_device

    # Destroy aggregate first, then tap
    destroy_aggregate_device(handle.aggregate_id)
    CoreAudio.AudioHardwareDestroyProcessTap(handle.tap_id)
    log.info(
        "Process Tap destroyed (tap=%d, aggregate=%d)",
        handle.tap_id,
        handle.aggregate_id,
    )

    if _active_handle is handle:
        _active_handle = None


def rebuild_system_tap(current: TapHandle, focus_pid: int | None) -> TapHandle:
    """Rebuild the system tap with a new focus target.

    Create-new-then-destroy-old (CR-3): attempts to create a new tap first;
    if that fails, returns ``current`` unchanged so the caller can stay on
    the existing tap.  On success, destroys ``current`` and returns the new
    handle.

    The caller detects the "stay put" case via identity comparison:
    ``new is current`` means create failed.

    Args:
        current: The currently active tap handle (will be destroyed on
            successful rebuild).
        focus_pid: ``None`` for the global system-audio mix, or a process ID
            to scope the tap to that one application.

    Returns:
        The new ``TapHandle`` on success, or ``current`` unchanged on
        failure (e.g. ``focus_pid`` is not audio-capable, or aggregate
        device creation failed).
    """
    new = create_system_tap(focus_pid=focus_pid)
    if new is None:
        log.warning(
            "Failed to rebuild system tap with focus_pid=%s — keeping current",
            focus_pid,
        )
        return current
    destroy_system_tap(current)
    return new


def _atexit_cleanup() -> None:
    """Safety net: destroy tap on process exit."""
    if _active_handle is not None:
        import contextlib

        with contextlib.suppress(Exception):
            destroy_system_tap(_active_handle)


# ---------------------------------------------------------------------------
# Mic + Process Tap aggregate (signal-level AEC — Stage C)
# ---------------------------------------------------------------------------

# Module-level safety net: tracks the active mic+tap handle so atexit can
# clean up even if the caller never reaches its own teardown path. Separate
# from ``_active_handle`` above (that one tracks the tap-only aggregate) since
# the two aggregates are independent and can coexist.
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


def _find_device_by_uid(uid: str) -> int | None:
    """Return the CoreAudio AudioObjectID whose device UID matches, or None.

    Used to fail fast with a clear log message if ``mic_uid`` doesn't
    resolve to a real device, rather than letting
    ``AudioHardwareCreateAggregateDevice`` fail opaquely with the UID buried
    in a sub-dictionary.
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


def create_mic_tap_aggregate(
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

    Mirrors ``create_system_tap``'s conventions exactly (same PyObjC calls,
    same global-stereo-mix tap description, same macOS-version guard, same
    lazy imports) — only the aggregate description differs (adds the mic as
    a sub-device + clock master).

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
        recorder) — this function never raises.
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
        destroy_aggregate_device,
        get_tap_format,
        set_device_buffer_size,
        set_device_sample_rate,
    )

    mic_device_id = _find_device_by_uid(mic_uid)
    if mic_device_id is None:
        log.warning("Mic device with uid %r not found on this system", mic_uid)
        return None
    log.info("Mic sub-device found: id=%d uid=%s", mic_device_id, mic_uid)

    # 1. Process Tap (global stereo mix) — identical to create_system_tap.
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

    log.info("Process Tap created (id=%d, uuid=%s)", tap_id, tap_uuid)

    tap_fmt = get_tap_format(tap_id)
    if tap_fmt is None:
        log.warning("Could not read tap format — aborting mic+tap aggregate")
        CoreAudio.AudioHardwareDestroyProcessTap(tap_id)
        return None
    tap_rate, tap_channels = tap_fmt
    log.info("Tap format: %.0f Hz, %d channel(s)", tap_rate, tap_channels)

    # 2. Aggregate description: mic sub-device (clock master) + drift-
    #    compensated tap. Unique uid/name suffix per instantiation so
    #    sounddevice can disambiguate concurrent/rebuilt aggregates (same
    #    rationale as create_system_tap's uid_suffix).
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
        CoreAudio.AudioHardwareDestroyProcessTap(tap_id)
        return None

    log.info(
        "Mic+tap aggregate device created (id=%d, name=%s)", aggregate_id, agg_name
    )

    # Configure aggregate sample rate and buffer size BEFORE PortAudio sees
    # it — same rationale as create_system_tap (avoids a wrong delivered
    # rate once opened via sounddevice).
    set_device_sample_rate(aggregate_id, tap_rate)
    set_device_buffer_size(aggregate_id, 1024)

    # 3. Find the aggregate in sounddevice.
    device_index = _find_sounddevice_index(aggregate_id, agg_name)
    if device_index is None:
        log.warning(
            "Mic+tap aggregate device not visible to sounddevice — falling back"
        )
        destroy_aggregate_device(aggregate_id)
        CoreAudio.AudioHardwareDestroyProcessTap(tap_id)
        return None

    log.info("Mic+tap aggregate visible as sounddevice index %d", device_index)

    # mic_channels = total aggregate channels - tap's own channel count.
    # Channel order is subdevices-then-taps (ch0..mic_channels-1 = mic,
    # the rest = tap), matching the Stage C / Step 2 spike's probe result.
    import sounddevice as sd

    total_channels = int(sd.query_devices(device_index).get("max_input_channels", 0))
    mic_channels = total_channels - tap_channels
    if mic_channels <= 0:
        log.warning(
            "Mic+tap aggregate channel count %d <= tap channel count %d — "
            "cannot determine mic channel layout, aborting",
            total_channels,
            tap_channels,
        )
        destroy_aggregate_device(aggregate_id)
        CoreAudio.AudioHardwareDestroyProcessTap(tap_id)
        return None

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
        sample_rate=tap_rate,
    )
    _active_mic_tap_handle = handle
    atexit.register(_atexit_mic_tap_cleanup)
    return handle


def destroy_mic_tap_aggregate(handle: MicTapHandle) -> None:
    """Tear down a mic+tap aggregate device and its Process Tap."""
    global _active_mic_tap_handle

    try:
        import CoreAudio
    except ImportError:
        log.warning("Cannot import CoreAudio for mic+tap aggregate cleanup")
        return

    from scarecrow._coreaudio import destroy_aggregate_device

    # Destroy aggregate first, then tap (same order as destroy_system_tap).
    destroy_aggregate_device(handle.aggregate_id)
    CoreAudio.AudioHardwareDestroyProcessTap(handle.tap_id)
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


# ---------------------------------------------------------------------------
# Audio process enumeration
# ---------------------------------------------------------------------------


@dataclass
class AudioProcess:
    """An audio-capable process on the system."""

    pid: int
    bundle_id: str | None
    display_name: str
    is_running_output: bool
    audio_object_id: int


MAX_AUDIO_PROCESSES = 8


def _lookup_running_app_name(pid: int) -> str | None:
    """Return the user-facing app name for a PID via NSRunningApplication.

    GUI apps (Safari, Zoom, Slack, Music) return a meaningful ``localizedName``
    (e.g. ``"Safari Graphics and Media"`` for `com.apple.WebKit.GPU`).
    Background daemons that aren't registered as ``NSRunningApplication`` return
    ``None`` — those fall back to the bundle-ID-based heuristic.

    Imported lazily so missing PyObjC AppKit (theoretically possible on some
    PyObjC slimmed builds) degrades to bundle-ID-only names instead of crashing.
    """
    try:
        from AppKit import NSRunningApplication
    except ImportError:
        return None
    try:
        app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    except Exception:
        return None
    if app is None:
        return None
    return app.localizedName()


def _derive_display_name(bundle_id: str | None, pid: int) -> str:
    """Return a human-friendly name for an audio process.

    Lookup order:
        1. ``NSRunningApplication.localizedName()`` for the PID (covers Safari,
           Zoom, Slack, Music, etc. with the names the user already knows).
        2. Bundle-ID tail with Title-Case heuristic (preserves existing
           camelCase like ``VSCode``). Catches GUI-less apps and background
           processes that still register an audio object.
        3. ``Process {pid}`` when neither is available.
    """
    nsr_name = _lookup_running_app_name(pid)
    if nsr_name:
        return nsr_name
    if not bundle_id:
        return f"Process {pid}"
    tail = bundle_id.rsplit(".", 1)[-1]
    if any(c.isupper() for c in tail):
        return tail
    return tail.title()


def list_audio_processes() -> list[AudioProcess]:
    """Return audio-capable processes, prioritising those currently outputting audio.

    When any process has ``is_running_output=True``, only those are returned
    (sorted by ``pid`` asc, capped at 8). Background daemons that register an
    audio object but produce no output are hidden — they're noise in the menu.

    If NO process is currently outputting audio (rare — e.g. all audio is
    paused), the result falls back to silent audio-capable processes (also
    capped at 8) so the user can still pick a target that's about to start
    playing. Silent fallback entries have ``(quiet)`` appended to their
    display name to set expectations.

    Processes whose PID cannot be read are silently skipped.
    """
    from scarecrow._coreaudio import (
        get_audio_process_bundle_id,
        get_audio_process_is_running_output,
        get_audio_process_list,
        get_audio_process_pid,
    )

    running: list[AudioProcess] = []
    silent: list[AudioProcess] = []
    for obj_id in get_audio_process_list():
        pid = get_audio_process_pid(obj_id)
        if pid is None:
            continue
        bundle_id = get_audio_process_bundle_id(obj_id)
        is_running = get_audio_process_is_running_output(obj_id)
        base_name = _derive_display_name(bundle_id, pid)
        display_name = base_name if is_running else f"{base_name} (quiet)"
        proc = AudioProcess(
            pid=pid,
            bundle_id=bundle_id,
            display_name=display_name,
            is_running_output=is_running,
            audio_object_id=obj_id,
        )
        (running if is_running else silent).append(proc)

    running.sort(key=lambda p: p.pid)
    if running:
        return running[:MAX_AUDIO_PROCESSES]
    silent.sort(key=lambda p: p.pid)
    return silent[:MAX_AUDIO_PROCESSES]
