"""Full PortAudio device-table refresh when the audio topology has gone stale."""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable
from datetime import datetime

from scarecrow import audio_plane, capture, capture_aec
from scarecrow import devices as _devices_facade
from scarecrow.capture_devices import DeviceRebuildTransaction
from scarecrow.capture_lifecycle import OperationKind, _dispatch_rebuild_operation

from . import switching
from .identity import log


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
    live_topo = _devices_facade.snapshot_device_topology()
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
    pinned_mic_name = switching.device_name(sd, app._mic_device_id)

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
            refresh_result = switching.refresh_devices(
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


sync_audio_devices_if_stale = _sync_audio_devices_if_stale
