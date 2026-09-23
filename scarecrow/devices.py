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
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from scarecrow import audio_plane, capture, capture_aec, capture_factories
from scarecrow.capture_devices import DeviceRebuildTransaction
from scarecrow.capture_factories import CaptureFactories
from scarecrow.capture_lifecycle import OperationKind, _dispatch_rebuild_operation

if TYPE_CHECKING:
    from concurrent.futures import Future

    from scarecrow.config import Config
    from scarecrow.recorder import AudioRecorder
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
    factories: CaptureFactories | None = None,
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
    recorder_factory = (
        factories.recorder_factory
        if factories
        else capture_factories.device_recorder_factory
    )
    new_recorder = recorder_factory(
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

    new_mic_device_id: int | None
    mic_recorder: AudioRecorder | None
    sys_capture: SystemAudioCapture | None


def refresh_devices(
    *,
    old_mic_recorder: AudioRecorder | None,
    old_sys_capture: SystemAudioCapture | None,
    pinned_mic_name: str | None,
    next_seg: int,
    build_recorders: Callable[
        ..., tuple[AudioRecorder | None, SystemAudioCapture | None]
    ],
    skip_reinit: bool = False,
) -> DeviceRefreshResult:
    """Worker-thread body of ``ScarecrowApp._sync_audio_devices_if_stale``.

    app.py origin: ``_sync_audio_devices_if_stale``'s ``_blocking``
    (1922-1957), verbatim except ``self._find_input_index_by_name`` becomes a
    direct call to this module's ``find_input_index_by_name``, and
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

    # Re-resolve the pinned microphone index after the cycle.
    new_mic_device_id = None
    if pinned_mic_name is not None:
        # None here means the pinned mic is gone → fall back to default.
        new_mic_device_id = find_input_index_by_name(sd, pinned_mic_name)

    mic_recorder, sys_capture = build_recorders(
        next_seg,
        mic_device_id=new_mic_device_id,
    )
    return DeviceRefreshResult(
        new_mic_device_id=new_mic_device_id,
        mic_recorder=mic_recorder,
        sys_capture=sys_capture,
    )


def _check_device_loss(app) -> None:
    """Detect audio device change or loss and restart stream.

    2026-07-23 follow-up (TASKS.md): wires ``has_received_callback`` into
    the liveness decision, matching the AEC watchdog's requirement for
    ``is_alive/has_received_callback``-style proof before treating a
    capture as healthy, because
    ``seconds_since_last_callback`` returns a hardcoded ``0.0`` sentinel
    (masked as "not stale") until the very first real callback arrives
    (see ``AudioRecorder.seconds_since_last_callback``). Without this,
    a mic that never produces a single callback — dead from the start —
    looks permanently healthy and this watchdog never fires.

    This is NOT a naive port of the AEC liveness gate: ``AudioRecorder``
    has no ``is_alive`` and, unlike the aggregate-fed system writer,
    its own ``restart_stream()`` DOES stamp ``_last_callback_time`` to a
    real timestamp (recorder.py), so ``stale`` alone already app-resolves
    correctly after any restart. But ``restart_stream()`` also resets
    ``has_received_callback`` to False, and real callbacks take a moment
    to resume — a literal ``stale < threshold and has_received_callback``
    gate would flag that gap as loss on the very next tick and restart
    again, storming forever. The fix mirrors the OTHER half of the AEC/
    sys pattern instead: a per-instance warm-up clock
    (``AudioRecorder._start_monotonic``, stamped fresh in ``start()``/
    ``restart_stream()``) gives an unproven stream the same widened
    ``threshold`` grace before it's flagged. Once
    ``has_received_callback`` is True, behavior
    is unchanged from before this fix (plain staleness check).

    2026-07-31 follow-up (#37 fast-detect): a valid-pointer stream
    (``is_stream_active`` True, ``is_stream_dead`` False) can silently
    stop delivering callbacks — device wedged / driver stall — with no
    exception. That was previously caught only by the slow
    ``_DEVICE_LOSS_THRESHOLD`` staleness path below. ``callback_stalled``
    adds a faster, distinct probe for exactly that case, gated to fire
    only once the session warm-up window has elapsed (BT mics
    legitimately stall for seconds while warming up). State-machine
    transition table (post warm-up; pre warm-up always suppresses
    ``callback_stalled``). Columns: chg=device_changed,
    dead=stream_dead, cb=has_callback, act=is_stream_active,
    CST=_CALLBACK_STALL_THRESHOLD, DLT=_DEVICE_LOSS_THRESHOLD::

        chg dead cb  act  stale     -> action
        T   *    *   *    *         -> restart (device_changed)
        F   T    *   *    *         -> restart (#34 stream_dead)
        F   F    F   *    vs grace  -> restart past warm-up grace
                                       (not-has_callback branch)
        F   F    T   T    >= CST    -> restart (#37 callback_stalled,
                                       POST warm-up only)
        F   F    T   T    <  CST    -> no-op (healthy)
        F   F    T   F    >= DLT    -> restart (slow staleness else)
        F   F    T   F    <  DLT    -> no-op (healthy)

    ``callback_stalled`` is additive only: it is computed as False
    whenever ``not has_callback`` or ``stream_dead`` or pre-warm-up, so
    every existing branch (device_changed, #34 stream_dead, the
    not-has_callback warm-up grace, and the plain slow-staleness path)
    is reachable and behaves exactly as before for streams it doesn't
    apply to. Raw ``AudioRecorder`` only -- deliberately NOT extended to
    the aggregate-backed system writer (the AEC watchdog owns aggregate
    recovery, and ``EchoCancelledCapture`` is stubbed
    ``is_alive=False`` in conftest.py so no hermetic test would catch a
    regression there).
    """
    if app.state is not app.state.__class__.RECORDING:
        return
    # Unattended recovery (Task 11 Edge 1): try the richer device-refresh
    # cycle first. Its on-loop staleness check is a cheap CoreAudio
    # count compare — when nothing changed it returns False immediately.
    # When the topology actually changed (e.g. a Bluetooth unplug), it
    # dispatches the full off-loop PortAudio-cycle + recorder rebuild —
    # the same recovery the Ctrl+V menu triggers today, but without
    # requiring a human to open it. `_capture_busy` now owns the
    # recorders, so return and let a future tick handle anything else.
    if _sync_audio_devices_if_stale(app):
        return
    # The callback-staleness path below (stale `seconds_since_last_callback`
    # with an unchanged device count) now ALSO routes its plain
    # `restart_stream()` off-loop (see the note further down) — the "still
    # on-loop, separate follow-up" gap this comment used to flag was
    # closed 2026-08-01 after it froze the TUI on live hardware (see
    # TASKS.md).
    if app._capture_busy:
        # A teardown/rebuild worker (device switch, rotation,
        # device-refresh, or this function's own off-loop restart) owns
        # the recorders right now. Touching them here would race it.
        return
    if app._runtime_capture.resource_view.mic is None:
        # _audio_recorder is only ever None while RECORDING right after a
        # failed start() which wrote NO audio — recreating on the current
        # segment truncates nothing.
        if not app._mic_recorder_missing:
            app._mic_recorder_missing = True
            app._warn_transcript("Mic recorder unavailable — retrying")
        if app._runtime_capture.resource_view.session is not None:
            new_rec = None
            try:
                seg_path = (
                    app._runtime_capture.resource_view.session.audio_path_for_segment(
                        app._current_segment
                    )
                )
                new_rec = app._factories.recorder_factory(
                    output_path=seg_path,
                    sample_rate=app._cfg.RECORDING_SAMPLE_RATE,
                    device=app._mic_device_id,
                    cfg=app._cfg,
                )
                new_rec.start()
                if app._mic_muted:
                    new_rec.pause()
                app._runtime_capture.update_resources(mic=new_rec)
                app._mic_recorder_missing = False
                app._set_status("Mic recorder recovered")
            except Exception:
                log.exception(
                    "Failed to recreate mic recorder on segment %d",
                    app._current_segment,
                )
                if new_rec is not None:
                    with contextlib.suppress(Exception):
                        new_rec.stop()
        return
    # Don't restart when mic is intentionally muted — the stream is
    # stopped on purpose and stale-callback detection is irrelevant.
    if app._mic_muted:
        return
    device_changed = app._runtime_capture.resource_view.mic.default_device_changed
    stale = app._runtime_capture.resource_view.mic.seconds_since_last_callback
    has_callback = app._runtime_capture.resource_view.mic.has_received_callback
    # #34 fast-detect: a PortAudio reinit (forced by aggregate discovery
    # on a device-cache miss, audio_tap.py)
    # can kill this raw stream during the tier-2 AEC rebuild path
    # (_recover_aec_if_dead) without changing the net device count —
    # the aggregate it creates AND destroys nets zero, so the topology-
    # rebuild early-return above never fires and this plain-restart
    # branch is the only recovery. is_stream_dead probes .active and
    # catches that case immediately instead of waiting out `threshold`
    # below. Additive only: a slow-but-alive stream (.active==True,
    # no exception) still gets stream_dead=False and is still governed
    # by the ordinary staleness threshold beneath it.
    stream_dead = app._runtime_capture.resource_view.mic.is_stream_dead

    # CoreAudio/Bluetooth mics can yield one callback then stall for seconds
    # while warming up. Grade this recorder from its own start clock so a
    # mid-session rebuild gets the same grace as a cold start. The same
    # threshold covers both the already-proven stale branch and the
    # never-proven callback branch below.
    threshold = app._warmup_threshold(
        app._runtime_capture.resource_view.mic._start_monotonic, time.monotonic()
    )
    # The fast detector must use the same per-instance warm-up boundary as
    # the slow detector. Session age is unrelated to a replacement stream
    # and would restart a healthy new recorder during an old session.
    warmed_up = threshold == app._DEVICE_LOSS_THRESHOLD

    # #37 fast-detect: valid pointer (not stream_dead), proven alive at
    # least once (has_callback), positively reports active, but has
    # gone quiet for >= the SHORTER _CALLBACK_STALL_THRESHOLD. Computed
    # only post-warm-up (see docstring table) so a BT mic's legitimate
    # warm-up stall is never misclassified as cessation.
    callback_stalled = (
        warmed_up
        and has_callback
        and not stream_dead
        and app._runtime_capture.resource_view.mic.is_stream_active
        and stale >= app._CALLBACK_STALL_THRESHOLD
    )

    if (
        not device_changed
        and stale < threshold
        and has_callback
        and not stream_dead
        and not callback_stalled
    ):
        return
    if not device_changed and not has_callback and not stream_dead:
        # Not yet proven alive this instance — grade against this
        # recorder's own
        # warm-up clock rather than `stale`, which is masked to 0.0 until
        # the first real callback ever arrives.
        now = time.monotonic()
        if now - app._runtime_capture.resource_view.mic._start_monotonic < threshold:
            return
    if device_changed:
        log.warning("Default audio device changed — restarting stream")
        app._warn_transcript("Audio device changed — switching to new default mic")
    elif stream_dead:
        log.warning(
            "Raw mic stream pointer invalid (PortAudio reinit) — restarting immediately"
        )
        app._warn_transcript("Audio device lost — reconnecting to default mic")
    elif callback_stalled:
        log.warning(
            "Raw mic callbacks ceased (stream active, %.1fs since last "
            "callback) — restarting",
            stale,
        )
        app._warn_transcript("Audio device lost — reconnecting to default mic")
    elif not has_callback:
        log.warning(
            "No audio callback received within %.1fs of stream start — "
            "attempting stream restart",
            threshold,
        )
        app._warn_transcript("Audio device lost — reconnecting to default mic")
    else:
        log.warning(
            "No audio callback for %.1fs (threshold %.1fs) — attempting stream restart",
            stale,
            threshold,
        )
        app._warn_transcript("Audio device lost — reconnecting to default mic")
    # 2026-08-01 (live hardware freeze, reproduced 2x): restart_stream()
    # calls sd.InputStream(...), which was assumed cheap (a plain reopen,
    # not an aggregate rebuild) and left on-loop like the topology-
    # change branch above already routes off-loop. Directly after a
    # PortAudio reinit (audio_tap's cache-miss fallback, or the AEC
    # rebuild path), sd.InputStream() can BLOCK for tens of seconds
    # instead of returning quickly — on the Textual event-loop thread,
    # that freezes the whole TUI (INV-3). Route it through the same
    # off-loop worker the topology-change/AEC-tier-2 paths already use;
    # _capture_busy (set before dispatch) blocks every other tick
    # check from touching the recorder while the restart is in flight.
    app._capture_busy = True
    recorder = app._runtime_capture.resource_view.mic

    transaction = DeviceRebuildTransaction(
        prepare=recorder.restart_stream,
        label="raw device restart",
    )

    def _done(_result) -> None:
        transaction.commit()
        app._capture_busy = False
        app._set_status("Mic reconnected")

    def _err(exc) -> None:
        app._capture_busy = False
        log.exception("Failed to restart audio stream")
        app._set_status(f"Mic reconnect failed: {exc}", error=True)

    _dispatch_rebuild_operation(
        app,
        OperationKind.RAW_DEVICE_RESTART,
        transaction,
        _done,
        _err,
        operation_id=f"raw-restart-{time.monotonic_ns()}",
        label="raw_mic_restart",
    )


def _switch_input_device_for_app(app, device_id: int) -> None:
    """Switch the mic recorder to a different input device.

    Reuses the segment rotation machinery: drains buffers, waits for
    in-flight futures, stops the current recorder, then starts a new one
    on the next segment audio path (to avoid overwriting existing audio).

    The blocking work (waiting on in-flight futures, stopping the old
    recorder, constructing + starting the new one) runs off the event
    loop via ``_run_teardown_off_loop``; only guard checks, buffer drain,
    and state/UI mutation happen here on the loop.
    """
    import sounddevice as sd

    if (
        app._runtime_capture.resource_view.session is None
        or app._runtime_capture.resource_view.mic is None
    ):
        return

    # No-op if already recording from this device
    if app._runtime_capture.resource_view.mic._opened_device_id == device_id:
        return

    if app._capture_busy:
        log.info("Input switch skipped — teardown already pending")
        return
    app._capture_busy = True

    requested_device_name: str | None = None
    try:
        requested_device_name = sd.query_devices(device_id).get("name")
        dev_name: str = requested_device_name or f"Device {device_id}"
    except Exception:
        dev_name = f"Device {device_id}"

    log.info("Switching input device → %d (%s)", device_id, dev_name)

    # On loop: drain VAD buffer (touches recorder buffer only) BEFORE stop.
    # The drained audio is deliberately DISCARDED, not submitted for
    # transcription — same PM-2 rationale as the device-refresh drain at
    # ~line 3349: the parked "2a-boundary-drain-parity" patch submitted
    # drained mic audio at a rebuild boundary and failed owner hardware
    # Check-1 on 2026-07-18 (duplicate speech on both channels on return
    # to Mac speakers), root-caused to the mic side. Do not wire this
    # discard's result into ``app._batch.submit`` without re-verifying
    # on hardware.
    if not app._mic_muted:
        with contextlib.suppress(Exception):
            app._runtime_capture.resource_view.mic.drain_to_silence()

    # On loop: reap already-completed futures, then capture the still-
    # pending ones for the worker to wait on.
    pre_futures = app._batch.snapshot.pending_futures

    old_recorder = app._runtime_capture.resource_view.mic
    next_seg = app._current_segment + 1
    new_mic_path = app._runtime_capture.resource_view.session.audio_path_for_segment(
        next_seg
    )
    mic_muted = app._mic_muted
    cfg = app._cfg

    old_aec = app._runtime_capture.resource_view.aec
    # Fall back to raw for the brief rebuild window (rotation_pending
    # also blocks drains). The worker owns old_aec teardown.
    app._runtime_capture.update_resources(aec=None)

    _gap_id = f"input-{time.monotonic_ns()}"
    app._plane.record_device_switch_gap("start", _gap_id)

    def _blocking():
        # Worker thread — blocking only. Body lives in devices.py.
        try:
            switch_result = switch_input_device(
                new_mic_path=new_mic_path,
                device_id=device_id,
                device_name=requested_device_name,
                cfg=cfg,
                mic_muted=mic_muted,
                pre_futures=pre_futures,
                old_recorder=old_recorder,
                # The replacement InputStream must not be open while the
                # fresh aggregate/AEC is created: aggregate creation can
                # force a process-global PortAudio re-init.
                start_recorder=False,
                require_old_stop=True,
                factories=app._factories,
            )
        finally:
            # The replacement constructor can fail before the old AEC is
            # otherwise reached. Always close the old aggregate here so a
            # failed switch cannot orphan its InputStream after the app
            # cleared the on-loop reference.
            if old_aec is not None:
                old_aec.stop()
        fresh_aec = None
        try:
            # switch_input_device() has already waited for in-flight
            # futures and strictly stopped the old raw mic. The finally
            # block above closes the old AEC even when replacement
            # construction fails, and propagates a stop failure, so both
            # old InputStreams are closed before aggregate creation.
            fresh_aec = capture_aec.build_fresh_aec(
                None,
                cfg,
                mic_muted,
                far_sink_holder=app._runtime_capture.resource_view.aggregate,
                aec_factory=app._factories.aec_factory,
            )
            # The replacement mic starts only after aggregate/AEC setup is
            # complete. This is the final blocking step in the handover.
            actual_device_id = start_input_device(
                switch_result.mic_recorder,
                mic_muted=mic_muted,
                device_id=device_id,
                device_name=requested_device_name,
            )
        except Exception:
            # The worker owns both resources until the result is returned;
            # clean them up if rebuild or deferred start fails.
            with contextlib.suppress(Exception):
                switch_result.mic_recorder.stop()
            if fresh_aec is not None:
                with contextlib.suppress(Exception):
                    fresh_aec.stop()
            raise
        return switch_result, fresh_aec, actual_device_id

    transaction = DeviceRebuildTransaction(
        prepare=_blocking,
        resources=lambda payload: (
            payload[0].mic_recorder,
            payload[1],
        ),
        label="input device switch",
    )

    def _done(payload: tuple) -> None:
        result, fresh_aec, actual_device_id = payload
        # The epoch check and resource ownership transfer are the one
        # commit point; follow-up UI/event effects must not roll it back.
        transaction.commit()
        app._runtime_capture.update_resources(
            mic=result.mic_recorder,
            aec=fresh_aec,
        )
        capture._remember_aggregate_sample_rate(app, fresh_aec)
        app._stamp_aec_started("switch")
        app._aec_policy.note_fresh_capture()
        app._current_segment = next_seg
        app._batch.device_rebuild_boundary("mic", app._elapsed)
        app._mic_device_id = actual_device_id
        app._runtime_capture.resource_view.session.append_event(
            {
                "type": "input_device_changed",
                "device_id": actual_device_id,
                "device_name": dev_name,
                "elapsed": app._elapsed,
                "timestamp": datetime.now().isoformat(timespec="seconds"),
            }
        )
        app.notify(f"Input switched: {dev_name}", timeout=4)
        log.info("Input device switch complete → %s", dev_name)
        app._capture_busy = False
        app._plane.record_device_switch_gap("end", _gap_id, outcome="completed")

    def _err(exc) -> None:
        outcome = "error"
        log.exception("Failed to start recorder on new device", exc_info=exc)
        app._runtime_capture.update_resources(mic=None)
        app._batch.device_rebuild_boundary("mic", app._elapsed)
        app._set_status(f"Failed to switch to {dev_name}", error=True)
        app._capture_busy = False
        app._plane.record_device_switch_gap("end", _gap_id, outcome=outcome)

    def _dispatch_deferred_rebuild() -> None:
        resources = app._runtime_capture.resource_view
        if (
            app.state.name not in {"RECORDING", "PAUSED"}
            or resources.session is None
            or resources.mic is None
        ):
            app._capture_busy = False
            app._plane.record_device_switch_gap("end", _gap_id, outcome="aborted")
            return
        _dispatch_rebuild_operation(
            app,
            OperationKind.DEVICE_SWITCH,
            transaction,
            _done,
            _err,
            operation_id=f"device-switch-{time.monotonic_ns()}",
            label="switch_input",
        )

    # The menu command holds its inline DEVICE_SWITCH lease until this
    # handler returns. Schedule admission separately so the rebuild receives
    # its own lease instead of being rejected as a nested switch.
    app.call_later(_dispatch_deferred_rebuild)


def _sync_audio_devices_if_stale(
    app, on_refreshed: Callable[[], None] | None = None
) -> bool:
    """Refresh PortAudio's device table when the audio topology changed.

    PortAudio snapshots its device list at initialisation and never observes
    later CoreAudio hot-plug events (e.g. unplugging a Bluetooth device), so
    the Ctrl+V input menu can list a dead device or stale indices afterwards.
    CoreAudio is always live, so a change in its device count is our signal
    that PortAudio is stale.

    The staleness CHECK (CoreAudio device-count compare) is cheap and stays
    on the loop. If nothing is stale (or a refresh can't be attempted — not
    recording, no session, enumeration failed, or a rotation is already in
    flight), ``on_refreshed()`` — if given — is called immediately and this
    returns False without touching hardware.

    If stale, the REFRESH is dispatched off the event loop via
    ``_run_teardown_off_loop``: it drains and stops the recorders, cycles
    PortAudio (a re-init invalidates every open stream and renumbers device
    indices), re-resolves the app-owned aggregate and the pinned mic *by name*
    (identity survives renumbering; the index does not), and builds fresh
    recorders on the next segment (so the current audio file isn't
    truncated). The on-loop completion assigns the resolved indices +
    recorders, bumps the segment, appends the transcript event, clears the
    rotation guard, and finally calls ``on_refreshed()``.

    Returns True if a refresh was triggered (dispatched off-loop); False if
    the topology was unchanged, a refresh couldn't be attempted, or a
    rotation was already pending.
    """
    if (
        app.state is not app.state.__class__.RECORDING
        or app._runtime_capture.resource_view.session is None
    ):
        if on_refreshed is not None:
            on_refreshed()
        return False
    live_topo = snapshot_device_topology()
    if live_topo is None:
        # Enumeration failed — can't tell if stale. Fail safe: no refresh
        # (a None live topology must never itself TRIGGER one).
        log.debug("CoreAudio enumeration failed; skipping refresh")
        if on_refreshed is not None:
            on_refreshed()
        return False
    app_uid = app._plane.self_aggregate_uid()
    app_device_id = app._plane.self_aggregate_device_id()
    live_count = audio_plane.external_device_count(live_topo, app_device_id)
    if live_count != app._ca_device_count:
        log.debug(
            "CoreAudio topology live raw=%d external=%d baseline=%r "
            "app_uid=%r app_device_id=%r uids=%s",
            live_topo.count,
            live_count,
            app._ca_device_count,
            app_uid,
            app_device_id,
            sorted(live_topo.uids),
        )

    if app._ca_device_count is None:
        # First-ever snapshot / None-bootstrap: baseline BOTH count and the
        # app-excluded UID set, don't refresh.
        app._ca_device_count = live_count
        app._ca_device_uids = audio_plane.self_excluded_uids(
            live_topo, app_uid, app_device_id
        )
        if on_refreshed is not None:
            on_refreshed()
        return False

    # B.3: a same-count UID SWAP (a distinct UID appearing) must trigger a
    # refresh even though live_count == _ca_device_count. Compare the
    # app-excluded live UID set against the app-excluded baseline.
    #
    # CR-3 residual (expected, NOT a regression — do not "fix"): this
    # detects a same-count UID SWAP (a distinct UID appearing), NOT a
    # same-device REPLUG. A device that unplugs then replugs keeps its
    # persistent UID, so its UID reappearing is indistinguishable from
    # "never left" here; the sys/mic capture watchdogs cover the replug.
    #
    # The UID compare is trusted only when both baselines are known AND —
    # the current app-aggregate UID is known. Mid-rebuild the AEC capture
    # is briefly None (app_uid unknown); excluding nothing
    # from the live set while the baseline WAS app-excluded would be an
    # asymmetric false-positive swap → an infinite app-rebuild loop (CR-1).
    # When untrusted, fall through to the count-only comparison — never
    # suppress a needed resync just because UID exclusion was inconclusive.
    uids_differ = False
    if app._ca_device_uids is not None and app_uid is not None:
        live_uids = audio_plane.self_excluded_uids(live_topo, app_uid, app_device_id)
        uids_differ = live_uids != app._ca_device_uids

    if live_count == app._ca_device_count and not uids_differ:
        if on_refreshed is not None:
            on_refreshed()
        return False

    if app._capture_busy:
        log.info("Device refresh skipped — teardown already pending")
        if on_refreshed is not None:
            on_refreshed()
        return False

    log.info(
        "Audio topology changed (devices %d → %d) — refreshing PortAudio",
        app._ca_device_count,
        live_count,
    )
    app._capture_busy = True

    import sounddevice as sd

    # On loop: capture the pinned mic's name BEFORE indices are renumbered
    # (identity survives renumbering; the index does not).
    pinned_mic_name = device_name(sd, app._mic_device_id)

    # Drain and submit the sys VAD tail before the off-loop rebuild. Sys
    # only is intentional; the mic side is drained at the same boundary
    # below.
    if app._runtime_capture.resource_view.system is not None and not app._sys_muted:
        with contextlib.suppress(Exception):
            app._batch.device_rebuild_boundary(
                "sys", app._elapsed, app._runtime_capture.resource_view.system
            )

    # On loop: drain so the last buffered speech isn't lost when recorders
    # rebuild.
    if app._runtime_capture.resource_view.mic is not None and not app._mic_muted:
        with contextlib.suppress(Exception):
            app._runtime_capture.resource_view.mic.drain_to_silence()
    app._batch.reap()

    old_mic_recorder = app._runtime_capture.resource_view.mic
    old_sys_capture = app._runtime_capture.resource_view.system
    next_seg = app._current_segment + 1

    old_aec = app._runtime_capture.resource_view.aec
    mic_muted = app._mic_muted
    cfg = app._cfg
    aggregate_sample_rate = capture._aggregate_sample_rate(app)
    app._runtime_capture.update_resources(aec=None)
    refresh_preset_handle = None

    def build_recorders(*args, **kwargs):
        sample_rate = getattr(refresh_preset_handle, "sample_rate", None)
        return app._build_recorders_for_segment(
            *args,
            aggregate_sample_rate=sample_rate or aggregate_sample_rate,
            **kwargs,
        )

    _gap_id = f"topology-{time.monotonic_ns()}"
    app._plane.record_device_switch_gap("start", _gap_id)

    create_mic_tap_aggregate = app._factories.aggregate_factory
    destroy_mic_tap_aggregate = app._factories.destroy_aggregate_factory

    # Pre-import CoreAudio on the main loop so that
    # create_mic_tap_aggregate()'s worker-thread ``import CoreAudio``
    # is a cached no-op.  The first-time PyObjC init sequence
    # (objc._objc → Foundation → CoreAudio) must not run from a
    # non-main thread — it hits the "Reload of objc._objc detected"
    # guard in environments where PyObjC's native modules were never
    # loaded on the main thread (e.g. test runners without livekit).
    try:
        import CoreAudio  # noqa: F401
    except Exception:
        log.debug("CoreAudio pre-import failed — worker thread will retry")

    def _blocking():
        nonlocal refresh_preset_handle
        # Worker thread — blocking only. Deliberately stop every old
        # InputStream before minting the aggregate. Creating a fresh
        # aggregate can itself reinitialize PortAudio, so keeping raw-mic
        # continuity was never reliable; stopping first turns that cascade
        # into one deterministic, bounded capture gap.
        #
        # 1. Stop every old InputStream before minting the aggregate. A
        # failed stop is fail-closed: creation must not proceed while any
        # old stream may still be open. Attempt the remaining stops first
        # so one broken resource does not leave another one unclosed, then
        # propagate the first failure to the caller's error path.
        teardown_error: Exception | None = None
        for label, resource in (
            ("old AEC", old_aec),
            ("old mic", old_mic_recorder),
        ):
            if resource is None:
                continue
            try:
                resource.stop()
            except Exception as exc:
                log.exception("Failed to stop %s before aggregate creation", label)
                if teardown_error is None:
                    teardown_error = exc
        if teardown_error is not None:
            raise teardown_error

        # The aggregate-backed writer stays alive until _done installs the
        # replacement holder target; it is swapped and stopped by the
        # existing fence below.

        # 3. Build the mic+tap aggregate with zero open InputStreams. The
        #     fresh aggregate UUID survives the cycle and the preset handle
        #     bypasses EchoCancelledCapture's own aggregate creation,
        #     avoiding a second aggregate that would trigger another
        #     PortAudio reinit and kill the just-reopened streams (CV-2).
        preset_handle = None
        try:
            preset_handle = create_mic_tap_aggregate()
        except Exception:
            log.exception("Mic+tap aggregate creation failed")
            # CR-4: create_mic_tap_aggregate() internalizes most cleanup
            # on failure. The handle is None here (the assignment above
            # never executed), so this is a defensive no-op — but it
            # matches the analogous cleanup path below at the
            # refresh_devices failure site.
            with contextlib.suppress(Exception):
                destroy_mic_tap_aggregate(preset_handle)
            preset_handle = None
        refresh_preset_handle = preset_handle

        # 4. Refresh devices, skipping the later PortAudio reinit when we have
        #     a fresh handle to reuse (the aggregate was just created above
        #     with a unique UUID — PortAudio doesn't need to re-enumerate).
        #     skip_reinit only suppresses the later refresh reinitialization
        #     and never protected the raw mic from the creation-time
        #     reinitialization.
        #     PM-1/CR-1: a failed PortAudio re-init inside refresh_devices()
        #     must propagate (via `_run_teardown_off_loop`'s except-clause) to
        #     `_err`, not `_done`, so `_ca_device_count` is left at its stale
        #     value and the next tick retries (INV-6).
        try:
            refresh_result = refresh_devices(
                # These streams were stopped above before aggregate creation.
                # Pass None so refresh_devices cannot stop them twice; the
                # tee writer was intentionally left alive and is swapped on
                # the loop before its off-loop stop below.
                old_mic_recorder=None,
                old_sys_capture=None,
                pinned_mic_name=pinned_mic_name,
                next_seg=next_seg,
                build_recorders=build_recorders,
                skip_reinit=preset_handle is not None,
            )
        except Exception:
            # CR-4: if refresh_devices() failed after we acquired a preset
            # handle, clean it up so it doesn't leak.
            if preset_handle is not None:
                with contextlib.suppress(Exception):
                    destroy_mic_tap_aggregate(preset_handle)
            raise

        # 5. CV-2: if aggregate creation failed (preset_handle is None)
        #     and streams are already live from refresh_devices, do NOT let
        #     _build_fresh_aec fall through to
        #     EchoCancelledCapture.start()'s own internal aggregate retry —
        #     that would create a second aggregate and trigger a PortAudio
        #     reinit that kills the just-reopened streams. Leave AEC None
        #     this cycle; _recover_aec_if_dead will detect and recover.
        if preset_handle is None:
            return refresh_result, None

        fresh_aec = capture_aec.build_fresh_aec(
            None,
            cfg,
            mic_muted,
            mic_tap_handle=preset_handle,
            far_sink_holder=app._runtime_capture.resource_view.aggregate,
            aec_factory=app._factories.aec_factory,
        )
        return refresh_result, fresh_aec

    transaction = DeviceRebuildTransaction(
        prepare=_blocking,
        resources=lambda payload: (
            payload[0].mic_recorder,
            payload[0].sys_capture,
            payload[1],
        ),
        label="topology refresh",
    )

    def _done(payload: tuple) -> None:
        result, fresh_aec = payload
        outcome = "completed"
        try:
            mic_recorder = result.mic_recorder
            sys_capture = result.sys_capture

            # The post-rebuild epoch check and graph transfer are the one
            # commit point; reporting/baseline effects follow it.
            transaction.commit()

            if pinned_mic_name is not None:
                app._mic_device_id = result.new_mic_device_id

            app._runtime_capture.resource_view.session.append_event(
                {
                    "type": "audio_devices_refreshed",
                    "device_count": live_count,
                    "elapsed": app._elapsed,
                    "timestamp": datetime.now().isoformat(timespec="seconds"),
                }
            )

            # Bump the segment so the rebuilt recorders write fresh files.
            app._current_segment = next_seg
            app._runtime_capture.update_resources(
                mic=mic_recorder,
                system=sys_capture,
            )
            capture._remember_aggregate_sample_rate(app, refresh_preset_handle)
            app._plane.set_far_sink_target(sys_capture)
            app._plane.stop_replaced_sys_capture_off_loop(
                old_sys_capture,
                sys_capture,
                label="sync_audio_devices",
            )
            if fresh_aec is not None:
                app._runtime_capture.update_resources(aec=fresh_aec)
                capture._remember_aggregate_sample_rate(app, fresh_aec)
                app._stamp_aec_started("refresh")
                app._aec_policy.note_fresh_capture()
            if app._mic_muted and app._runtime_capture.resource_view.mic is not None:
                app._runtime_capture.resource_view.mic.pause()
            if app._sys_muted and app._runtime_capture.resource_view.system is not None:
                app._runtime_capture.resource_view.system.pause()
            app._batch.reset_windows(app._elapsed)

            # B.2/CR-1: re-baseline BOTH count and the app-excluded UID set
            # from a FRESH post-rebuild snapshot — NOT the pre-rebuild
            # live_count — AFTER installing fresh_aec above, so the
            # app-aggregate exclusion uses the NEW aggregate UID. The
            # rebuild mints a fresh aggregate UID; baselining the
            # app-excluded post-rebuild set is what stops the very next
            # poll from reading the app's OWN churn as an external swap and
            # looping forever.
            baseline = app._plane.snapshot_device_topology()
            app._runtime_capture.update_resources(topology=baseline)
            app._ca_device_count = None if baseline is None else baseline.count
            app._ca_device_uids = None if baseline is None else baseline.uids
        except Exception:
            outcome = "error"
            log.exception("Audio device refresh completion failed")
        finally:
            app._capture_busy = False
            app._plane.record_device_switch_gap("end", _gap_id, outcome=outcome)
            if on_refreshed is not None:
                on_refreshed()

    def _err(exc) -> None:
        outcome = "error"
        log.exception("Audio device refresh failed", exc_info=exc)
        # PM-1/CR-1: leave BOTH `_ca_device_count` and `_ca_device_uids` at
        # their stale values (do NOT re-baseline via
        # `_snapshot_device_topology` here) — the next staleness check sees
        # the count/UID mismatch again and retries. Advancing them here would
        # silently mark a failed PortAudio re-init as "refreshed",
        # suppressing further recovery attempts.
        app._capture_busy = False
        app._warn_transcript("Audio device refresh failed — will retry automatically")
        app._set_status("Audio device refresh failed", error=True)
        app._plane.record_device_switch_gap("end", _gap_id, outcome=outcome)
        if on_refreshed is not None:
            on_refreshed()

    _dispatch_rebuild_operation(
        app,
        OperationKind.TOPOLOGY_REFRESH,
        transaction,
        _done,
        _err,
        operation_id=f"topology-refresh-{time.monotonic_ns()}",
        label="sync_audio_devices",
    )
    return True


def _runtime_input_devices(app) -> object:
    import sounddevice as sd

    try:
        raw = sd.query_devices()
    except Exception as exc:
        raise RuntimeError("input device inventory is unavailable") from exc
    entries = [raw] if isinstance(raw, dict) else list(raw)
    return [
        {"id": index, "name": str(device.get("name", f"Device {index}"))}
        for index, device in enumerate(entries)
        if isinstance(device, dict)
        and int(device.get("max_input_channels", 0) or 0) > 0
        and index != app._sys_device_id
    ]


def runtime_switch_input(app, device_id: int) -> object:
    if app._capture_busy:
        raise RuntimeError("capture rebuild is busy")
    _switch_input_device_for_app(app, device_id)
    return {"device_id": device_id, "scheduled": True}


check_device_loss = _check_device_loss
switch_input_device_for_app = _switch_input_device_for_app
sync_audio_devices_if_stale = _sync_audio_devices_if_stale
runtime_input_devices = _runtime_input_devices
runtime_switch_input = runtime_switch_input
