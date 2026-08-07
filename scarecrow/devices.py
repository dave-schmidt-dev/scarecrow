"""Audio-device resolution and refresh — free functions + result dataclasses.

Owns the pure PortAudio/CoreAudio resolvers ``ScarecrowApp`` used to re-derive
device identity across a PortAudio device-table cycle (a Bluetooth
unplug/replug renumbers every index, so identity must be re-resolved by
*name*, not index) plus the two off-loop worker-thread bodies that rebuild
recorders after a device switch or a stale-topology refresh.

Extracted from ``scarecrow/app.py`` (Phase 4 of the ScarecrowApp
decomposition — see
``~/Documents/Projects/.plans/scarecrow/scarecrowapp-decomposition-2026-07-18.md``
and ``scarecrowapp-decomposition-2026-07-18-tasks.md`` Task 4.1). Behavior-
preserving over Phase 3 (``batching.py``, commit ``3076aa5``): every function
body is a verbatim (or near-verbatim, where explicitly noted) port of the
app.py method it replaces — see each docstring for the exact origin line
ranges.

Textual-free (pipeline.py-style free-function module, NOT a stateful
class): the only scarecrow-internal, always-real import is
``scarecrow.recorder.AudioRecorder`` (constructed by ``switch_input_device``);
``scarecrow._coreaudio`` is imported at call time inside
``snapshot_device_topology`` (matching the app.py method's own local import,
and letting tests patch ``scarecrow._coreaudio.list_device_ids`` unchanged).
``sounddevice`` is likewise imported at call time inside ``refresh_devices``
(never at module level) so a test's ``sys.modules["sounddevice"]`` patch
takes effect. ``Config``/``SystemAudioCapture`` are imported only under
``TYPE_CHECKING`` for type hints — this module never touches Textual, an
App, or a reactive.

Push-per-call DI: every function takes its dependencies (recorders, config,
the pending-futures snapshot, and — for ``refresh_devices`` — a
``build_recorders`` callable) as arguments. Nothing is held across calls;
``ScarecrowApp`` keeps ALL state (``_ca_device_count``, ``_rotation_pending``,
``_audio_recorder``, ``_sys_capture``, ``_mic_device_id``, ...) and the
on-loop ``_done``/``_err`` appliers that mutate it. ``_run_teardown_off_loop``
stays the sole off-loop dispatch chokepoint (INV-3) — this module supplies
only the blocking bodies that already ran on a worker thread pre-extraction.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from scarecrow.recorder import AudioRecorder

if TYPE_CHECKING:
    from concurrent.futures import Future

    from scarecrow.config import Config
    from scarecrow.sys_audio import SystemAudioCapture

log = logging.getLogger(__name__)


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


def device_name(sd, index: int | None) -> str | None:
    """Return the PortAudio device name for *index*, or None.

    app.py origin: ``_device_name`` staticmethod (1795-1804), verbatim
    (``self`` dropped; ``sd`` stays a plain parameter as before).
    """
    if index is None:
        return None
    try:
        info = sd.query_devices(index)
        return info.get("name") if isinstance(info, dict) else None
    except Exception:
        return None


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


def find_tap_index(sd) -> int | None:
    """Return the index of the Scarecrow tap aggregate device, or None.

    app.py origin: ``_find_tap_index`` staticmethod (1821-1834), verbatim.
    """
    try:
        for i, dev in enumerate(sd.query_devices()):
            if (
                isinstance(dev, dict)
                and dev.get("max_input_channels", 0) > 0
                and "scarecrow tap" in dev.get("name", "").lower()
            ):
                return i
    except Exception:
        return None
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


@dataclass(slots=True)
class InputSwitchResult:
    """Outcome of ``switch_input_device``'s worker-thread body.

    app.py origin: ``_switch_input_device``'s ``_done`` (1753-1770) consumes
    only the new recorder — a thin one-field wrapper (rather than returning
    the bare ``AudioRecorder``) so this result shape matches
    ``DeviceRefreshResult``'s and can grow a field later without changing
    the call signature.
    """

    mic_recorder: AudioRecorder


def switch_input_device(
    *,
    new_mic_path: Path,
    device_id: int,
    device_name: str | None = None,
    cfg: Config,
    mic_muted: bool,
    pre_futures: list[Future[str | None]],
    old_recorder: AudioRecorder,
    start_recorder: bool = True,
    require_old_stop: bool = False,
) -> InputSwitchResult:
    """Worker-thread body of ``ScarecrowApp._switch_input_device``.

    app.py origin: ``_switch_input_device``'s ``_blocking`` (1733-1751),
    verbatim. Waits (bounded, ``timeout=5``) on the futures that were
    already in flight before the caller's on-loop drain; a timeout is
    logged and otherwise ignored (matching the original — the new recorder
    still starts). Stops the old recorder, then constructs a new
    ``AudioRecorder`` on *device_id*. Legacy callers retain best-effort stop
    behavior by leaving ``require_old_stop`` false. The device-switch
    aggregate handover sets it true: a stop failure must abort before
    aggregate creation because creation is only safe with zero open
    ``InputStream`` objects. With ``start_recorder=False`` the returned
    recorder is deliberately unstarted so the caller can rebuild the
    aggregate while no replacement ``InputStream`` is open. The caller then
    invokes :func:`start_input_device` after the rebuild. A constructor or
    ``AudioRecorder.start()`` failure propagates through
    ``_run_teardown_off_loop`` to the caller's ``_err``, which never advances
    ``_mic_device_id``/``_audio_recorder``. If *device_name* is supplied, the
    deferred start resolves that name against the post-rebuild device table
    before opening the replacement stream.
    """
    for fut in pre_futures:
        try:
            fut.result(timeout=5)
        except Exception:
            log.warning("In-flight batch timed out during device switch")
    try:
        old_recorder.stop()
    except Exception:
        if require_old_stop:
            raise
        log.warning(
            "Old input recorder stop failed during device switch",
            exc_info=True,
        )
    new_recorder = AudioRecorder(
        output_path=new_mic_path,
        sample_rate=cfg.RECORDING_SAMPLE_RATE,
        device=device_id,
        cfg=cfg,
    )
    if start_recorder:
        start_input_device(
            new_recorder,
            mic_muted=mic_muted,
            device_id=device_id,
            device_name=device_name,
        )
    return InputSwitchResult(mic_recorder=new_recorder)


def start_input_device(
    recorder: AudioRecorder,
    *,
    mic_muted: bool,
    device_id: int,
    device_name: str | None = None,
) -> int:
    """Resolve and start a constructed replacement recorder.

    A supplied *device_name* is resolved immediately before opening the
    stream, after any aggregate/AEC creation that may have reinitialized
    PortAudio. Returns the actual index opened.
    """
    resolved_device_id = device_id
    if device_name is not None:
        import sounddevice as sd

        resolved_device_id = find_input_index_by_name(sd, device_name)
        if resolved_device_id is None:
            raise RuntimeError(
                f"Requested input device disappeared during switch: {device_name}"
            )
    recorder.set_device(resolved_device_id)
    recorder.start()  # PortAudio open — blocking; raises on failure
    if mic_muted:
        recorder.pause()
    return resolved_device_id


@dataclass(slots=True)
class DeviceRefreshResult:
    """Outcome of ``refresh_devices``'s worker-thread body.

    app.py origin: ``_sync_audio_devices_if_stale``'s ``_done`` (1959-1993)
    consumes exactly these four fields (previously an unpacked 4-tuple).
    """

    new_tap_idx: int | None
    new_mic_device_id: int | None
    mic_recorder: AudioRecorder | None
    sys_capture: SystemAudioCapture | None


def refresh_devices(
    *,
    old_mic_recorder: AudioRecorder | None,
    old_sys_capture: SystemAudioCapture | None,
    tap_handle,
    pinned_mic_name: str | None,
    next_seg: int,
    build_recorders: Callable[
        ..., tuple[AudioRecorder | None, SystemAudioCapture | None]
    ],
    skip_reinit: bool = False,
) -> DeviceRefreshResult:
    """Worker-thread body of ``ScarecrowApp._sync_audio_devices_if_stale``.

    app.py origin: ``_sync_audio_devices_if_stale``'s ``_blocking``
    (1922-1957), verbatim except ``self._find_tap_index``/
    ``self._find_input_index_by_name`` become direct calls to this module's
    ``find_tap_index``/``find_input_index_by_name``, and
    ``self._build_recorders_for_segment`` is injected as *build_recorders*
    (that builder stays on ``ScarecrowApp`` this phase — Phase 5.1 moves it
    to ``capture.py``).

    PM-1/CR-1 (INV-6): the PortAudio re-init (``sd._terminate()`` /
    ``sd._initialize()``) is deliberately NOT wrapped in
    ``contextlib.suppress`` — a failure here MUST raise so it propagates
    through ``_run_teardown_off_loop`` to the caller's ``_err``, which
    leaves ``_ca_device_count`` at its stale value for the next tick's
    retry, instead of this being silently marked "refreshed".

    When *skip_reinit* is ``True``, only this later PortAudio cycle is
    bypassed. It never protected the raw mic from aggregate creation's own
    PortAudio reinitialization, so callers must stop creation-sensitive input
    streams before they create a fresh aggregate. This worker still accepts
    ``None`` for already-stopped resources so the later refresh cannot stop
    them twice.
    """
    import sounddevice as sd

    if old_mic_recorder is not None:
        with contextlib.suppress(Exception):
            old_mic_recorder.stop()
    if old_sys_capture is not None:
        with contextlib.suppress(Exception):
            old_sys_capture.stop()

    # Cycle PortAudio so it re-enumerates the live CoreAudio device list.
    if not skip_reinit:
        sd._terminate()
        sd._initialize()

    # Re-resolve indices renumbered by the cycle.
    new_tap_idx = None
    if tap_handle is not None:
        new_tap_idx = find_tap_index(sd)
        if new_tap_idx is None:
            log.warning("Sys-tap device not found after refresh")
    new_mic_device_id = None
    if pinned_mic_name is not None:
        # None here means the pinned mic is gone → fall back to default.
        new_mic_device_id = find_input_index_by_name(sd, pinned_mic_name)

    mic_recorder, sys_capture = build_recorders(
        next_seg,
        mic_device_id=new_mic_device_id,
        tap_handle=tap_handle if new_tap_idx is not None else None,
        tap_device_index=new_tap_idx,
    )
    return DeviceRefreshResult(
        new_tap_idx=new_tap_idx,
        new_mic_device_id=new_mic_device_id,
        mic_recorder=mic_recorder,
        sys_capture=sys_capture,
    )
