"""Post-processing handoff, decision recovery, and processing-control file I/O."""

from __future__ import annotations

import contextlib
import json
import threading
import time
from collections.abc import Callable
from pathlib import Path

from scarecrow.atomic_io import atomic_write_bytes
from scarecrow.capture_resources import ResourceState
from scarecrow.decision_runtime import DurableDecisionAdapter, journal_has_records
from scarecrow.processing_steps import SUMMARY_SKIPPED, ProcessingSteps
from scarecrow.recording_live_publication import (
    active_marker_present,
    prepare_selected_summary_release_proof,
    retry_live_speaker_publication,
    write_after_release_signature,
)
from scarecrow.runtime_protocol import DecisionRequest
from scarecrow.runtime_protocol import ProcessingStepName as Step
from scarecrow.session import (
    PHASE_AWAITING_DECISION,
    Session,
    durable_wav_capture_layout,
    read_active_marker,
    session_is_live,
)
from scarecrow.session.wav_salvage import salvage_interrupted_wavs
from scarecrow.session_layout import NATIVE_PIPELINE, NATIVE_PROCESSING_CONTROL

from .gap_recovery import (
    is_saved_gap_capture,
    recover_gaps_before_summary,
    summary_source_pin_status,
)
from .primitives import log


class PostprocessingMixin:
    """Post-processing handoff, decision recovery, and processing-control file I/O."""

    _settled_processing_session: Session | None = None

    def complete_postprocessing(self) -> None:
        """Release a proven session marker, retaining ownership on failure."""
        self._check_terminal_commit()
        session = self._session
        released = session is not None and self.post_processing_pending
        runtime = getattr(self, "_runtime", None)
        document_store = getattr(runtime, "document_store", None)
        if session is not None and document_store is None:
            from scarecrow.recording_document_store import RecordingDocumentStore

            document_store = RecordingDocumentStore(session.session_dir.parent)
        selection_proof = None
        try:
            selection_proof = prepare_selected_summary_release_proof(
                document_store, session, released=released
            )
            if released:
                session.release_active_marker()
                marker = getattr(session, "active_marker_path", None)
                if marker is not None and marker.exists():
                    raise RuntimeError("session active marker release is unproven")
            self._check_terminal_commit()
        except BaseException as error:
            with self._terminal_condition:
                if self._terminal_error is None:
                    self._terminal_error = error
                error = self._terminal_error
            self._retain_terminal_failure(error)
            raise error
        with self._lock:
            if released:
                self._post_processing_pending = False
        marker_present = active_marker_present(session) if session else False
        if session is not None and not marker_present and document_store is not None:
            if released:
                enrichment = getattr(runtime, "enrichment", None)
                if enrichment is not None:
                    enrichment.after_release(session.session_dir.name, session=session)
            # Publication also runs on a post-release retry.
            retry_live_speaker_publication(
                session.session_dir, document_store, selection_proof
            )
        if released and session is not None and not marker_present:
            write_after_release_signature(session.session_dir, document_store)

    def begin_postprocessing(self, on_complete: Callable[..., object]) -> bool:
        """Start the native post-session pipeline on one owned worker."""
        self._check_terminal_commit()
        with self._lock:
            if not self._post_processing_pending or not self._postprocessing_resumable:
                return False
            if self._pipeline_thread is not None and self._pipeline_thread.is_alive():
                self._pipeline_retry_requested = True
                return True
            session = self._session
            runtime = self._runtime
            if session is None or runtime is None:
                return False
            self._settled_processing_session = None
            from types import SimpleNamespace

            source_cfg = self._default_cfg()
            cfg = SimpleNamespace(
                OBSIDIAN_VAULT_DIR=source_cfg.OBSIDIAN_VAULT_DIR,
                SUMMARIZER_OUTPUT_BUDGET=source_cfg.SUMMARIZER_OUTPUT_BUDGET,
                SUMMARIZER_CHARS_PER_TOKEN=source_cfg.SUMMARIZER_CHARS_PER_TOKEN,
            )
            session_key = str(session.session_dir)
            prior = getattr(self, "_component_job_binding", None)
            job = None if prior is None or prior[0] != session_key else prior[1]
            n_segments = self._segment
            sys_audio = self._sys_audio
            skip_summary = self.skip_summary
            processing_owner = runtime.component_processing_owner
            adapter = runtime.decision_adapter
            bind_session = getattr(adapter, "bind_session", None)
            if callable(bind_session):
                bind_session(session.session_dir)

            def run() -> None:
                error: str | None = None
                success = False
                summary_skipped = False
                processing_skipped = False
                discarded = False
                review_timed_out = False
                admission = None
                admission_error = None
                job_for_run = job
                capture_selection = None
                self.processing_steps = None
                steps: ProcessingSteps | None = None
                control_error_types: tuple[type[Exception], ...] = ()
                step_error: BaseException | None = None
                step_stopped = False
                try:
                    from scarecrow.pipeline import (
                        NativePipelineControlRequestedError,
                        NativePipelineIncompleteError,
                        run_native_post_session_pipeline,
                    )

                    control_error_types = (NativePipelineControlRequestedError,)

                    # Inert until the native path is known; the legacy branch
                    # reports no steps.
                    steps = ProcessingSteps()
                    recover_gaps_before_summary(
                        session,
                        runtime.emit_status,
                        lambda: self.processing_control() is not None,
                    )
                    selection_for_session = getattr(
                        runtime, "capture_component_selection_for", None
                    )
                    if callable(selection_for_session):
                        capture_selection = selection_for_session(session)
                    else:
                        selection_snapshot = getattr(
                            runtime, "component_selection_snapshot", None
                        )
                        if callable(selection_snapshot):
                            capture_selection = selection_snapshot()

                    marker = read_active_marker(session.session_dir)
                    marker_job = (
                        marker.get("summary_job") if isinstance(marker, dict) else None
                    )
                    from scarecrow.legacy_summary.pipeline import (
                        deliberate_legacy_default,
                    )

                    legacy_default = deliberate_legacy_default(
                        session,
                        summary_job=(
                            job_for_run if job_for_run is not None else marker_job
                        ),
                        component_processing_owner=processing_owner,
                        selection=capture_selection,
                    )
                    if not legacy_default:
                        steps = ProcessingSteps(
                            getattr(runtime, "emit_processing_step", None),
                            stop_errors=(NativePipelineControlRequestedError,),
                        )
                        self.processing_steps = steps
                        steps.announce()
                    if not skip_summary and not legacy_default:
                        from scarecrow.native_runtime.summary_admission import (
                            capture_summary_job,
                            persist_summary_job_snapshot,
                            qualify_summary_job,
                        )
                        from scarecrow.native_runtime.summary_versions import (
                            prepare_pipeline_admission,
                        )

                        progress = runtime.emit_status
                        steps.start(Step.ADMISSION)
                        progress("Preparing immutable summary admission")
                        try:
                            if job_for_run is None:
                                job_for_run = capture_summary_job(
                                    runtime,
                                    cfg,
                                    session,
                                    selection=capture_selection,
                                    progress=progress,
                                )
                                if job_for_run is None:
                                    raise NativePipelineIncompleteError(
                                        "legacy pipeline checkpoint requires "
                                        "explicit admission"
                                    )
                                with self._lock:
                                    self._component_job_binding = (
                                        session_key,
                                        job_for_run,
                                        cfg,
                                    )
                            persist_summary_job_snapshot(session, job_for_run)
                            qualified_job = qualify_summary_job(
                                job_for_run,
                                processing_owner,
                                progress=progress,
                            )
                            if qualified_job is not job_for_run:
                                job_for_run = qualified_job
                                with self._lock:
                                    self._component_job_binding = (
                                        session_key,
                                        job_for_run,
                                        cfg,
                                    )
                            progress("Persisting immutable summary admission")
                            admission = prepare_pipeline_admission(
                                runtime.document_store,
                                session,
                                job_for_run,
                                skip_summary=False,
                                n_segments=n_segments,
                                sys_audio_enabled=sys_audio,
                                template=getattr(
                                    runtime,
                                    "component_template_snapshot",
                                    lambda: None,
                                )(),
                            )
                            steps.done(Step.ADMISSION)
                        except NativePipelineIncompleteError as exc:
                            steps.fail(Step.ADMISSION, exc)
                            raise
                        except Exception as exc:
                            steps.fail(Step.ADMISSION, exc)
                            admission_error = (
                                "Pinned selection unavailable: immutable admission "
                                f"required ({type(exc).__name__}: {exc})"
                            )
                            log.exception("native summary admission preparation failed")
                            runtime.emit_status(
                                f"Summary admission failed: {admission_error}",
                                warning=True,
                            )
                    else:
                        steps.skip(Step.ADMISSION, detail=SUMMARY_SKIPPED)
                    result = run_native_post_session_pipeline(
                        session,
                        n_segments=n_segments,
                        sys_audio_enabled=sys_audio,
                        cfg=cfg,
                        legacy_default=legacy_default,
                        summary_job=job_for_run,
                        component_processing_owner=processing_owner,
                        summary_admission=admission,
                        document_store=runtime.document_store,
                        admission_error=admission_error,
                        pdf_adapter=getattr(self, "_summary_pdf_adapter", None),
                        request_decision=runtime.request_decision,
                        progress_callback=runtime.emit_status,
                        skip_summary=skip_summary,
                        processing_control=self.processing_control,
                        step_callback=steps,
                    )
                    summary_skipped = bool(getattr(result, "skipped", False))
                    review_timed_out = bool(getattr(result, "review_timed_out", False))
                    # Keep the idempotent control hook for sessions without
                    # saved gap manifests and after pre-admission repair.
                    from scarecrow.gap_fill_job import run_after_stop_hook

                    run_after_stop_hook(
                        session.session_dir,
                        progress=runtime.emit_status,
                        cancelled=lambda: self.processing_control() is not None,
                    )
                    # The pipeline raises for every control it observes. Any
                    # remaining intent is unhandled, even if requested before
                    # gap fill starts; apply it before publishing.
                    late_control = self.processing_control()
                    if late_control is not None:
                        raise NativePipelineControlRequestedError(late_control)
                    steps.start(Step.PUBLISH)
                    self.complete_postprocessing()
                    # Release hooks also run user-visible work. A control
                    # requested during either hook must reach the same
                    # handler as one requested during gap fill.
                    with self._lock:
                        released_control = self.processing_control()
                        if released_control is None:
                            self._settled_processing_session = session
                    if released_control is not None:
                        raise NativePipelineControlRequestedError(released_control)
                    steps.done(Step.PUBLISH)
                    success = True
                    if summary_skipped:
                        # The quick stop has been honored; any later run of
                        # this owner is a deliberate full pipeline.
                        self.skip_summary = False
                except control_error_types as control:
                    step_error = control
                    try:
                        self.finish_processing_control(control.action)
                        success = True
                        discarded = control.action == "discard" or self._discarded
                        processing_skipped = not discarded
                    except Exception as exc:
                        error = str(exc)
                        log.exception("native processing control failed")
                        runtime.emit_status(
                            f"Processing control failed: {error}", warning=True
                        )
                except Exception as exc:
                    step_error = exc
                    control = None
                    with contextlib.suppress(Exception):
                        control = self.processing_control()
                    if control in {"skip", "discard"}:
                        step_stopped = True
                        try:
                            self.finish_processing_control(control)
                            success = True
                            discarded = control == "discard" or self._discarded
                            processing_skipped = not discarded
                        except Exception as control_exc:
                            error = str(control_exc)
                            log.exception("native processing control failed")
                    else:
                        error = str(exc)
                        log.exception("native post-session pipeline incomplete")
                        runtime.emit_status(
                            f"Post-processing incomplete: {error}", warning=True
                        )
                finally:
                    # Every step ends terminal before pipeline_finished.
                    if steps is not None:
                        hold = success and not (
                            discarded or processing_skipped or review_timed_out
                        )
                        held_steps = (Step.COMPRESS,) if hold else ()
                        steps.close(step_error, stopped=step_stopped, hold=held_steps)
                    with self._lock:
                        self._pipeline_thread = None
                        retry = self._pipeline_retry_requested and not success
                        self._pipeline_retry_requested = False
                    try:
                        on_complete(
                            success,
                            error,
                            summary_skipped=summary_skipped,
                            processing_skipped=processing_skipped,
                            discarded=discarded,
                            review_timed_out=review_timed_out,
                            # Read now: a stop-time rename moves session_dir.
                            recording_address=(
                                None if discarded else session.session_dir.name
                            ),
                        )
                    finally:
                        if steps is not None:
                            steps.close()
                        self.processing_steps = None
                    if retry:
                        self.begin_postprocessing(on_complete)

            from .legacy_reprocessing import record_legacy_start_checkpoint

            record_legacy_start_checkpoint(self)
            self._pipeline_thread = threading.Thread(
                target=run,
                name="scarecrow-native-post-session",
                daemon=True,
            )
            self._pipeline_thread.start()
            self._legacy_reprocessing_start = None
            return True

    def prepare_decision(self, request: DecisionRequest) -> None:
        """Atomically stamp the exact durable wait before blocking."""
        session = self._session
        if session is None:
            raise RuntimeError("decision has no active session")

        if not session.update_active_metadata(
            phase=PHASE_AWAITING_DECISION,
            phase_start=time.strftime("%Y-%m-%dT%H:%M:%S"),
            decision={
                "request_id": request.request_id,
                "kind": request.kind.value,
                "context": request.context,
            },
        ):
            raise RuntimeError("active marker could not record decision wait")

    def prepare_legacy_reprocessing(
        self, session_name: str, expected_digest: str
    ) -> None:
        """Prepare explicitly confirmed legacy work; never used by discovery."""
        self._check_terminal_commit()
        from .legacy_reprocessing import prepare_legacy_reprocessing

        prepare_legacy_reprocessing(self, session_name, expected_digest)

    def rollback_legacy_reprocessing_start(self) -> bool:
        """Restore exact ownership when the prepared worker never started."""
        from .legacy_reprocessing import rollback_legacy_start

        return rollback_legacy_start(self)

    def recover_postprocessing(self, session_name: str | None = None) -> str | None:
        """Discover one exact protected local pipeline or decision journal.

        When `session_name` is given, recover exactly that directory (a bare
        name under the recordings root) instead of requiring auto-discovery
        to find exactly one candidate under it.
        """
        root = Path(self._default_cfg().DEFAULT_RECORDINGS_DIR)
        from scarecrow.pipeline import legacy_interruption_warning

        from .legacy_reprocessing import publish_legacy_warning

        legacy_warning = legacy_interruption_warning(root, session_name)
        self._recovery_warning = legacy_warning
        self._legacy_recovery_published_message = None
        if legacy_warning is not None:
            publish_legacy_warning(self, root, session_name)
        if session_name is not None:
            child = root / session_name
            marker_path = child / ".active"
            if not marker_path.exists():
                return None
            marker = read_active_marker(child)
            checkpoint_exists = NATIVE_PIPELINE.at(child).exists()
            control_exists = NATIVE_PROCESSING_CONTROL.at(child).exists()
            decisions_exist = journal_has_records(child)
            summary_pin_present, pending_summary_pin = summary_source_pin_status(marker)
            protected_evidence = (
                checkpoint_exists
                or control_exists
                or decisions_exist
                or summary_pin_present
            )
            if marker is None:
                if not protected_evidence:
                    return None
                self._recovery_warning = (
                    "Protected session has an unreadable or malformed active marker; "
                    f"manual recovery required: {child.name}"
                )
                return "protected"
            if marker.get("owner") != "local-capture":
                return None
            if summary_pin_present and not pending_summary_pin:
                self._recovery_warning = (
                    "Protected native summary source snapshot is malformed; "
                    f"manual recovery required: {child.name}"
                )
                return "protected"
            interrupted_recording = marker.get("phase") is None
            may_adopt_wavs = (
                (interrupted_recording or pending_summary_pin)
                and not checkpoint_exists
                and not control_exists
                and not session_is_live(child)
            )
            wav_layout = durable_wav_capture_layout(child) if may_adopt_wavs else None
            if (
                wav_layout is None
                and may_adopt_wavs
                and interrupted_recording
                and not summary_pin_present
                and salvage_interrupted_wavs(child)
            ):
                # A killed writer never closed its WAV headers (audit R13).
                wav_layout = durable_wav_capture_layout(child)
            if (
                pending_summary_pin
                and not checkpoint_exists
                and not control_exists
                and wav_layout is None
            ):
                self._recovery_warning = (
                    "Protected native capture has incomplete or unreadable WAV files; "
                    f"manual recovery required: {child.name}"
                )
                return "protected"
            if not protected_evidence and wav_layout is None:
                if interrupted_recording:
                    self._recovery_warning = (
                        "Interrupted recording has incomplete or unreadable WAV files; "
                        f"manual recovery required: {child.name}"
                    )
                    return "protected"
                return None
            decision_only_candidates = (
                [child]
                if decisions_exist
                and not (checkpoint_exists or control_exists or pending_summary_pin)
                and not (interrupted_recording and is_saved_gap_capture(child, marker))
                else []
            )
            candidate_markers = {child: marker}
            all_candidates = [child]
        else:
            if not root.exists():
                return None
            pipeline_candidates: list[Path] = []
            decision_only_candidates = []
            candidate_markers = {}
            wav_layout = None
            for child in sorted(path for path in root.iterdir() if path.is_dir()):
                marker_path = child / ".active"
                if not marker_path.exists():
                    continue
                marker = read_active_marker(child)
                checkpoint_exists = NATIVE_PIPELINE.at(child).exists()
                control_exists = NATIVE_PROCESSING_CONTROL.at(child).exists()
                decisions_exist = journal_has_records(child)
                if marker is None:
                    if not (checkpoint_exists or control_exists or decisions_exist):
                        continue
                    self._recovery_warning = (
                        "Protected session has an unreadable or malformed active "
                        f"marker; manual recovery required: {child.name}"
                    )
                    return "protected"
                if marker.get("owner") != "local-capture":
                    continue
                summary_pin_present, pending_summary_pin = summary_source_pin_status(
                    marker
                )
                if summary_pin_present and not pending_summary_pin:
                    self._recovery_warning = (
                        "Protected native summary source snapshot is malformed; "
                        f"manual recovery required: {child.name}"
                    )
                    return "protected"
                candidate_markers[child] = marker
                if (
                    checkpoint_exists
                    or control_exists
                    or pending_summary_pin
                    or is_saved_gap_capture(child, marker)
                ):
                    pipeline_candidates.append(child)
            all_candidates = pipeline_candidates
            if not all_candidates:
                return None
            if len(all_candidates) != 1:
                self._recovery_warning = (
                    "Multiple protected native sessions require manual recovery"
                )
                return "protected"

        session_dir = all_candidates[0]
        if session_dir in decision_only_candidates:
            with self._lock:
                self._session = Session.open_existing(session_dir)
                self._post_processing_pending = True
                self._postprocessing_resumable = False
                self._recovery_warning = (
                    "Protected native decisions were recovered, but the pipeline "
                    "checkpoint is missing; answers will be saved and manual "
                    "reprocessing is required"
                )
                self._sync_resource_projection(state=ResourceState.CLOSED)
            return "protected"
        checkpoint_path = NATIVE_PIPELINE.at(session_dir)
        control_path = NATIVE_PROCESSING_CONTROL.at(session_dir)
        _pin_present, pinned_summary_source = summary_source_pin_status(
            candidate_markers[session_dir]
        )
        marker_adopted = False
        interrupted_recording = candidate_markers[session_dir].get("phase") is None
        if (
            not checkpoint_path.exists()
            and not control_path.exists()
            and (interrupted_recording or pinned_summary_source)
        ):
            wav_layout = durable_wav_capture_layout(session_dir)
            if wav_layout is None:
                self._recovery_warning = (
                    "Interrupted recording has incomplete or unreadable WAV files; "
                    f"manual recovery required: {session_dir.name}"
                )
                return "protected"
            recovered_session = Session.open_existing(session_dir)
            if not recovered_session.adopt_stale_active_marker(
                candidate_markers[session_dir]
            ):
                self._recovery_warning = (
                    "Interrupted recording ownership changed during recovery; "
                    f"manual recovery required: {session_dir.name}"
                )
                return "protected"
            marker_adopted = True
            # No v1 checkpoint here: summary admission refuses v1, so an
            # unpinned interrupted capture admits v2 from its closed WAVs.
        else:
            recovered_session = Session.open_existing(session_dir)
        try:
            if not checkpoint_path.exists():
                if pinned_summary_source or marker_adopted:
                    if control_path.exists():
                        control = json.loads(control_path.read_text(encoding="utf-8"))
                        segments = int(control["n_segments"])
                        sys_audio = bool(control["sys_audio_enabled"])
                    elif wav_layout is not None:
                        segments, sys_audio = wav_layout
                    else:
                        raise ValueError("pinned recovery metadata is unavailable")
                    checkpoint = None
                else:
                    control = json.loads(control_path.read_text(encoding="utf-8"))
                    DurableDecisionAdapter._atomic_write(
                        checkpoint_path,
                        {
                            "version": 1,
                            "completed": [],
                            "n_segments": int(control["n_segments"]),
                            "sys_audio_enabled": bool(control["sys_audio_enabled"]),
                            "skip_summary": bool(control.get("skip_summary", False)),
                        },
                    )
            if checkpoint_path.exists():
                checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
                if not isinstance(checkpoint, dict) or checkpoint.get(
                    "version"
                ) not in {
                    1,
                    2,
                }:
                    raise ValueError("unsupported checkpoint")
                segments = int(checkpoint["n_segments"])
                sys_audio = bool(checkpoint["sys_audio_enabled"])
            if segments < 1:
                raise ValueError("invalid segment count")
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            self._recovery_warning = (
                "Protected native pipeline checkpoint is malformed; manual "
                f"recovery required: {session_dir.name}"
            )
            return "protected"
        if not marker_adopted and not recovered_session.adopt_stale_active_marker(
            candidate_markers[session_dir]
        ):
            self._recovery_warning = (
                "Protected native pipeline ownership changed during recovery; "
                f"manual recovery required: {session_dir.name}"
            )
            return "protected"
        with self._lock:
            self._session = recovered_session
            self._segment = segments
            self._sys_audio = sys_audio
            self._post_processing_pending = True
            self._postprocessing_resumable = True
            # A recovered pipeline always resumes into the summary steps; the
            # persisted "skip_summary" flag records the original quick stop
            # but never suppresses recovery.
            self._skip_summary = False
            self._sync_resource_projection(state=ResourceState.CLOSED)
        return "resumable"

    @property
    def postprocessing_resumable(self) -> bool:
        """Whether durable evidence is sufficient to restart pipeline work."""
        with self._lock:
            return self._postprocessing_resumable

    @property
    def recovery_warning(self) -> str | None:
        """Bounded actionable recovery warning, when automatic resume is unsafe."""
        with self._lock:
            return self._recovery_warning

    @property
    def skip_summary(self) -> bool:
        """Whether post-processing summary generation should be skipped."""
        with self._lock:
            return self._skip_summary

    @skip_summary.setter
    def skip_summary(self, value: bool) -> None:
        with self._lock:
            self._skip_summary = bool(value)

    def request_processing_control(self, action: str) -> dict[str, object]:
        """Persist a skip/discard intent without interrupting an active writer."""
        if action not in {"skip", "discard"}:
            raise ValueError("processing control must be skip or discard")
        with self._lock:
            session = self._session
            if session is None:
                raise RuntimeError("processing session is unavailable")
            if self._settled_processing_session is session:
                raise RuntimeError("processing controls are settled")
            path = NATIVE_PROCESSING_CONTROL.at(session.session_dir)
            existing = self.processing_control()
            effective = "discard" if "discard" in {existing, action} else "skip"
            payload = {
                "version": 1,
                "action": effective,
                "requested_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "n_segments": self._segment,
                "sys_audio_enabled": self._sys_audio,
                "skip_summary": self.skip_summary,
            }
            atomic_write_bytes(
                path,
                json.dumps(payload, sort_keys=True, separators=(",", ":")).encode(),
            )
        return {"action": effective, "pending": True}

    def processing_control(self) -> str | None:
        """Return the durable processing intent, failing closed if malformed."""
        with self._lock:
            session = self._session
            if session is None:
                return None
            path = NATIVE_PROCESSING_CONTROL.at(session.session_dir)
            if not path.exists():
                return None
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                action = payload.get("action") if payload.get("version") == 1 else None
            except (OSError, json.JSONDecodeError, AttributeError) as exc:
                raise RuntimeError("processing control is malformed") from exc
            if action not in {"skip", "discard"}:
                raise RuntimeError("processing control is malformed")
            return str(action)

    def finish_processing_control(self, action: str) -> str | None:
        """Apply a durable control after the active pipeline stage has unwound."""
        with self._lock:
            session = self._session
        if session is None:
            return None
        source = session.session_dir
        control_path = NATIVE_PROCESSING_CONTROL.at(source)
        if action == "skip":
            self.complete_postprocessing()
            # Request admission and final consumption share this short lock;
            # release callbacks above may still upgrade Skip to Discard.
            with self._lock:
                if self.processing_control() == "discard":
                    action = "discard"
                else:
                    control_path.unlink(missing_ok=True)
                    self._settled_processing_session = session
            if action == "skip":
                self._runtime_status("Remaining processing skipped")
                return str(source)
        if action != "discard":
            raise ValueError("processing control must be skip or discard")
        target = source.parent / ".discarded" / source.name
        target.parent.mkdir(parents=True, exist_ok=True)
        source.rename(target)
        try:
            (target / ".active").unlink(missing_ok=True)
        except OSError:
            # Do not leave a protected marker in ``.discarded``.  Restore the
            # original path so a later recovery/cleanup pass can retry.
            with contextlib.suppress(OSError):
                target.rename(source)
            raise
        with self._lock:
            self._post_processing_pending = False
            self._session = None
            self._discarded = True
            self._sync_resource_projection(state=ResourceState.EMPTY)
        self._runtime_status("Recording discarded")
        return str(target)
