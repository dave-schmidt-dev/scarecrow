"""Device-loss detection and recovery dispatch."""

from __future__ import annotations

import contextlib
import time

from scarecrow.capture_devices import DeviceRebuildTransaction
from scarecrow.capture_lifecycle import OperationKind, _dispatch_rebuild_operation

from .identity import log
from .topology_refresh import _sync_audio_devices_if_stale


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


check_device_loss = _check_device_loss
