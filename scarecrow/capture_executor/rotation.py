"""Poll loop and segment rotation."""

from __future__ import annotations

import time
from dataclasses import replace

from scarecrow import thread_priority
from scarecrow.capture_lifecycle import OperationKind, OperationToken
from scarecrow.capture_resources import ResourceState
from scarecrow.runtime_protocol import RuntimeErrorCode

from .primitives import (
    _ACTIVE_LEASE_LOG_INTERVAL,
    _SLOW_ACTIVE_LEASE,
    RuntimeCommandError,
    log,
)

# A failing poll step repeats every tick; report the first failure at once,
# then at most one summary line (and one warning) per interval.
_POLL_FAILURE_REPORT_INTERVAL = 30.0


class RotationMixin:
    """Poll loop and segment rotation."""

    def poll(self, elapsed: int | None = None) -> None:
        """Drive VAD batching, AEC recovery, and bounded live meters."""
        with self._lock:
            active = self._runtime.lifecycle.active if self._runtime else None
            if not self._recording:
                return
            # VAD/recovery work is fenced while a lifecycle operation owns the
            # capture lease (AEC recovery, rotation, device switch). The meter
            # must still fire at the poll cadence so the UI does not freeze.
            # Paused sessions also skip VAD but still emit explicit zero meters.
            vad_fenced = self._paused or active is not None
            if active is not None:
                age = max(0.0, self._monotonic() - active.token.admitted_at)
                kind = str(active.token.kind)
                now = self._monotonic()
                if age >= _SLOW_ACTIVE_LEASE and (
                    kind != self._last_active_lease_kind
                    or now - self._last_active_lease_log_at
                    >= _ACTIVE_LEASE_LOG_INTERVAL
                ):
                    log.warning(
                        "VAD polling held by active lifecycle: kind=%s age=%.3fs",
                        kind,
                        age,
                    )
                    self._last_active_lease_log_at = now
                    self._last_active_lease_kind = kind
            if not vad_fenced:
                now_elapsed = self.elapsed if elapsed is None else max(0, int(elapsed))
                self._elapsed = now_elapsed
                batch = self._batch
                mic = self._stt_source()
                if self._pending_raw_flush:
                    # The handoff tick submits the raw-only prefix below, then
                    # the next poll may drain the newer AEC buffer.
                    mic = None
                system = self._sys_capture
        if not vad_fenced and self.sync_audio_devices_if_stale():
            self._runtime_meter()
            return
        if not vad_fenced:
            if batch is not None:
                note_elapsed = getattr(batch, "note_live_elapsed", None)
                if not callable(note_elapsed):
                    implementation = getattr(batch, "_impl", None)
                    note_elapsed = getattr(implementation, "_note_live_elapsed", None)
                if callable(note_elapsed):
                    note_elapsed(now_elapsed)
                try:
                    batch.poll_drain(mic, system, now_elapsed)
                except Exception:
                    self._report_poll_failure(
                        "poll_drain",
                        "Live transcription hit an error; audio is still recording",
                    )
                try:
                    self._discard_raw_if_aec_alive()
                except Exception:
                    self._report_poll_failure("discard_raw")
            # Mirror TUI _check_segment_boundary: rotate at timed segment boundary.
            _should_rotate = False
            with self._lock:
                if self._recording and not self._paused and self._session is not None:
                    cfg = self._default_cfg()
                    seg_duration = cfg.SEGMENT_DURATION_SECONDS
                    if now_elapsed // seg_duration + 1 > self._segment:
                        _should_rotate = True
            if _should_rotate:
                self._rotate_segment(now_elapsed)
            self._monitor_capture_liveness()
        else:
            # Paused or lease-fenced: liveness checks wait, but the health
            # sidecar must stay fresh so readers can tell held from gone.
            self._observe_capture_held()
        # Publish before recovery: replacement/restart may wait on lifecycle
        # work or device resources, but the poll cadence must remain visible.
        self._runtime_meter()
        # Raw recovery owns the same lease as AEC recovery. Recheck admission
        # after monitoring, since another command can acquire it mid-poll.
        if (
            not vad_fenced
            and not self._recover_raw_if_dead()
            and (self._runtime is None or self._runtime.lifecycle.active is None)
        ):
            self.recover_aec_if_dead()

    def _recover_raw_if_dead(self) -> bool:
        """Admit one nonblocking raw-stream reconnect on the runtime worker."""
        with self._lock:
            if not self._recording or self._paused or self._mic_muted:
                return False
            runtime = self._runtime
            # A quarantined worker may still be reopening hardware after expiry.
            with self._terminal_condition:
                if any(
                    token.kind is OperationKind.RAW_DEVICE_RESTART
                    for token in self._operation_tokens.values()
                ):
                    return True
            if runtime is not None and runtime.lifecycle.active is not None:
                return False
            recorder = self._audio_recorder
            if recorder is None:
                return False
            reason = self._raw_restart_reason(recorder)
            if reason is None:
                return False
            self._raw_mic_healthy = False
            if runtime is None:
                key = "mic:recovery_unbound"
                message = "Raw mic recovery requires runtime lifecycle admission"
                if key not in self._liveness_alerts:
                    log.warning(message)
                self._liveness_event(key, message, error=True)
                return True
            session = self._session
            generation = self._capture_generation

            def completed(outcome) -> None:
                if not outcome.ok:
                    log.warning("Mic reconnect failed: %s", outcome.error)
                    self._runtime_status(
                        f"Mic reconnect failed: {outcome.error}", error=True
                    )
                elif outcome.result is True:
                    self._runtime_status("Mic reconnected")

            self._runtime_status(f"Mic reconnecting: {reason}", warning=True)
            self._raw_restart_pending = runtime.dispatch_capture_operation(
                OperationKind.RAW_DEVICE_RESTART,
                lambda token: self._restart_raw_admitted(
                    token, recorder, session, generation
                ),
                operation_id=f"raw-restart-{time.monotonic_ns()}",
                metadata={"reason": reason},
                on_complete=completed,
            )
            return True

    def _restart_raw_admitted(self, token, recorder, session, generation) -> bool:
        """Reopen only the admitted raw stream, retaining its archive writer."""
        self._assert_hardware_open_admitted(token)
        with self._controls_lock, self._lock:
            if not self._raw_restart_current(token, recorder, session, generation):
                raise RuntimeCommandError(
                    RuntimeErrorCode.STALE, "stale raw microphone restart"
                )
        # Hold neither state nor controls locks across a potentially slow open.
        # The lifecycle lease fences commands while status remains responsive.
        restart_error = None
        try:
            recorder.restart_stream()
        except Exception as exc:
            restart_error = exc
        with self._controls_lock, self._lock:
            if not self._raw_restart_current(token, recorder, session, generation):
                retired = (
                    self._audio_recorder is not recorder
                    or self._session is not session
                    or not self._recording
                )
                paused = self._paused or self._mic_muted
            else:
                if restart_error is not None:
                    raise restart_error
                self._reset_liveness("mic")
                self._raw_mic_healthy = None
                return True
        # An expired operation cannot leave a reopened stream admitting PCM.
        # Keep current capture intent intact so a later admitted retry can recover.
        error = restart_error or RuntimeCommandError(
            RuntimeErrorCode.STALE, "raw microphone restart became stale"
        )
        stream = recorder._stream
        try:
            if retired:
                # Separate the captured stream from writer finalization: stop()
                # suppresses stream-close failures and would lose its identity.
                recorder._stream = None
                try:
                    if stream is not None:
                        try:
                            stream.stop()
                        finally:
                            stream.close()
                finally:
                    recorder.stop()
            elif paused:
                recorder.pause()
            else:
                if stream is not None:
                    try:
                        stream.stop()
                    finally:
                        stream.close()
                    recorder._stream = None
        except Exception as cleanup_error:
            error.add_note(f"Stale raw-stream cleanup failed: {cleanup_error}")
            self.quarantine_resource(
                f"raw-restart-stream:{token.operation_id}",
                operation_id=token.operation_id,
                generation=token.generation,
                resource=stream,
                reason=str(cleanup_error),
            )
            log.warning("Stale raw-stream cleanup failed", exc_info=True)
            self._runtime_status(
                f"Stale mic reconnect cleanup failed: {cleanup_error}", error=True
            )
        raise error

    def _poll_loop(self) -> None:
        thread_priority.raise_current_thread_for_capture()
        interval = getattr(self._default_cfg(), "VAD_POLL_INTERVAL_MS", 250) / 1000
        while not self._stop_event.wait(max(0.05, float(interval))):
            # One unexpected error must not end live STT and meters for the
            # rest of the recording; the next tick retries.
            try:
                self.poll()
            except Exception:
                self._report_poll_failure(
                    "poll",
                    "Live capture monitoring hit an error; audio is still recording",
                )

    def _report_poll_failure(self, step: str, warning: str | None = None) -> None:
        """Log the current exception, rate-limited per ``step``.

        Called from an ``except`` block on the poll thread. The first failure
        logs with its traceback and emits ``warning``; repeats inside the
        report interval are only counted, then summarized on the next report.
        """
        failures = self.__dict__.setdefault("_poll_failures", {})
        now = time.monotonic()
        suppressed, last = failures.get(step, (0, float("-inf")))
        if now - last < _POLL_FAILURE_REPORT_INTERVAL:
            failures[step] = (suppressed + 1, last)
            return
        failures[step] = (0, now)
        log.exception(
            "Capture poll step %s failed (%d repeat(s) since the last report)",
            step,
            suppressed,
        )
        if warning is not None:
            try:
                self._runtime_status(warning, warning=True)
            except Exception:
                log.warning("Poll failure warning was not delivered", exc_info=True)

    def _rotate_segment(self, elapsed: int) -> None:
        """Admit one rotation and wait on the poll thread for its outcome."""
        if self._runtime is None:
            self._rotate_segment_transaction(elapsed)
            return
        handle = self._runtime.dispatch_capture_operation(
            OperationKind.ROTATION,
            lambda token: self._rotate_segment_transaction(elapsed, token=token),
            operation_id=f"rotation-{time.monotonic_ns()}",
            metadata={"elapsed": elapsed},
        )
        try:
            handle.wait(self._ROTATION_POLL_LIMIT / 10 + 2.0)
        except Exception:
            # The rotation reports its own outcome; the poll thread only waits.
            log.warning("Segment rotation wait failed", exc_info=True)

    def _rotate_segment_transaction(
        self,
        elapsed: int,
        *,
        token: OperationToken | None = None,
    ) -> None:
        """Rotate audio files at a timed segment boundary on the poll thread.

        Mirrors ``ScarecrowApp._rotate_segment`` / ``_finalize_rotation`` but
        runs synchronously on the poll thread (no Textual timer needed).
        Never rebuilds _aec_capture (TUI parity, app.py:1256-1366).
        """
        from scarecrow import capture as _capture
        from scarecrow.capture_rotation import RotationStaleError, RotationTransaction

        self._assert_hardware_open_admitted(token)
        # 1. Snapshot the committed graph under the executor state lock.
        with self._lock:
            if not self._recording or self._paused:
                return
            session = self._session
            if session is None:
                return
            generation = (
                token.generation if token is not None else self._capture_generation
            )
            old_mic = self._audio_recorder
            old_sys = self._sys_capture
            next_segment = self._segment + 1
            mic_device_id = self._mic_device_id
            aggregate_sample_rate = self._aggregate_sample_rate
            batch = self._batch
            far_sink_holder = self._far_sink_holder

        self._tap_routing.clear_qualification()
        try:
            log.info(
                "Rotating segment %d → %d at elapsed=%ds",
                self._segment,
                next_segment,
                elapsed,
            )

            # 2. Hard-drain the current audio buffers and submit for STT.
            if batch is not None:
                boundary_drain = getattr(batch, "boundary_drain", None)
                if callable(boundary_drain):
                    boundary_drain(self._stt_source(), old_sys, elapsed)

            # 3. Wait at most 10 s for transcription to finish. A stop()
            #    issued mid-wait releases the poll thread promptly; the
            #    commit below then discards the pair instead of installing
            #    it on a closed session.
            if batch is not None:
                announced = False
                for _ in range(self._ROTATION_POLL_LIMIT):
                    if batch.snapshot.active_count == 0 or self._stop_event.is_set():
                        break
                    if not announced:
                        # One bounded notice, not one per poll.
                        announced = True
                        self._runtime_status(f"Finishing segment {next_segment - 1}")
                    # Keep the surface live rather than silent for up to
                    # 10 s while the bounded flush waits (INV-1).
                    self._runtime_meter()
                    time.sleep(0.1)
                else:
                    log.warning(
                        "Rotation flush timed out after %ds",
                        self._ROTATION_POLL_LIMIT // 10,
                    )
                    self._runtime_status(
                        "Segment rotation flush timed out", warning=True
                    )
                reap = getattr(batch, "reap", None)
                if callable(reap):
                    reap()

            # 4. Build replacement recorders via shared worker.
            cfg = self._default_cfg()

            def build_recorders(next_seg: int, *, mic_device_id: int | None):
                self._assert_hardware_open_admitted(token)

                # Preserve the legacy keyword seams while routing every
                # native rotation through the shared segment builder.
                def guarded_system_factory(*, output_path, **kwargs):
                    self._assert_hardware_open_admitted(token)
                    # A sys-only resume can be ahead of the mic segment.
                    if output_path.exists():
                        raise ValueError("system segment already exists")
                    capture = self._sys_capture_factory(
                        output_path=output_path, **kwargs
                    )
                    from .source_clocks import bind_source_clock

                    bind_source_clock(self, capture, session, "sys", segment=next_seg)
                    self._assert_hardware_open_admitted(token, resource=capture)
                    return capture

                def guarded_recorder_factory(**kwargs):
                    self._assert_hardware_open_admitted(token)
                    recorder = self._recorder_factory(**kwargs)
                    self._bind_mic_clock(recorder, session, cfg, segment=next_seg)
                    self._assert_hardware_open_admitted(token, resource=recorder)
                    return recorder

                factories = replace(
                    self._factories,
                    recorder_factory=guarded_recorder_factory,
                    system_capture_factory=guarded_system_factory,
                )
                result = _capture.build_recorders_for_segment(
                    session,
                    cfg,
                    next_seg,
                    mic_device_id=mic_device_id,
                    sys_audio_enabled=(old_sys is not None),
                    aggregate_sample_rate=aggregate_sample_rate,
                    factories=factories,
                )
                return result.mic_recorder, result.sys_capture

            def rotation_worker(
                old_mic_recorder,
                old_sys_capture,
                next_seg,
                next_mic_device_id,
            ):
                return _capture.finalize_rotation_worker(
                    old_mic_recorder,
                    old_sys_capture,
                    build_recorders,
                    next_seg,
                    next_mic_device_id,
                )

            rotation = RotationTransaction(
                old_mic_recorder=old_mic,
                old_sys_capture=old_sys,
                worker=rotation_worker,
                next_segment=next_segment,
                mic_device_id=mic_device_id,
            )
            built = rotation.prepare()
            new_mic_recorder = built.mic_recorder
            new_sys_capture = built.sys_capture
            unavailable_sources = []
            if new_mic_recorder is None:
                unavailable_sources.append("microphone")
            if old_sys is not None and new_sys_capture is None:
                unavailable_sources.append("system audio")
            if unavailable_sources:
                self._runtime_status(
                    "Segment rotation reopened without "
                    f"{', '.join(unavailable_sources)}; input switching can "
                    "recover the microphone",
                    warning=True,
                )

            # 5. Under _lock, commit the swap if the generation is still valid
            #    and the session is still open. Anything that leaves this step
            #    without committing owns the recorders it built: a stale
            #    generation, a closed session, or a raise between the build and
            #    the swap (a boundary write against a directory a concurrent
            #    discard already moved). Stopping them here is what keeps a
            #    failed rotation from leaking an unreferenced segment writer.
            committed = False
            try:
                with self._lock:
                    self._assert_hardware_open_admitted(token)
                    current_operation = (
                        self._runtime.lifecycle.active if self._runtime else None
                    )
                    operation_current = token is None or (
                        current_operation is not None
                        and current_operation.token.operation_id == token.operation_id
                        and not current_operation.expired
                    )
                    if not operation_current or not self._recording:
                        log.info(
                            "Segment rotation result stale (generation %d, "
                            "recording=%s) — discarding install",
                            generation,
                            self._recording,
                        )
                        raise RotationStaleError("segment rotation lease is stale")

                    # Write segment boundary event BEFORE committing the bump.
                    session.write_segment_boundary(self._segment, elapsed)

                    # Commit: bump segment, swap recorders.
                    self._segment = next_segment
                    self._audio_recorder = new_mic_recorder
                    self._sys_capture = new_sys_capture
                    rotation.commit()
                    self._sync_resource_projection(state=ResourceState.LIVE)
                    committed = True
                    self._reset_liveness("mic", "sys")

                    # Re-target far sink holder.
                    if far_sink_holder is not None and new_sys_capture is None:
                        far_sink_holder.target = None
                        boundary = getattr(far_sink_holder, "boundary", None)
                        if boundary is not None:
                            boundary.close_system()
                    if far_sink_holder is not None and new_sys_capture is not None:
                        boundary = getattr(far_sink_holder, "boundary", None)
                        if boundary is not None:
                            boundary.quiesce("segment_rotation")
                            boundary.bind(
                                new_sys_capture,
                                generation=self._capture_generation,
                                segment=next_segment,
                                revision=boundary.revision,
                            )
                        far_sink_holder.target = new_sys_capture.ingest_frames
                        # Resume only on a fresh producer proof for the new
                        # segment; absent proof leaves the boundary fenced.
                        if boundary is not None:
                            proof = boundary.fresh_proof()
                            if proof is not None and proof.segment == next_segment:
                                boundary.resume(proof)
                            boundary.flush_events()

                    # Stop the old sys capture after the swap (the worker
                    # already stopped the old mic).
                    if old_sys is not None and old_sys is not new_sys_capture:
                        from scarecrow.sys_audio import SystemAudioCapture
                        from scarecrow.system_audio_terminal import (
                            SystemAudioTerminalError,
                        )

                        try:
                            if isinstance(old_sys, SystemAudioCapture):
                                old_sys.stop(
                                    deadline=(
                                        token.deadline
                                        if token is not None
                                        else self._terminal_deadline()
                                    )
                                )
                                outcome = old_sys.terminal_outcome
                                if outcome is None:
                                    raise RuntimeError(
                                        "rotated system archive proof missing"
                                    )
                                if (
                                    not outcome.ok
                                    or not outcome.file_closed
                                    or not outcome.archive_complete
                                ):
                                    raise SystemAudioTerminalError(outcome)
                            else:
                                # Explicit injected adapter seam; never retry TypeError.
                                old_sys.stop()
                                if getattr(old_sys, "is_durably_closed", None) is False:
                                    raise RuntimeError(
                                        "rotated system archive close is unproven"
                                    )
                        except Exception as error:
                            self.quarantine_resource(
                                f"rotation-old-sys:{generation}:"
                                f"{getattr(token, 'operation_id', 'direct')}",
                                operation_id=getattr(
                                    token, "operation_id", "direct-rotation"
                                ),
                                generation=generation,
                                resource=old_sys,
                                reason=str(error),
                            )
                            disk_detail = (
                                "; disk-write failure"
                                if bool(getattr(old_sys, "disk_write_failed", False))
                                else ""
                            )
                            self._runtime_status(
                                "Could not stop previous system-audio capture: "
                                f"did not close durably{disk_detail}; {error}",
                                warning=True,
                            )
                            raise

                    # Re-apply mute state to new recorders.
                    for muted, recorder, source in (
                        (self._mic_muted, new_mic_recorder, "mic"),
                        (self._sys_muted, new_sys_capture, "system"),
                    ):
                        pause_fn = getattr(recorder, "pause", None)
                        if muted and callable(pause_fn):
                            try:
                                pause_fn()
                            except Exception:
                                log.warning(
                                    "Could not re-mute %s after rotation",
                                    source,
                                    exc_info=True,
                                )
                                self._runtime_status(
                                    f"Could not keep {source} muted after "
                                    "segment rotation",
                                    warning=True,
                                )

                    # Reset batch window starts.
                    if batch is not None:
                        reset_windows = getattr(batch, "reset_windows", None)
                        if callable(reset_windows):
                            reset_windows(elapsed)

                    # Emit segment marker transcript line.
                    _min = elapsed // 60
                    self._runtime_transcript(
                        f"segment {next_segment} ({_min}m)",
                        source="event",
                        elapsed=elapsed,
                    )
                    self._runtime_status(f"Segment {next_segment}")
                    log.info("Segment rotation complete → segment %d", next_segment)
            finally:
                if not committed:
                    rotation.rollback()
            self._tap_routing.requalify_in_place()
            if committed:
                # The strict fence stays up on the new segment's writer until a
                # reconcile re-admits it; a still-baseline tap asks for one.
                self._request_routing_refresh_if_qualified()

        except Exception:
            # The old recorders stay installed (the shared worker may already
            # have stopped the old mic, exactly as in the TUI); surface one
            # warning and let the next boundary retry.
            log.exception("Segment rotation failed; keeping current recorders")
            self._runtime_status("Segment rotation failed", warning=True)
