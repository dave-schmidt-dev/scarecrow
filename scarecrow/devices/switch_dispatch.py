"""App-facing input-switch dispatch plus the runtime device-list/switch adapters."""

from __future__ import annotations

import contextlib
import time
from datetime import datetime

from scarecrow import capture, capture_aec
from scarecrow import devices as _devices_facade
from scarecrow.capture_devices import DeviceRebuildTransaction
from scarecrow.capture_lifecycle import OperationKind, _dispatch_rebuild_operation

from .identity import log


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
            switch_result = _devices_facade.switch_input_device(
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
            actual_device_id = _devices_facade.start_input_device(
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
    _devices_facade._switch_input_device_for_app(app, device_id)
    return {"device_id": device_id, "scheduled": True}


switch_input_device_for_app = _switch_input_device_for_app


runtime_input_devices = _runtime_input_devices
