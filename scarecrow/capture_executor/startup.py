"""Native capture startup and failed preparation ownership."""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping

from scarecrow.capture_resources import ResourceState

from .controls import CaptureControlsMixin
from .primitives import log
from .session_naming import split_start_name


class StartupMixin:
    """Open the owned capture graph before publishing Recording."""

    def start(self, payload: Mapping[str, object]) -> object:
        """Start capture, then persist any supplied title outside owner locks."""
        requested_name = payload.get("session_name", payload.get("name"))
        if requested_name is not None and not isinstance(requested_name, str):
            raise ValueError("session_name must be a string")
        title, directory_name = split_start_name(requested_name)
        session_payload = dict(payload)
        session_payload["session_name"] = directory_name
        result = self._start_capture(session_payload)
        if title is not None:
            try:
                self.append_annotation("name", title, source="start")
            except Exception as error:
                log.warning("could not persist Start title annotation: %s", error)
                try:
                    self._runtime_status(
                        f"Start title could not be saved: {error}", warning=True
                    )
                except Exception:
                    log.exception("could not publish Start title warning status")
        return result

    def _start_capture(self, payload: Mapping[str, object]) -> object:
        """Open one raw archive plus optional aggregate/AEC sources."""
        with self._controls_lock, self._lock:
            self._assert_hardware_open_admitted()
            if self._recording:
                raise RuntimeError("capture is already active")
            CaptureControlsMixin._reconcile_startup_gains(self)
            # Start follows the system default; only switch_input pins a mic.
            # Storing the opened default made rotation and topology refresh
            # treat it as the owner's choice.
            self._mic_device_id = None
            self._discarded = False
            self._post_processing_pending = False
            self._annotation_history = []
            self._annotation_revision = 0
            self._postprocessing_resumable = True
            self._recovery_warning = None
            self._skip_summary = False
            self._word_count = 0
            self._recorded_keys.clear()
            self._transcript_pending.clear()
            self._divider_pending = False
            self._last_divider_elapsed = -self._default_cfg().DIVIDER_INTERVAL
            self._stop_event.clear()
            self._tap_routing.clear_qualification()
            handle = None
            transferred = False
            try:
                self._session = self._make_session(payload)
                from scarecrow.transcription_models import (
                    bind_capture_transcription_model,
                )

                bind_capture_transcription_model(self, self._session)
                self._register_session_address(self._session)
                from .source_clocks import bind_source_factories

                bind_source_factories(self, self._session)
                self._begin_live_summary()
                self._assert_hardware_open_admitted()
                self._audio_recorder = self._make_recorder(self._session)
                self._assert_hardware_open_admitted()
                self._far_sink_holder = None
                mic_uid = self._selected_mic_uid(None)
                handle = self._prepare_tap(mic_uid)
                self._assert_hardware_open_admitted(resource=handle)
                if self._sys_audio or handle is not None:
                    from scarecrow.aec_capture import FarFrameSinkHolder

                    self._far_sink_holder = FarFrameSinkHolder(required=self._sys_audio)
                    self._far_sink_holder.boundary = self._system_boundary
                CaptureControlsMixin._start_controlled_source(
                    self, self._audio_recorder, "mic"
                )
                self._sys_capture = self._make_system_capture(self._session, handle)
                self._assert_hardware_open_admitted(resource=self._sys_capture)
                if self._sys_capture is not None:
                    if self._system_boundary is not None:
                        self._system_boundary.bind(
                            self._sys_capture,
                            generation=self._capture_generation + 1,
                            segment=1,
                            revision=self._preferences_store.snapshot().revision,
                        )
                        proof = self._system_boundary.fresh_proof()
                        if proof is not None:
                            self._system_boundary.resume(proof)
                    CaptureControlsMixin._start_controlled_source(
                        self, self._sys_capture, "sys"
                    )
                    self._far_sink_holder.target = self._sys_capture.ingest_frames
                self._aec_capture = self._make_aec(handle, mic_uid)
                # Binding the aggregate revokes any prior intake. Re-prove only
                # the explicit legacy fixture after that identity transition.
                boundary = self._system_boundary
                if boundary is not None and boundary.provenance is not None:
                    proof = boundary.fresh_proof()
                    if proof is not None:
                        boundary.resume(proof)
                transferred = self._aec_capture is not None
                if transferred:
                    self._mic_tap_handle = None
                self._assert_hardware_open_admitted(resource=self._aec_capture)
                if self._aec_capture is not None:
                    CaptureControlsMixin._start_controlled_source(
                        self, self._aec_capture, "aec"
                    )
                self._batch = self._build_batch()
                self._assert_hardware_open_admitted()
                initial_mutes = [
                    source
                    for source in ("mic", "sys")
                    if getattr(self, f"_{source}_muted")
                ]
                for source in initial_mutes:
                    if (
                        self._session.append_event(
                            {
                                "type": "mute",
                                "source": source,
                                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
                                "elapsed": 0,
                            }
                        )
                        is not True
                    ):
                        raise RuntimeError("Initial mute policy could not be persisted")
                if initial_mutes:
                    self._session.force_flush()
                self._assert_hardware_open_admitted()
            except Exception as error:
                self._cleanup_failed_start(error, handle, transferred)
                raise
            self._recording = True
            self._paused = False
            self._capture_generation += 1
            self._started_at = self._monotonic()
            self._session_started_at = time.time()
            self._stamp_aec_started("cold_start", at=self._started_at)
            self._elapsed = 0
            self._segment = 1
            self._sync_resource_projection(state=ResourceState.LIVE)
            cfg = self._default_cfg()
            self._aggregate_sample_rate = int(
                getattr(handle, "sample_rate", None) or cfg.RECORDING_SAMPLE_RATE
            )
            self._aec_policy.reset_for_new_session()
            self._raw_mic_healthy = None
            self._reset_liveness()
            self._poll_thread = threading.Thread(
                target=self._poll_loop, name="scarecrow-headless-poll", daemon=True
            )
            self._poll_thread.start()
            self._runtime_status("Recording")
            for warning in self._startup_degradation_warnings():
                self._runtime_status(warning, warning=True)
            return str(self._session.session_dir)

    def _startup_degradation_warnings(self) -> list[str]:
        """Name each capture path that started degraded, with its reason."""
        from scarecrow.aec_capture import EchoCancelledCapture

        warnings = []
        if self._sys_audio and self._sys_capture is None:
            reason = getattr(self, "_tap_failure_reason", None) or "aggregate failed"
            warnings.append(
                f"System audio unavailable ({reason}; INV-6); "
                "recording the microphone only"
            )
        aec = self._aec_capture
        if (
            self._sys_capture is not None
            and isinstance(aec, EchoCancelledCapture)
            and aec._stream is None
        ):
            # EchoCancelledCapture.start degrades to nothing (no livekit, no
            # aggregate) and transcription falls back to the raw mic. Without
            # a system tap there is no echo reference, so AEC is not expected
            # and the line above (or the owner's choice) already explains it.
            warnings.append(
                "Echo cancellation unavailable; transcribing the raw microphone"
            )
        if self._sys_capture is not None and self._saved_filter_fences_system_audio():
            warnings.append(
                "System audio is off: the saved app filter can't be used on this "
                "Mac. Choose All apps to record it."
            )
        return warnings

    def _saved_filter_fences_system_audio(self) -> bool:
        """True when a saved Only/Except fence can never lift on this host.

        The fence installed for saved non-All intent passes system frames only
        after the filter is verified, which needs the closed host gate. Until
        the owner chooses All, the system track records only silence (INV-6).
        """
        boundary = getattr(self, "_system_boundary", None)
        if boundary is None or not getattr(boundary, "baseline_restorable", False):
            return False
        if self.app_routing_available():
            return False
        try:
            mode = self._preferences_store.snapshot().routing_mode
        except Exception:
            return False
        return mode != "all"

    def _cleanup_failed_start(self, error, handle, transferred) -> None:
        """Close independently safe resources once, preserving primary evidence."""
        retained = bool(self._resource_graph.quarantined())
        self._tap_routing.clear_qualification()
        try:
            self._teardown_sources()
        except Exception as cleanup_error:
            error.add_note(f"Startup source cleanup failed: {cleanup_error!r}")
            retained = True
        if handle is not None and not transferred:
            try:
                # A complete local handle has not yet reached an AEC owner.
                if self._factories.destroy_aggregate_factory(handle) is False:
                    raise RuntimeError("Startup aggregate destruction is unproven")
            except Exception as cleanup_error:
                error.add_note(f"Startup aggregate cleanup failed: {cleanup_error!r}")
                self._mic_tap_handle = handle
                token = self.current_operation_token
                self.quarantine_resource(
                    f"startup-aggregate:{getattr(token, 'operation_id', 'direct')}",
                    operation_id=getattr(token, "operation_id", ""),
                    generation=getattr(token, "generation", self._capture_generation),
                    resource=handle,
                    reason=str(cleanup_error),
                )
                retained = True
        if self.live_turn_sink is not None:
            try:
                self.live_turn_sink.end(deadline=self._terminal_deadline())
            except Exception as cleanup_error:
                error.add_note(f"Startup transcript cleanup failed: {cleanup_error!r}")
                retained = True
        self._end_live_summary()
        retained = retained or bool(self._resource_graph.quarantined())
        if not retained and self._session is not None:
            try:
                self._session.finalize()
                self._session.release_active_marker()
            except Exception as cleanup_error:
                error.add_note(f"Startup session cleanup failed: {cleanup_error!r}")
                retained = True
        if retained:
            self._retain_terminal_failure(error)
            # Repeated Stop must replay the retained startup failure, not finalize.
            with self._terminal_condition:
                self._terminal_action = "startup-failure"
                self._terminal_error = error
                self._terminal_done = True
                self._terminal_condition.notify_all()
        else:
            self._session = None
            self._sync_resource_projection(state=ResourceState.EMPTY)
