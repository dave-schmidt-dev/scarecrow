"""Mute/gain/device-inventory control and input-switch preparation."""

from __future__ import annotations

import contextlib
import time
from collections.abc import Mapping
from concurrent.futures import Future
from dataclasses import replace

from scarecrow.capture_devices import DeviceRebuildTransaction
from scarecrow.capture_lifecycle import OperationKind, OperationToken
from scarecrow.capture_resources import ResourceState
from scarecrow.runtime_protocol import RuntimeErrorCode

from .controls import active_input_device_id
from .primitives import RuntimeCommandError, _PreparedInputSwitch


class DeviceControlMixin:
    """Mute/gain/device-inventory control and input-switch preparation."""

    def force_flush(self) -> object:
        """Drain both active VAD windows and fsync the canonical JSONL."""
        with self._lock:
            if not self._recording or self._session is None:
                raise RuntimeCommandError(
                    RuntimeErrorCode.INVALID_STATE, "capture is not active"
                )
            batch = self._batch
            mic = self._stt_source()
            system = self._sys_capture
            elapsed = self.elapsed
            if batch is not None:
                boundary_drain = getattr(batch, "boundary_drain", None)
                if callable(boundary_drain):
                    boundary_drain(mic, system, elapsed, check_busy=True)
                else:
                    batch.pause_drain(mic, system, elapsed)
            self._session.force_flush()
        return {"elapsed": elapsed}

    @staticmethod
    def _validate_source(source: str) -> str:
        if source not in {"mic", "sys"}:
            raise ValueError("source must be 'mic' or 'sys'")
        return source

    def set_muted(self, source: str, muted: bool) -> object:
        """Record command failure without claiming successful application."""
        source = self._validate_source(source)
        if type(muted) is not bool:
            raise ValueError("muted must be a boolean")
        with self._controls_lock:
            self._desired_mutes[source] = muted
            try:
                result = self._set_muted_impl(source, muted)
            except Exception:
                self._control_errors[f"{source}_mute"] = "mute application failed"
                raise
            self._control_errors.pop(f"{source}_mute", None)
            return result

    def _set_muted_impl(self, source: str, muted: bool) -> object:
        source = self._validate_source(source)
        with self._lock:
            if not self._recording or self._session is None:
                raise RuntimeCommandError(
                    RuntimeErrorCode.INVALID_STATE, "capture is not active"
                )
            if not muted and not self._paused:
                self._assert_hardware_open_admitted()
            resource = self._audio_recorder if source == "mic" else self._sys_capture
            if resource is None:
                raise RuntimeCommandError(
                    RuntimeErrorCode.UNAVAILABLE, f"{source} capture is unavailable"
                )
            setattr(self, f"_{source}_muted", bool(muted))
            paused = self._paused
            if muted and not paused:
                drain_source = self._stt_source() if source == "mic" else resource
                if self._batch is not None:
                    # A mute is a hard capture boundary: retain the buffered
                    # pre-mute speech through the same submit path as pause,
                    # scoped to the source being muted.
                    self._batch.pause_drain(
                        drain_source if source == "mic" else None,
                        resource if source == "sys" else None,
                        self.elapsed,
                    )
                else:
                    drain = getattr(drain_source, "drain_buffer", None)
                    if callable(drain):
                        drain()
                if source == "mic":
                    self._pending_raw_flush = False
                    self._pending_raw_boundary_ns = None
                    self._pending_raw_handoff_drain = None
            if not paused:
                action = getattr(resource, "pause" if muted else "resume", None)
                if callable(action):
                    action()
                    if not muted:
                        self._assert_hardware_open_admitted(resource=resource)
                aec_action = getattr(
                    self._aec_capture, "pause" if muted else "resume", None
                )
                if callable(aec_action):
                    aec_action(mic=source == "mic", far=source == "sys")
            self._reset_liveness(source, "aec")
            if source == "mic" and not muted:
                self._stamp_aec_started("unmute")
            self._session.append_event(
                {
                    "type": "mute" if muted else "unmute",
                    **self._event_provenance("native"),
                    "source": source,
                }
            )
        return {"source": source, "muted": bool(muted)}

    def set_gain(self, source: str, preset: str) -> object:
        """Use the existing gain path and report its authoritative outcome."""
        source = self._validate_source(source)
        if preset not in ("low", "normal", "high"):
            raise ValueError("gain preset must be low, normal, or high")
        with self._controls_lock:
            try:
                result = self._set_gain_impl(source, preset)
            except Exception:
                self._control_errors[f"{source}_gain"] = "gain application failed"
                raise
            self._applied_gains[source] = result["gain"]
            self._control_errors.pop(f"{source}_gain", None)
            return result

    def _set_gain_impl(self, source: str, preset: str) -> object:
        source = self._validate_source(source)
        presets = {"low": 0.5, "normal": 1.0, "high": 2.0}
        if preset not in presets:
            raise ValueError("gain preset must be low, normal, or high")
        with self._lock:
            if not self._recording or self._session is None:
                raise RuntimeCommandError(
                    RuntimeErrorCode.INVALID_STATE, "capture is not active"
                )
            cfg = self._default_cfg()
            setattr(cfg, "MIC_GAIN" if source == "mic" else "SYS_GAIN", presets[preset])
            if source == "sys" and self._sys_capture is not None:
                self._sys_capture._gain = presets[preset]
            self._session.append_event(
                {
                    "type": "input_gain",
                    **self._event_provenance("native"),
                    "source": source,
                    "preset": preset,
                    "gain": presets[preset],
                }
            )
        return {"source": source, "preset": preset, "gain": presets[preset]}

    def input_devices(self) -> object:
        provider = self._device_provider
        if provider is None:
            import sounddevice as sd

            provider = sd.query_devices
        try:
            raw = provider()
        except Exception as exc:
            raise RuntimeCommandError(
                RuntimeErrorCode.UNAVAILABLE, "input device inventory is unavailable"
            ) from exc
        entries = [raw] if isinstance(raw, Mapping) else list(raw)
        devices = [
            {"id": index, "name": str(device.get("name", f"Device {index}"))}
            for index, device in enumerate(entries)
            if isinstance(device, Mapping)
            and int(device.get("max_input_channels", 0) or 0) > 0
        ]
        active_device_id = active_input_device_id(self)
        return {"devices": devices, "active_device_id": active_device_id}

    def _input_device_entries(self) -> list[Mapping[str, object]]:
        """Return the inventory rows for internal validation and switching."""
        inventory = self.input_devices()
        if isinstance(inventory, Mapping):
            raw_devices = inventory.get("devices", [])
        else:
            raw_devices = inventory
        return [item for item in raw_devices if isinstance(item, Mapping)]

    def switch_input(self, device_id: int) -> object:
        """Switch the mic through the shared lifecycle admission seam."""
        token = self.current_operation_token
        if token is None and self._runtime is not None:
            handle = self._runtime.dispatch_capture_operation(
                OperationKind.DEVICE_SWITCH,
                lambda admitted: self._switch_input_admitted(device_id, admitted),
                operation_id=f"device-switch-{time.monotonic_ns()}",
                metadata={"device_id": device_id},
            )
            outcome = handle.wait(timeout=32.0)
            if not outcome.ok:
                try:
                    code = RuntimeErrorCode(
                        outcome.error_code or RuntimeErrorCode.CAPTURE_FAILURE.value
                    )
                except ValueError:
                    code = RuntimeErrorCode.CAPTURE_FAILURE
                raise RuntimeCommandError(
                    code, outcome.error or "input device switch failed"
                )
            return outcome.result
        if token is None:
            raise RuntimeError("input device switch requires lifecycle admission")
        return self._switch_input_admitted(device_id, token)

    def _switch_input_admitted(self, device_id: int, token: OperationToken) -> object:
        """Prepare and commit a device switch under one lifecycle lease."""
        self._assert_hardware_open_admitted(token)
        with self._lock:
            if not self._recording or self._session is None:
                raise RuntimeCommandError(
                    RuntimeErrorCode.INVALID_STATE, "capture is not active"
                )
            devices = self._input_device_entries()
            if not any(item["id"] == device_id for item in devices):
                raise RuntimeCommandError(
                    RuntimeErrorCode.UNAVAILABLE, "input device is unavailable"
                )
        transaction = DeviceRebuildTransaction(
            prepare=lambda: self._input_switcher(device_id),
            resources=lambda result: (
                (result.mic_recorder, result.aec_capture)
                if isinstance(result, _PreparedInputSwitch)
                else ()
            ),
            label="input device switch",
        )
        result = transaction.prepare()
        try:
            with self._lock:
                self._assert_hardware_open_admitted(token)
                lease = self._runtime.lifecycle.active if self._runtime else None
                if lease is None or lease.token.operation_id != token.operation_id:
                    raise RuntimeCommandError(
                        RuntimeErrorCode.STALE, "stale input switch result"
                    )
                transaction.commit()
                if isinstance(result, _PreparedInputSwitch):
                    self._audio_recorder = result.mic_recorder
                    self._aec_capture = result.aec_capture
                    if result.aec_capture is not None:
                        self._aec_policy.note_fresh_capture()
                    self._stamp_aec_started("input_switch")
                    self._reset_liveness("mic", "aec")
                    self._segment += 1
                    device_id = result.actual_device_id
                    self._mic_device_id = device_id
                    self._sync_resource_projection(state=ResourceState.LIVE)
                self._session.append_event(
                    {
                        "type": "input_device_changed",
                        "device_id": device_id,
                        **self._event_provenance("native"),
                    }
                )
            if (
                isinstance(result, _PreparedInputSwitch)
                and result.aec_capture is not None
            ):
                # The fresh AEC allocated its own aggregate while starting.
                self._requalify_allocated_tap(result.aec_capture)
            return {
                "device_id": device_id,
                "generation": token.generation,
                "result": result,
            }
        except BaseException:
            committed = transaction.committed
            transaction.rollback()  # stops the fresh AEC before any restore
            if not committed and isinstance(result, _PreparedInputSwitch):
                self._restore_input_switch(result)
            raise

    @staticmethod
    def _wait_for_callback_and_suspend(capture: object) -> None:
        """Wait up to 0.5 s for first callback, then suspend the stream."""
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            if getattr(capture, "has_received_callback", False):
                break
            time.sleep(0.01)
        suspend = getattr(capture, "suspend_stream", None)
        if callable(suspend):
            with contextlib.suppress(Exception):
                suspend()

    def _restore_retired_aec(self, old_aec: object | None) -> None:
        """Restart the AEC a failed switch stopped; surface it if it stays dead.

        Called only after the replacement AEC is stopped, so two aggregates
        are never live at once. The capture keeps its pause flags across
        stop/start, so its prior mute configuration is preserved.
        """
        if old_aec is None:
            return
        try:
            self._assert_hardware_open_admitted()
            old_aec.start()
            self._assert_hardware_open_admitted(resource=old_aec)
            alive = bool(getattr(old_aec, "is_alive", False))
        except Exception:
            alive = False
        if alive:
            with self._lock:
                self._stamp_aec_started("switch_rollback")
                self._reset_liveness("aec")
                paused = self._paused
            if paused:
                self._wait_for_callback_and_suspend(old_aec)
            # Stop dropped the old aggregate; the restart allocated a new one.
            self._requalify_allocated_tap(old_aec)
            return
        self._runtime_status(
            "AEC unavailable: echo cancellation could not be restored after a "
            "failed input switch; continuing with raw mic",
            warning=True,
        )

    def _restore_input_switch(self, result: _PreparedInputSwitch) -> None:
        """Restore AEC first, after replacement teardown, then reopen the raw mic.

        This order keeps two aggregates from ever being live together and keeps
        the raw input stream closed while the original AEC rebuilds its aggregate.
        """
        from scarecrow import devices

        self._restore_retired_aec(result.retired_aec)
        if result.retired_recorder is None:
            return
        recorder = None
        try:
            self._assert_hardware_open_admitted()
            with self._lock:
                session = self._session
                cfg = self._default_cfg()
                muted = self._mic_muted or self._paused
                # Reserve before start: even a failed open can register its asset.
                self._segment = result.restore_segment
            recorder = self._recorder_factory(
                output_path=session.audio_path_for_segment(result.restore_segment),
                sample_rate=cfg.RECORDING_SAMPLE_RATE,
                device=result.original_device_id,
                cfg=cfg,
            )
            self._bind_mic_clock(recorder, session, cfg, segment=result.restore_segment)
            self._assert_hardware_open_admitted()
            opened = devices.start_input_device(
                recorder,
                mic_muted=muted,
                device_id=result.original_device_id,
                device_name=result.original_device_name,
            )
            with self._lock:
                self._assert_hardware_open_admitted(resource=recorder)
                self._audio_recorder = recorder
                if self._mic_device_id is not None:
                    self._mic_device_id = opened
                self._reset_liveness("mic")
                self._sync_resource_projection(state=ResourceState.LIVE)
        except Exception as error:
            if recorder is not None:
                with contextlib.suppress(Exception):
                    recorder.stop()
            self._runtime_status(
                f"Backup mic restore failed after the input switch: {error}",
                warning=True,
            )

    def _discard_prepared_switch(self, result: object) -> None:
        self._tap_routing.clear_qualification()
        if not isinstance(result, _PreparedInputSwitch):
            return
        for resource in (result.aec_capture, result.mic_recorder):
            stop = getattr(resource, "stop", None)
            if callable(stop):
                with contextlib.suppress(Exception):
                    stop()

    def _prepare_input_switch(self, device_id: int) -> _PreparedInputSwitch:
        """Build and start a real replacement mic/AEC pair for production."""
        from scarecrow import devices

        self._assert_hardware_open_admitted()
        with self._lock:
            session = self._session
            old_recorder = self._audio_recorder
            old_aec = self._aec_capture
            requires_aec = (
                old_aec is not None
                or self._sys_audio
                or self._sys_capture is not None
                or self._mic_tap_handle is not None
                or self._far_sink_holder is not None
            )
            batch = self._batch
            next_segment = self._segment + 1
            mic_muted = self._mic_muted
            paused = self._paused
            cfg = self._default_cfg()
        if session is None:
            raise RuntimeCommandError(
                RuntimeErrorCode.UNAVAILABLE, "microphone capture is unavailable"
            )
        names = {item["id"]: str(item["name"]) for item in self._input_device_entries()}
        device_name = names.get(device_id)
        original_device_id = active_input_device_id(self)
        prepared = _PreparedInputSwitch(
            None,
            None,
            device_id,
            retired_aec=old_aec,
            original_device_id=original_device_id,
            original_device_name=names.get(original_device_id),
            restore_segment=next_segment,
        )
        pre_futures: list[Future[str | None]] = []
        if batch is not None:
            reap = getattr(batch, "reap", None)
            if callable(reap):
                reap()
            pending = getattr(batch, "pending", None)
            if callable(pending):
                pre_futures = list(pending())
        # Stop the old AEC before the replacement aggregate exists; a failed
        # or stale switch restarts it (``_restore_retired_aec``).
        self._tap_routing.clear_qualification()
        if old_aec is not None:
            old_aec.stop()

        def clocked_recorder_factory(**kwargs):
            # The switcher calls the factory only after the old recorder stops.
            prepared.retired_recorder = old_recorder
            recorder = self._factories.recorder_factory(**kwargs)
            self._bind_mic_clock(recorder, session, cfg, segment=next_segment)
            return recorder

        new_recorder = fresh_aec = None
        try:
            self._assert_hardware_open_admitted()
            if old_recorder is None:
                # A failed segment reopen leaves no raw archive recorder to hand
                # to the normal switch worker. Constructing the replacement here
                # keeps DEVICE_SWITCH as the recovery path for that live session.
                new_recorder = self._recorder_factory(
                    output_path=session.audio_path_for_segment(next_segment),
                    sample_rate=cfg.RECORDING_SAMPLE_RATE,
                    device=device_id,
                    cfg=cfg,
                )
                self._bind_mic_clock(new_recorder, session, cfg, segment=next_segment)
            else:
                result = self._factories.input_switcher(
                    new_mic_path=session.audio_path_for_segment(next_segment),
                    device_id=device_id,
                    device_name=device_name,
                    cfg=cfg,
                    mic_muted=mic_muted,
                    pre_futures=pre_futures,
                    old_recorder=old_recorder,
                    start_recorder=False,
                    require_old_stop=True,
                    factories=replace(
                        self._factories, recorder_factory=clocked_recorder_factory
                    ),
                )
                new_recorder = result.mic_recorder
            if new_recorder is not None:
                prepared.restore_segment = next_segment + 1
            self._assert_hardware_open_admitted(resource=new_recorder)
            fresh_aec = self._make_aec(None, self._selected_mic_uid(device_name))
            self._assert_hardware_open_admitted(resource=fresh_aec)
            if fresh_aec is None:
                if requires_aec:
                    raise RuntimeCommandError(
                        RuntimeErrorCode.UNAVAILABLE,
                        "Replacement AEC is unavailable for the owned capture graph",
                    )
            else:
                # Flags go on before start so a paused or muted source never
                # reaches the replacement's first callbacks.
                if paused:
                    fresh_aec.pause(mic=True, far=True)
                elif mic_muted:
                    fresh_aec.pause(mic=True, far=False)
                fresh_aec.start()
                self._assert_hardware_open_admitted(resource=fresh_aec)
                if paused:
                    self._wait_for_callback_and_suspend(fresh_aec)
            prepared.actual_device_id = devices.start_input_device(
                new_recorder,
                mic_muted=mic_muted or paused,
                device_id=device_id,
                device_name=device_name,
            )
            self._assert_hardware_open_admitted(resource=new_recorder)
        except BaseException:
            prepared.mic_recorder = new_recorder
            prepared.aec_capture = fresh_aec
            self._discard_prepared_switch(prepared)
            self._restore_input_switch(prepared)
            raise
        prepared.mic_recorder = new_recorder
        prepared.aec_capture = fresh_aec
        return prepared
