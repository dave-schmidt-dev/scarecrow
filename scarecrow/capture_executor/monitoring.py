"""Liveness tracking, batch/transcriber construction, and transcript/meter relay."""

from __future__ import annotations

import contextlib
import functools
import re
import time
from collections.abc import Mapping
from pathlib import Path

from scarecrow.aec_capture import EchoCancelledCapture
from scarecrow.capture_lifecycle import OperationKind
from scarecrow.meeting_types import normalize_meeting_type
from scarecrow.mic_speaker_defaults import (
    normalize_mic_speaker_default_identity,
    normalize_mic_speaker_defaults,
)

from .primitives import log
from .session_naming import split_start_name, with_pending_title


class MonitoringMixin:
    """Liveness tracking, batch/transcriber construction, and transcript/meter relay."""

    def _stamp_aec_started(self, reason: str, at: float | None = None) -> None:
        """Rearm warm-up; resume announces only after its admitted source effect."""
        self._aec_liveness_started_at = self._monotonic() if at is None else at
        if reason != "resume":
            self._log_aec_started(reason)

    def _log_aec_started(self, reason: str) -> None:
        """Announce resource start without requiring callback maturity."""
        aec = self._aec_capture
        if aec is None or (
            isinstance(aec, EchoCancelledCapture) and aec._stream is None
        ):
            return
        log.debug(
            "watchdog tag=aec event=start reason=%s t=%.3f elapsed=%s",
            reason,
            self._aec_liveness_started_at,
            getattr(self, "_elapsed", None),
        )

    def _clear_liveness_alerts(self, *sources: str) -> None:
        """Forget outstanding incidents for the named sources."""
        selected = set(sources or ("mic", "sys", "aec"))
        self._liveness_alerts = {
            key for key in self._liveness_alerts if key.split(":", 1)[0] not in selected
        }

    def _reset_liveness(self, *sources: str) -> None:
        """Rearm checks and restart their grace after a capture boundary."""
        selected = set(sources or ("mic", "sys", "aec"))
        self._clear_liveness_alerts(*selected)
        if "sys" in selected:
            self._cached_prefs_key = None
            self._cached_prefs = None
        # The owner keeps its own rearm stamp rather than trusting a resource
        # to rebase its published start: pause, mute and rebuild are owner
        # events, and a resource that survives one may keep an older clock.
        now = self._monotonic()
        for source in selected:
            self._liveness_source_ids.pop(source, None)
            self._liveness_rearm[source] = now

    def _liveness_event(
        self,
        key: str,
        message: str | None,
        *,
        error: bool = False,
        warning: bool | None = None,
    ) -> None:
        """Emit an incident once, then rearm it after observed recovery."""
        if message is None:
            self._liveness_alerts.discard(key)
            return
        if key in self._liveness_alerts:
            return
        self._liveness_alerts.add(key)
        is_warning = (not error) if warning is None else warning
        self._runtime_status(message, warning=is_warning, error=error)

    def _is_empty_include(self) -> bool:
        """Check if saved validated intent is an intentional empty Include."""
        store = getattr(self, "_preferences_store", None)
        if store is None:
            return False
        path = getattr(store, "path", None)
        cache_key = None
        if isinstance(path, Path):
            try:
                st = path.stat()
                cache_key = (
                    st.st_dev,
                    st.st_ino,
                    st.st_mtime_ns,
                    st.st_ctime_ns,
                    st.st_size,
                )
            except FileNotFoundError:
                cache_key = "not_found"
            except OSError:
                cache_key = None
        if (
            cache_key is not None
            and getattr(self, "_cached_prefs_key", None) == cache_key
        ):
            prefs = getattr(self, "_cached_prefs", None)
        else:
            try:
                prefs = store.snapshot()
            except Exception:
                prefs = None
                if "sys:preferences" not in self._liveness_alerts:
                    self._liveness_alerts.add("sys:preferences")
                    log.warning(
                        "Capture preferences unavailable for system audio status"
                    )
            else:
                self._liveness_alerts.discard("sys:preferences")
            if cache_key is not None:
                self._cached_prefs_key = cache_key
                self._cached_prefs = prefs
        return (
            prefs is not None
            and getattr(prefs, "routing_mode", None) == "include"
            and not getattr(prefs, "include_bundle_ids", None)
        )

    def _progress_health(
        self,
        source: str,
        resource: object | None,
        *,
        muted: bool,
        policy_suppressed: bool = False,
    ) -> bool | None:
        """Check public frame and archive progress without inspecting internals."""
        if resource is None or muted:
            self._reset_liveness(source)
            return None
        snapshot = getattr(resource, "capture_progress", None)
        if not isinstance(snapshot, Mapping):
            return None
        identity = id(resource)
        if self._liveness_source_ids.get(source) != identity:
            # A replacement source publishes its own fresh start, so only the
            # stale incidents are dropped; the grace is not extended here.
            self._clear_liveness_alerts(source)
            self._liveness_source_ids[source] = identity
        now = self._monotonic()
        rearmed = self._liveness_rearm.get(source, 0.0)
        started = max(float(snapshot.get("started_at", now) or now), rearmed)
        frame_count = int(snapshot.get("frame_count", 0) or 0)
        last_frame = max(float(snapshot.get("last_frame_at", 0.0) or 0.0), rearmed)
        write_count = int(snapshot.get("write_count", 0) or 0)
        last_write = float(snapshot.get("last_write_at", 0.0) or 0.0)
        first_frame = float(snapshot.get("first_frame_at", 0.0) or 0.0)

        frame_problem: str | None = None
        # A strict policy fence intentionally replaces far PCM with truthful
        # archive silence; that cannot diagnose missing hardware callbacks.
        # Keep policy unavailability visible and never suppress disk failures.
        if not policy_suppressed:
            if frame_count == 0 and now - started >= self._WARMUP_SECONDS:
                # An idle system tap can stay silent while the echo-cancelled
                # mic is alive.
                aec = self._aec_capture
                if not (source == "sys" and aec is not None and aec.is_alive):
                    frame_problem = (
                        f"Capture failure: {source} delivered no frames within "
                        f"{self._WARMUP_SECONDS:.0f}s"
                    )
            elif frame_count and now - last_frame >= self._CAPTURE_STALE_SECONDS:
                frame_problem = (
                    f"Capture failure: {source} frames stalled for "
                    f"{self._CAPTURE_STALE_SECONDS:.0f}s"
                )
        self._liveness_event(f"{source}:frames", frame_problem, error=True)

        writer_problem: str | None = None
        if bool(snapshot.get("write_failed", False)):
            writer_problem = f"Archive failure: {source} audio file write failed"
        elif frame_count > write_count:
            writer_baseline = max(last_write or first_frame or started, rearmed)
            if now - writer_baseline >= self._WRITER_STALE_SECONDS:
                writer_problem = (
                    f"Archive failure: {source} writer made no progress for "
                    f"{self._WRITER_STALE_SECONDS:.0f}s"
                )
        self._liveness_event(f"{source}:writer", writer_problem, error=True)
        return frame_problem is None

    def _monitor_capture_liveness(self) -> None:
        """Monitor raw/AEC ingress and archive writers while capture is expected."""
        boundary = getattr(self, "_system_boundary", None)
        if boundary is not None and boundary.take_recovery_request():
            self._tap_routing.request_refresh(recovery=True)
        self._tap_routing.flush_requested()
        if boundary is not None:
            runtime = self._runtime
            pending = getattr(self, "_system_close_pending", None)
            if (
                boundary.close_requested
                and (
                    getattr(boundary.capture, "source_clock_ledger", None) is None
                    or getattr(boundary.capture, "disk_write_failed", False)
                )
                and runtime is not None
                and runtime.lifecycle.active is None
                and (pending is None or pending.done)
            ):
                self._system_close_pending = runtime.dispatch_capture_operation(
                    OperationKind.COMMAND,
                    lambda _token: self._close_system_boundary(),
                    metadata={"system_routing_unavailable": True},
                )
            boundary.flush_events()
        with self._lock:
            active = self._runtime.lifecycle.active if self._runtime else None
            if (
                not self._recording
                or self._paused
                or (active is not None and active.token.kind is OperationKind.ROTATION)
            ):
                idle = not self._recording
                if idle:
                    self._clear_mic_call_mode()
                self._reset_liveness()
                held = True
            else:
                held = idle = False
            mic = self._audio_recorder
            system = self._sys_capture
            aec = self._aec_capture
            mic_muted = self._mic_muted
            sys_muted = self._sys_muted
        if held:
            if idle:
                self._publish_capture_idle()
            else:  # paused or rotating: keep the sidecar fresh, levels muted
                self._observe_capture_health(
                    mic, system, aec, mic_muted=True, sys_muted=True
                )
            return
        warning = getattr(mic, "_last_warning", None)
        if isinstance(warning, str) and warning:
            self._runtime_status(warning, warning=True)
            if getattr(mic, "_last_warning", None) == warning:
                mic._last_warning = None
        raw_healthy = self._progress_health("mic", mic, muted=mic_muted)
        self._raw_mic_healthy = raw_healthy
        self._check_mic_silence(mic, active=raw_healthy is True and not mic_muted)
        self._check_mic_call_mode(mic, aec)
        self._observe_capture_health(
            mic, system, aec, mic_muted=mic_muted, sys_muted=sys_muted
        )
        self._check_drop_counts("mic", mic)
        self._check_drop_counts("aec", aec)
        policy_suppressed = (
            boundary is not None
            and getattr(boundary, "baseline_restorable", False)
            and getattr(self, "_system_capture_mode", None) == "strict"
            and not boundary.reference_ready
        )
        self._progress_health(
            "sys",
            system,
            muted=sys_muted,
            policy_suppressed=policy_suppressed,
        )
        sys_active = (
            policy_suppressed
            and system is not None
            and not sys_muted
            and "sys:writer" not in self._liveness_alerts
        )
        empty_include = sys_active and self._is_empty_include()
        self._liveness_event(
            "sys:policy:empty",
            "System audio off: no apps selected" if empty_include else None,
            warning=False,
        )
        self._liveness_event(
            "sys:policy",
            "System audio unavailable: app selection is not verified"
            if sys_active and not empty_include
            else None,
        )

        if aec is None or mic_muted or raw_healthy is not True:
            self._liveness_event("aec:frames", None)
            return
        now = self._monotonic()
        received = bool(getattr(aec, "has_received_callback", False))
        age = float(getattr(aec, "seconds_since_last_callback", 0.0) or 0.0)
        started = float(
            getattr(aec, "started_at", self._aec_liveness_started_at)
            or self._aec_liveness_started_at
        )
        # An idle system tap may deliver no aggregate callbacks at all. Raw
        # microphone capture is the expected fallback until reference ingress
        # begins, so recording age alone cannot diagnose an AEC startup fault.
        progress = getattr(system, "capture_progress", None)
        first_reference = (
            float(progress.get("first_frame_at", 0.0) or 0.0)
            if isinstance(progress, Mapping)
            and not sys_muted
            and not policy_suppressed
            and int(progress.get("frame_count", 0) or 0) > 0
            else 0.0
        )
        startup_baseline = max(
            started,
            first_reference,
            self._liveness_rearm.get("aec", 0.0),
            self._liveness_rearm.get("sys", 0.0),
        )
        degraded = (
            not received
            and first_reference > 0.0
            and now - startup_baseline >= self._WARMUP_SECONDS
        ) or (received and age >= self._CAPTURE_STALE_SECONDS)
        self._liveness_event(
            "aec:frames",
            "AEC degraded: cleaned microphone frames stalled; continuing with raw mic"
            if degraded
            else None,
        )

    def _raw_restart_reason(self, recorder: object) -> str | None:
        """Distinguish invalid pointers from warmed-up callback loss."""
        if not callable(getattr(recorder, "restart_stream", None)):
            return None
        if bool(getattr(recorder, "is_stream_dead", False)):
            return "invalid stream pointer"
        now = self._monotonic()
        started = float(getattr(recorder, "_start_monotonic", now))
        if now - started < self._WARMUP_SECONDS:
            return None
        received = bool(getattr(recorder, "has_received_callback", False))
        stale = float(getattr(recorder, "seconds_since_last_callback", 0.0))
        if not received:
            return "no first callback after warmup"
        if bool(getattr(recorder, "is_stream_active", False)) and stale >= 1.0:
            return "active stream callbacks stalled"
        if stale >= 3.0:
            return "microphone callbacks stale"
        return None

    def _raw_restart_current(self, token, recorder, session, generation) -> bool:
        """Fence effects against expired leases and superseded capture graphs."""
        runtime = self._runtime
        lease = runtime.lifecycle.active if runtime is not None else None
        return bool(
            lease is not None
            and not lease.expired
            and lease.token.operation_id == token.operation_id
            and lease.token.generation == token.generation
            and runtime.lifecycle.generation == token.generation
            and self._recording
            and not self._paused
            and not self._mic_muted
            and self._capture_generation == generation
            and self._session is session
            and self._audio_recorder is recorder
        )

    def _runtime_transcript(
        self, text: str, *, source: str, elapsed: int, final: bool = False
    ) -> None:
        runtime = self._runtime
        if runtime is not None:
            with contextlib.suppress(ValueError):
                runtime.emit_transcript(
                    text, source=source, elapsed=elapsed, final=final
                )

    def _runtime_meter(self) -> None:
        runtime = self._runtime
        if runtime is None:
            return
        with self._lock:
            paused = self._paused
            mic_resource = self._audio_recorder
            system_resource = self._sys_capture
            elapsed = self._elapsed
        if paused:
            mic = 0.0
            system = 0.0 if system_resource is not None else None
        else:
            mic = getattr(mic_resource, "peak_level", 0.0) or 0.0
            system = getattr(system_resource, "peak_level", None)
        with contextlib.suppress(TypeError, ValueError):
            runtime.emit_meter(
                float(mic),
                system,
                elapsed=elapsed,
                word_count=self.word_count,
            )

    def _ensure_transcriber(self):
        if self._transcriber is None:
            from scarecrow.transcriber import Transcriber

            self._transcriber = Transcriber(cfg=self._default_cfg())
        if not getattr(self._transcriber, "is_ready", True):
            self._transcriber.prepare()
        return self._transcriber

    def _build_batch(self):
        transcriber = self._ensure_transcriber()
        if self._batch_factory is not None:
            return self._batch_factory(transcriber=transcriber, owner=self)
        from scarecrow.batching import BatchCoordinatorBindings

        # Bind the transcript callback to THIS session (contract §3.4). The
        # coordinator's generation fence already refuses a superseded
        # submission, but the owner outlives every session it opens, so
        # reading ``self._session`` when the result lands would attach a late
        # transcript to whichever session happened to be current. Capturing it
        # at build time makes that impossible rather than unlikely.
        session = self._session
        batch = self._factories.batch_factory(
            BatchCoordinatorBindings(
                transcriber=transcriber,
                on_transcript=functools.partial(
                    self._on_batch_transcript, session=session
                ),
                on_busy=lambda source: self._runtime_status(
                    f"Transcription backlog on {source}; skipped a batch",
                    warning=True,
                ),
                on_warning=lambda message, **_kw: self._runtime_status(
                    str(message), warning=True
                ),
                on_error=lambda message: self._runtime_status(
                    str(message), warning=True
                ),
                post_to_ui=lambda callback, *args, **kwargs: callback(*args, **kwargs),
                cfg=self._default_cfg(),
                mic_muted=lambda: self._mic_muted,
                sys_muted=lambda: self._sys_muted,
                rotation_guard=lambda: False,
                on_status=lambda message, **_kw: self._runtime_status(str(message)),
                # Injected only when a LivePublisher is attached; None otherwise.
                on_turn=getattr(self, "live_turn_sink", None),
            )
        )
        from scarecrow.transcriber import TranscriberBindings

        transcriber.bind(
            TranscriberBindings(
                on_batch_result=lambda text, elapsed: batch.on_result(
                    text, elapsed, source="mic"
                ),
                on_sys_batch_result=lambda text, elapsed: batch.on_result(
                    text, elapsed, source="sys"
                ),
                on_loss=lambda source, bucket, samples: batch.record_loss(
                    bucket, samples
                ),
                on_coded_error=lambda source, message, code: self._runtime_status(
                    f"{source}: {message}", warning=True, code=code
                ),
                on_error=lambda source, message: self._runtime_status(
                    f"{source}: {message}", warning=True
                ),
                on_warning=lambda message: self._runtime_status(
                    str(message), warning=True
                ),
                on_busy=lambda source: self._runtime_status(
                    f"{source} transcription queued", warning=True
                ),
            )
        )
        return batch

    def _make_session(self, payload: Mapping[str, object]):
        from scarecrow.prior_context import series, series_materialization

        series_settings = series.validate_start_settings(
            payload.get("prior_context_series")
        )
        mic_speaker_defaults = (
            normalize_mic_speaker_defaults(payload["mic_speaker_defaults"])
            if "mic_speaker_defaults" in payload
            else []
        )
        mic_speaker_default_identity = (
            normalize_mic_speaker_default_identity(
                payload["mic_speaker_default_identity"]
            )
            if "mic_speaker_default_identity" in payload
            else None
        )
        meeting_type = "general"
        if "meeting_type" in payload:
            value = payload["meeting_type"]
            if not isinstance(value, str):
                raise ValueError("meeting_type must be one of: general, class, work")
            meeting_type = normalize_meeting_type(value, strict=True)
        state_layout = payload.get("state_layout")
        if "state_layout" in payload and state_layout != "hidden":
            raise ValueError("state_layout must be 'hidden' when present")
        cfg = self._default_cfg()
        name = payload.get("session_name", payload.get("name"))
        if name is not None and not isinstance(name, str):
            raise ValueError("session_name must be a string")
        title, name = split_start_name(name)
        self._start_session_title = title
        base_dir = payload.get("recordings_dir")
        if base_dir is not None and not isinstance(base_dir, (str, Path)):
            raise ValueError("recordings_dir must be a path")
        session_kwargs = {
            "base_dir": Path(base_dir) if base_dir is not None else None,
            "cfg": cfg,
            "name": name,
        }
        if state_layout == "hidden":
            session_kwargs["hidden_layout"] = True
        log.info("recording layout for this start: %s", state_layout or "flat")
        if meeting_type != "general":
            session_kwargs["meeting_type"] = meeting_type
        if mic_speaker_defaults:
            session_kwargs["mic_speaker_defaults"] = mic_speaker_defaults
        if mic_speaker_default_identity is not None:
            session_kwargs["mic_speaker_default_identity"] = (
                mic_speaker_default_identity
            )
        automatic_report = payload.get("automatic_report", False)
        if type(automatic_report) is not bool:
            raise ValueError("automatic_report must be a boolean")
        if automatic_report:
            session_kwargs["automatic_report"] = True
            tmpl = payload.get("automatic_report_template")
            if tmpl is not None:
                if (
                    not isinstance(tmpl, str)
                    or re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", tmpl) is None
                ):
                    raise ValueError(
                        "automatic_report_template must be a valid template id"
                    )
                session_kwargs["automatic_report_template"] = tmpl
        elif "automatic_report_template" in payload:
            raise ValueError(
                "automatic_report_template requires automatic_report opt-in"
            )
        if series_settings is None:
            return with_pending_title(self._session_factory(**session_kwargs), title)

        recordings_root = (
            Path(base_dir) if base_dir is not None else Path(cfg.DEFAULT_RECORDINGS_DIR)
        )
        session_kwargs["prior_context_series"] = series_settings
        with series.start_transaction(recordings_root, series_settings) as transaction:
            session = with_pending_title(self._session_factory(**session_kwargs), title)
            try:
                series_materialization.materialize_verified(
                    Path(session.session_dir), transaction.members
                )
                transaction.add_current(Path(session.session_dir))
            except BaseException as error:
                # The caller cannot own a session until this method returns.
                # Close this failed Start here, keeping its transcript as
                # recovery evidence and removing liveness only after close.
                try:
                    session.finalize()
                    session.release_active_marker()
                except Exception as cleanup_error:
                    error.add_note(
                        "Failed to close incomplete series Start session: "
                        f"{cleanup_error!r}"
                    )
                    log.exception(
                        "could not close incomplete series Start session %s",
                        session.session_dir,
                    )
                raise
            return session

    def _make_recorder(self, session):
        cfg = self._default_cfg()
        recorder = self._recorder_factory(
            output_path=session.audio_path,
            sample_rate=cfg.RECORDING_SAMPLE_RATE,
            cfg=cfg,
        )
        self._bind_mic_clock(recorder, session, cfg)
        return recorder

    def _bind_mic_clock(self, recorder, session, cfg, segment=1):
        from .source_clocks import bind_source_clock

        bind_source_clock(self, recorder, session, "mic", segment=segment)

    def _selected_mic_uid(self, device_name: str | None) -> str | None:
        """CoreAudio UID of the mic the raw archive records (None = default input)."""
        from scarecrow import devices

        return devices.input_device_uid(device_name)

    def _prepare_tap(self, mic_uid: str | None = None):
        self._tap_failure_reason = None
        if self._mic_tap_handle is not None:
            return self._mic_tap_handle
        from scarecrow.audio_tap_allocation import PartialTapAllocationError

        try:
            handle = (
                self._aggregate_factory(mic_uid=mic_uid)
                if mic_uid
                else self._aggregate_factory()
            )
        except PartialTapAllocationError as error:
            token = self.current_operation_token
            for name, resource in (("allocation", error.allocation), ("error", error)):
                self.quarantine_resource(
                    f"startup-partial-{name}:"
                    f"{getattr(token, 'operation_id', 'direct')}",
                    operation_id=getattr(token, "operation_id", ""),
                    generation=getattr(token, "generation", self._capture_generation),
                    resource=resource,
                    reason=str(error),
                )
            raise
        except Exception as error:
            # Raw mic capture still works without the aggregate; keep the
            # reason so startup can say why system audio is missing.
            log.warning("Mic+tap aggregate creation failed", exc_info=True)
            self._tap_failure_reason = type(error).__name__
            return None
        self._tap_failure_reason = None if handle is not None else "not created"
        return handle

    def _make_system_capture(self, session, handle):
        if not self._sys_audio or handle is None:
            return None
        sample_rate = getattr(handle, "sample_rate", None)
        if sample_rate is None:
            return None
        capture = self._sys_capture_factory(
            output_path=session.audio_sys_path, sample_rate=int(sample_rate)
        )
        from .source_clocks import bind_source_clock

        bind_source_clock(self, capture, session, "sys")
        capture._gain = self._default_cfg().SYS_GAIN
        return capture

    def _bind_and_qualify_tap(self, handle) -> None:
        """Clear any carried candidate, then bind and qualify ``handle`` if given.

        The clear always comes first so a stale route or candidate id can never
        qualify a different tap. The ``resource_current`` predicate reads
        ``_aec_capture`` lazily, so the binding is current only once the AEC
        holding ``handle`` is the executor's live one.
        """
        self._tap_routing.clear_qualification()
        if handle is None:
            return
        self._tap_routing.bind_existing(
            handle, lambda: getattr(self._aec_capture, "_handle", None) is handle
        )
        self._tap_routing.qualify(handle)

    def _requalify_allocated_tap(self, aec) -> None:
        """Bind and qualify the aggregate an AEC allocated for itself.

        An input-switch replacement (or a restored old AEC) builds its own tap
        when it starts, so no handle exists at ``_make_aec`` time. The system
        fence is kept and a refresh is requested so the next poll re-applies the
        saved Only/Except filter to the new tap; reconcile itself needs a COMMAND
        lease and never runs inline here.
        """
        handle = getattr(aec, "_handle", None)
        self._bind_and_qualify_tap(handle)
        self._request_routing_refresh_if_qualified()

    def _request_routing_refresh_if_qualified(self) -> None:
        """Ask the next poll to re-apply the saved filter to a freshly qualified tap.

        A rebuilt tap starts as the global baseline while the strict system
        fence stays up, so without a request it would stay fenced for the rest
        of the recording. Only a qualified tap (never true while the host gate
        is closed) with a strict boundary has anything to re-apply, so a closed
        gate or an All-mode recording does no extra work here.
        """
        if (
            getattr(self, "_qualified_app_audio_route", None) == "same-tap"
            and getattr(self, "_system_boundary", None) is not None
        ):
            self._tap_routing.request_refresh()

    def _make_aec(self, handle, mic_uid: str | None = None):
        self._bind_and_qualify_tap(handle)
        uid = mic_uid or getattr(handle, "mic_uid", None)
        kwargs = {
            "cfg": self._default_cfg(),
            "mic_tap_handle": handle,
            "far_sink_holder": self._far_sink_holder,
        }
        if isinstance(uid, str) and uid:
            kwargs["mic_uid"] = uid
        capture = self._aec_factory(**kwargs)
        from .source_clocks import bind_aec_support_clock

        bind_aec_support_clock(self, capture, self._session)
        return capture

    def _on_batch_transcript(
        self,
        text: str,
        batch_elapsed: int | None = None,
        *,
        include_ui: bool = True,
        source: str = "mic",
        session: object | None = None,
        words: object = None,
    ) -> None:
        """Persist shared live and typed terminal callbacks before publication.

        ``include_ui=False`` identifies final transcript delivery; failed
        persistence or terminal proof never advances counts or publication.
        ``words`` is additive per-line speaker-split timing evidence and is
        only written when present, so older lines stay byte-identical.
        """
        if not text or self._terminal_done or self._terminal_error is not None:
            return
        self._check_terminal_commit()
        elapsed = self.elapsed if batch_elapsed is None else int(batch_elapsed)
        # ``session`` is the one bound at _build_batch time; fall back to the
        # live one only for callers that predate the binding (tests, the
        # _batch_factory seam).
        if session is None:
            session = self._session
        elif session is not self._session:
            log.info("Dropping transcript from a superseded session")
            return
        key = (source, elapsed, text)
        with self._lock:
            if key in self._recorded_keys or key in self._transcript_pending:
                return
            self._transcript_pending.add(key)
            divider = (
                session is not None
                and not self._divider_pending
                and elapsed - self._last_divider_elapsed
                >= self._default_cfg().DIVIDER_INTERVAL
            )
            if divider:
                self._divider_pending = True
        try:
            timestamp = time.strftime("%Y-%m-%dT%H:%M:%S")
            if divider:
                self._check_terminal_commit()
                if (
                    session.append_event(
                        {"type": "divider", "elapsed": elapsed, "timestamp": timestamp}
                    )
                    is False
                ):
                    raise OSError("transcript divider persistence failed")
                self._check_terminal_commit()
                with self._lock:
                    self._last_divider_elapsed = elapsed
            if session is not None:
                self._check_terminal_commit()
                event = {
                    "type": "transcript",
                    "elapsed": elapsed,
                    "timestamp": timestamp,
                    "text": text,
                    "source": source,
                }
                if words:
                    event["words"] = [list(word) for word in words]
                if session.append_event(event) is False:
                    raise OSError("transcript persistence failed")
            self._check_terminal_commit()
            with self._lock:
                if len(self._recorded_keys) >= 200:
                    self._recorded_keys.popitem(last=False)
                self._recorded_keys[key] = None
                self._word_count += len(text.split())
            self._runtime_transcript(
                text, source=source, elapsed=elapsed, final=not include_ui
            )
        finally:
            with self._lock:
                self._transcript_pending.discard(key)
                if divider:
                    self._divider_pending = False
