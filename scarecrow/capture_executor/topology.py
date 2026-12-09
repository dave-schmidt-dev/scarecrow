"""Native topology observation and admitted capture graph refresh."""

from __future__ import annotations

import time

from scarecrow.capture_devices import DeviceRebuildTransaction, PreparedDeviceResources
from scarecrow.capture_lifecycle import OperationKind
from scarecrow.capture_resources import ResourceState
from scarecrow.devices.identity import external_device_count, self_excluded_uids
from scarecrow.runtime_protocol import RuntimeErrorCode

from .primitives import RuntimeCommandError, log


class TopologyMixin:
    """Refresh stale PortAudio indices through the existing capture lifecycle."""

    def _topology_identity(self):
        resources = (self._aec_capture, self._mic_tap_handle)
        uid = None
        device_id = None
        for resource in resources:
            if resource is None:
                continue
            uid = uid or getattr(resource, "aggregate_uid", None)
            handle = getattr(resource, "_handle", resource)
            value = getattr(handle, "aggregate_id", None)
            if isinstance(value, int):
                device_id = value
        return uid, device_id

    def _topology_poll_key(self):
        """Return the graph a topology reading belongs to, or None to skip.

        Caller holds ``self._lock``.
        """
        if not self._recording or self._paused or self._session is None:
            return None
        runtime = self._runtime
        if runtime is not None and runtime.lifecycle.active is not None:
            return None
        if self._resource_graph.quarantined():
            return None
        return (
            self._session,
            self._capture_generation,
            self._segment,
            self._topology_identity(),
        )

    def sync_audio_devices_if_stale(self) -> bool:
        """Observe count/UID changes and dispatch one actual native refresh."""
        from scarecrow import devices
        from scarecrow.devices.switching import device_name

        with self._lock:
            observed = self._topology_poll_key()
        if observed is None:
            return False
        # Enumeration can stall while devices churn; never hold the capture
        # lock across it. A graph change meanwhile discards the reading.
        topology = devices.snapshot_device_topology()
        if topology is None:
            return False
        with self._lock:
            if self._topology_poll_key() != observed:
                return False
            runtime = self._runtime
            uid, device_id = self._topology_identity()
            count = external_device_count(topology, device_id)
            uids = self_excluded_uids(topology, uid, device_id)
            if self._ca_baseline_session is not self._session:
                self._ca_device_count = self._ca_device_uids = None
                self._ca_baseline_session = self._session
            if self._ca_device_count is None:
                self._ca_device_count, self._ca_device_uids = count, uids
                return False
            uid_changed = (
                self._ca_device_uids is not None
                and uid is not None
                and uids != self._ca_device_uids
            )
            if count == self._ca_device_count and not uid_changed:
                return False
            if runtime is None:
                return False
            import sounddevice as sd

            # Capture identity while indices still refer to the old table.
            pinned_name = device_name(sd, self._mic_device_id)
            session = self._session
            self._runtime_status("Audio topology changed; refreshing devices")
            runtime.dispatch_capture_operation(
                OperationKind.TOPOLOGY_REFRESH,
                lambda token: self._refresh_topology_admitted(
                    token, topology, pinned_name, session=session
                ),
                operation_id=f"topology-refresh-{time.monotonic_ns()}",
                on_complete=lambda outcome: (
                    self._runtime_status(
                        f"Audio device refresh failed: {outcome.error}", error=True
                    )
                    if not outcome.ok
                    else self._runtime_status("Audio devices refreshed")
                ),
            )
            return True

    def _topology_retain(self, token, resource, name, error):
        if resource is not None:
            self.quarantine_resource(
                f"topology:{token.operation_id}:{name}",
                operation_id=token.operation_id,
                generation=token.generation,
                resource=resource,
                reason=str(error),
            )

    def _topology_stop_source(self, resource, *, token, name):
        """Require actual source termination before retiring dependent writers."""
        from scarecrow.aec_capture import EchoCancelledCapture
        from scarecrow.aec_capture.components import AECTerminalError
        from scarecrow.sys_audio import SystemAudioCapture
        from scarecrow.system_audio_terminal import SystemAudioTerminalError

        if resource is None:
            return
        try:
            if isinstance(resource, EchoCancelledCapture):
                outcome = resource.stop(deadline=token.deadline)
                if not outcome.ok:
                    raise AECTerminalError(outcome)
            elif isinstance(resource, SystemAudioCapture):
                resource.stop(deadline=token.deadline)
                outcome = resource.terminal_outcome
                if outcome is None:
                    raise RuntimeError("system archive termination proof missing")
                if (
                    not outcome.ok
                    or not outcome.file_closed
                    or not outcome.archive_complete
                ):
                    raise SystemAudioTerminalError(outcome)
            else:
                # Raw stop suppresses stream-close errors; prove that close first.
                stream = getattr(resource, "_stream", None)
                if stream is not None:
                    try:
                        stream.stop()
                        stream.close()
                    except Exception as error:
                        self._topology_retain(token, stream, f"{name}-stream", error)
                        raise
                    resource._stream = None
                resource.stop()
                if getattr(resource, "is_durably_closed", None) is False:
                    raise RuntimeError(f"{name} archive close is unproven")
        except Exception as error:
            self._topology_retain(token, resource, name, error)
            raise

    def _refresh_topology_admitted(
        self, token, topology, pinned_mic_name, *, session=None
    ):
        """Stop old inputs, build one aggregate, and atomically install its graph."""
        from scarecrow import devices
        from scarecrow.audio_tap_allocation import PartialTapAllocationError
        from scarecrow.devices.identity import find_input_index_by_name

        self._assert_hardware_open_admitted(token)
        with self._lock:
            session = self._session if session is None else session
            if not self._recording or self._paused or session is not self._session:
                raise RuntimeCommandError(
                    RuntimeErrorCode.STALE, "stale topology refresh session"
                )
            next_segment = self._segment + 1
            while (
                session.audio_path_for_segment(next_segment).exists()
                or session.audio_sys_path_for_segment(next_segment).exists()
            ):
                next_segment += 1
            old_mic, old_sys, old_aec = (
                self._audio_recorder,
                self._sys_capture,
                self._aec_capture,
            )
            holder = self._far_sink_holder
            raw_only = (
                old_aec is None
                and old_sys is None
                and self._mic_tap_handle is None
                and holder is None
                and not self._sys_audio
            )
            boundary = self._system_boundary
            cfg = self._default_cfg()
            batch = self._batch
        if batch is not None:
            drain = getattr(batch, "boundary_drain", None)
            if callable(drain):
                drain(self._stt_source(), old_sys, self.elapsed)
            reap = getattr(batch, "reap", None)
            if callable(reap):
                reap()
        # Load PyObjC before entering constructors on the worker when available.
        # Runtime startup already performs the initial aggregate import.
        fresh = {"mic": None, "sys": None, "aec": None, "handle": None}
        handle_transferred = False
        inputs_closed = False

        def cleanup(error):
            nonlocal handle_transferred
            self._tap_routing.clear_qualification()
            if not any(value is not None for value in fresh.values()):
                return
            # A failed source close keeps its tee and writer; no dependent retry.
            try:
                self._topology_stop_source(fresh["aec"], token=token, name="fresh-aec")
            except Exception as secondary:
                error.add_note(f"Fresh AEC cleanup failed: {secondary}")
                self._topology_retain(token, holder, "fresh-holder", error)
                self._topology_retain(token, boundary, "fresh-boundary", error)
                self._topology_retain(token, fresh["mic"], "fresh-mic", error)
                for name in ("sys", "handle"):
                    self._topology_retain(token, fresh[name], f"fresh-{name}", error)
                return
            for name in ("mic", "sys"):
                try:
                    self._topology_stop_source(
                        fresh[name], token=token, name=f"fresh-{name}"
                    )
                except Exception as secondary:
                    error.add_note(f"Fresh {name} cleanup failed: {secondary}")
                    if name == "sys":
                        self._topology_retain(token, holder, "fresh-holder", secondary)
                        self._topology_retain(
                            token, boundary, "fresh-boundary", secondary
                        )
                        return
            if holder is not None:
                holder.target = None
            if fresh["handle"] is not None and not handle_transferred:
                try:
                    if (
                        self._factories.destroy_aggregate_factory(fresh["handle"])
                        is False
                    ):
                        raise RuntimeError("aggregate destruction is unproven")
                except Exception as secondary:
                    error.add_note(f"Fresh aggregate cleanup failed: {secondary}")
                    self._topology_retain(
                        token, fresh["handle"], "fresh-handle", secondary
                    )

        def prepare():
            nonlocal handle_transferred, inputs_closed
            self._tap_routing.clear_qualification()
            # Keep the stable far tee pointing at its old writer until the
            # producing AEC proves termination. A failed close blocks all opens.
            try:
                self._topology_stop_source(old_aec, token=token, name="old-aec")
            except Exception as error:
                for name, resource in (
                    ("old-sys", old_sys),
                    ("holder", holder),
                    ("boundary", boundary),
                ):
                    self._topology_retain(token, resource, name, error)
                raise
            try:
                self._topology_stop_source(old_sys, token=token, name="old-sys")
            except Exception as error:
                for name, resource in (("holder", holder), ("boundary", boundary)):
                    self._topology_retain(token, resource, name, error)
                try:
                    self._topology_stop_source(old_mic, token=token, name="old-mic")
                except Exception as secondary:
                    error.add_note(f"Independent raw close failed: {secondary}")
                raise
            self._topology_stop_source(old_mic, token=token, name="old-mic")
            if holder is not None:
                holder.target = None
            if boundary is not None:
                boundary.quiesce("topology_refresh", deadline=token.deadline)
            inputs_closed = True
            self._assert_hardware_open_admitted(token)
            if not raw_only:
                mic_uid = self._selected_mic_uid(pinned_mic_name)
                try:
                    fresh["handle"] = (
                        self._aggregate_factory(mic_uid=mic_uid)
                        if mic_uid
                        else self._aggregate_factory()
                    )
                except PartialTapAllocationError as error:
                    self._topology_retain(
                        token, error.allocation, "partial-allocation", error
                    )
                    self._topology_retain(token, error, "partial-error", error)
                    raise
                self._assert_hardware_open_admitted(token, resource=fresh["handle"])
                if fresh["handle"] is None:
                    raise RuntimeError("topology aggregate creation failed")
            import sounddevice as sd

            device_id = (
                find_input_index_by_name(sd, pinned_mic_name)
                if pinned_mic_name is not None
                else None
            )
            self._assert_hardware_open_admitted(token)
            fresh["mic"] = self._recorder_factory(
                output_path=session.audio_path_for_segment(next_segment),
                sample_rate=cfg.RECORDING_SAMPLE_RATE,
                device=device_id,
                cfg=cfg,
            )
            self._assert_hardware_open_admitted(token, resource=fresh["mic"])
            sample_rate = int(
                getattr(fresh["handle"], "sample_rate", None)
                or cfg.RECORDING_SAMPLE_RATE
            )
            if self._sys_audio:
                path = session.audio_sys_path_for_segment(next_segment)
                if path.exists():
                    raise RuntimeError("topology system segment already exists")
                self._assert_hardware_open_admitted(token)
                fresh["sys"] = self._sys_capture_factory(
                    output_path=path, sample_rate=sample_rate
                )
                self._assert_hardware_open_admitted(token, resource=fresh["sys"])
                fresh["sys"]._gain = cfg.SYS_GAIN
                if boundary is not None:
                    boundary.bind(
                        fresh["sys"],
                        generation=self._capture_generation,
                        segment=next_segment,
                        revision=self._preferences_store.snapshot().revision,
                    )
                    # Only the legacy injected-provenance fixture is re-proved
                    # here. Owner-admitted intake (provenance None) has no
                    # producer proof to read: the bound boundary stays fenced
                    # (known False, intake revoked) until the post-commit
                    # routing refresh re-admits the fresh system source.
                    proof = boundary.fresh_proof()
                    resumed = proof is not None and boundary.resume(proof)
                    if boundary.provenance is not None and not resumed:
                        raise RuntimeCommandError(
                            RuntimeErrorCode.UNAVAILABLE,
                            "fresh topology system source proof unavailable",
                        )
                self._start_controlled_source(fresh["sys"], "sys")
                if holder is not None:
                    holder.target = fresh["sys"].ingest_frames
            if not raw_only:
                self._assert_hardware_open_admitted(token)
                fresh["aec"] = self._make_aec(fresh["handle"], mic_uid)
                handle_transferred = fresh["aec"] is not None
                self._assert_hardware_open_admitted(token, resource=fresh["aec"])
                if fresh["aec"] is None:
                    raise RuntimeError("topology AEC construction failed")
                self._start_controlled_source(fresh["aec"], "aec")
            self._start_controlled_source(fresh["mic"], "mic")
            return PreparedDeviceResources(
                fresh["mic"],
                fresh["sys"],
                fresh["aec"],
                device_id=device_id,
                topology=sample_rate,
            )

        # Cleanup is explicit rather than transaction rollback's best-effort
        # closer: exact failed handles remain in the resource quarantine.
        transaction = DeviceRebuildTransaction(
            prepare=prepare, resources=lambda _: (), label="native topology refresh"
        )
        try:
            result = transaction.prepare()
            with self._lock:
                self._assert_hardware_open_admitted(token)
                if not self._recording or session is not self._session or self._paused:
                    raise RuntimeCommandError(
                        RuntimeErrorCode.STALE, "stale topology result"
                    )
                self._audio_recorder, self._sys_capture, self._aec_capture = (
                    result.mic_recorder,
                    result.sys_capture,
                    result.aec_capture,
                )
                self._mic_tap_handle = None
                self._mic_device_id = result.device_id
                self._aggregate_sample_rate = result.topology
                self._segment = next_segment
                transaction.commit()
                if result.aec_capture is not None:
                    self._aec_policy.note_fresh_capture()
                    self._stamp_aec_started("topology_refresh")
                self._reset_liveness()
                self._sync_resource_projection(state=ResourceState.LIVE)
                live = devices.snapshot_device_topology() or topology
                uid, device_id = self._topology_identity()
                self._ca_device_count = external_device_count(live, device_id)
                self._ca_device_uids = self_excluded_uids(live, uid, device_id)
                self._ca_baseline_session = session
                session.append_event(
                    {
                        "type": "audio_devices_refreshed",
                        "device_count": self._ca_device_count,
                        "elapsed": self.elapsed,
                    }
                )
            if result.aec_capture is not None:
                # The fresh AEC's aggregate was qualified in ``_make_aec``; a
                # saved Only/Except filter must now be re-applied to it.
                self._request_routing_refresh_if_qualified()
            if pinned_mic_name is not None and result.device_id is None:
                # Only after commit: a rolled-back refresh never fell back.
                # _mic_device_id is now None, so capture stays on the default
                # even when the chosen mic returns; the owner must reselect it.
                self._runtime_status(
                    f"Selected microphone {pinned_mic_name!r} is not available; "
                    "recording from the default input. Select it again when it "
                    "is reconnected.",
                    warning=True,
                )
            return True
        except Exception as error:
            if not transaction.committed:
                cleanup(error)
                with self._lock:
                    if self._resource_graph.quarantined():
                        self._audio_recorder = fresh["mic"] or old_mic
                        self._sys_capture = fresh["sys"] or old_sys
                        self._aec_capture = fresh["aec"] or old_aec
                        self._mic_tap_handle = (
                            fresh["handle"] if not handle_transferred else None
                        )
                        self._sync_resource_projection(state=ResourceState.QUARANTINED)
                    elif inputs_closed:
                        self._audio_recorder = self._sys_capture = self._aec_capture = (
                            None
                        )
                        self._mic_tap_handle = None
                        if holder is not None:
                            holder.target = None
                        self._sync_resource_projection()
            log.exception("Native topology refresh failed; baseline retained")
            raise
