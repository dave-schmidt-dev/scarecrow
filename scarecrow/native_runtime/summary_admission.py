"""Immutable summary admission and digest-verified checkpoint helpers."""

from __future__ import annotations

import contextlib
import json
import time
import uuid
from dataclasses import replace
from pathlib import Path

from scarecrow.archive_model_worker import drain_child
from scarecrow.atomic_io import atomic_write_bytes, fsync_directory
from scarecrow.components.assets import inspect_asset, verify_with_owner
from scarecrow.components.settings_store import Selection
from scarecrow.prior_context.admission import admit_with_prior_context
from scarecrow.recording_document import DocumentReadOnlyError
from scarecrow.session import read_active_marker
from scarecrow.session_layout import (
    NATIVE_PIPELINE,
    SUMMARY_REQUESTS,
    SUMMARY_VERSIONS,
    state_dir,
)
from scarecrow.summarizer.backends import (
    GenerationSettings,
    SummaryJob,
)
from scarecrow.summarizer.generation import (
    GenerationAdmission,
)
from scarecrow.summarizer.requests import canonical, digest, safe_id
from scarecrow.summarizer.stored_snapshot import admission_events
from scarecrow.summarizer.versions import (
    _read_regular,
    _write_exclusive,
    read_summary_version,
)

from .automatic_reports import persist_current_automatic_report_status


def atomic_json(path: Path, value: dict):
    """Fsync bounded metadata then atomically replace in its explicit namespace."""
    atomic_write_bytes(path, canonical(value), mode=0o600)


def persist_admission(store, admission: GenerationAdmission):
    """Exclusive immutable request blob; never pre-populate the call journal."""
    with store.trash_fence.acquire(admission.to_dict()["recording_id"]) as permit:
        result = _persist_admission(store, admission, permit)
        permit.check_current()
        return result


def _persist_admission(store, admission, permit):
    value = admission.to_dict()
    session = store.validate_address(value["recording_id"])
    directory = SUMMARY_REQUESTS.at(session)
    if directory.is_symlink():
        raise ValueError("admission_namespace_symlink")
    directory.mkdir(mode=0o700, exist_ok=True)
    path = directory / (safe_id(value["admission_id"]) + ".admission.json")
    permit.check_current()
    try:
        _write_exclusive(path, admission.canonical_json)
        fsync_directory(directory)
        fsync_directory(state_dir(session))
    except FileExistsError:
        if _read_regular(path) != admission.canonical_json:
            raise ValueError("admission_collision") from None
    return {"admission_id": value["admission_id"], "admission_digest": admission.sha256}


def load_admission(store, recording_id, reference):
    """Read verified immutable bytes without future configuration discovery."""
    with store.trash_fence.acquire(recording_id) as permit:
        result = _load_admission(store, recording_id, reference)
        permit.check_current()
        return result


def resume_admission(store, recording_id, reference):
    """Load a checkpointed admission, or its retry when that attempt failed.

    A failed attempt never reruns under its own id; the pipeline's next
    checkpoint write binds the returned retry admission.
    """
    from scarecrow.summarizer.admission_retry import retry_failed_admission

    admission = load_admission(store, recording_id, reference)
    return retry_failed_admission(store, admission) or admission


def _load_admission(store, recording_id, reference):
    session = store.validate_address(recording_id)
    directory = SUMMARY_REQUESTS.at(session)
    if directory.is_symlink():
        raise ValueError("admission_namespace_symlink")
    raw = _read_regular(
        directory / (safe_id(reference["admission_id"]) + ".admission.json")
    )
    try:
        admission = GenerationAdmission(raw)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("malformed_immutable_admission") from exc
    if (
        admission.sha256 != reference["admission_digest"]
        or admission.to_dict()["recording_id"] != recording_id
    ):
        raise ValueError("admission_identity_mismatch")
    return admission


_CURRENT_SELECTION = object()


def _summary_job_identity(payload):
    """Compare frozen job identity while allowing qualification to add a receipt."""
    value = json.loads(canonical(payload))
    selection = value.get("selection")
    if isinstance(selection, dict):
        selection.pop("receipt", None)
    return canonical(value)


def persist_summary_job_snapshot(session, job):
    """Bind a pre-admission source to the protected recording for safe retry."""
    checkpoint = NATIVE_PIPELINE.at(session.session_dir)
    if checkpoint.exists():
        value = json.loads(_read_regular(checkpoint))
        if (
            isinstance(value, dict)
            and value.get("version") == 2
            and value.get("admission")
        ):
            return
    payload = job.to_payload()
    raw = canonical(payload)
    if len(raw) > 65536:
        raise ValueError("Frozen summary source exceeds capacity")
    marker = read_active_marker(session.session_dir)
    if marker is None or marker.get("owner") != "local-capture":
        raise ValueError("Protected recording marker is unavailable for source pin")
    existing = marker.get("summary_job")
    if existing is not None:
        if _summary_job_identity(existing) != _summary_job_identity(payload):
            raise ValueError(
                "Protected recording already pins a different summary source"
            )
        return
    update = getattr(session, "update_active_metadata", None)
    if not callable(update) or not update(summary_job=payload):
        raise ValueError("Protected recording could not persist its summary source")


def _recovered_summary_job(session):
    """Restore a source bound before admission, never from mutable settings."""
    marker = read_active_marker(session.session_dir)
    payload = marker.get("summary_job") if marker is not None else None
    if payload is None:
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("selection"), dict):
        raise ValueError("Persisted summary source snapshot is malformed")
    if payload["selection"].get("invalidated") is True:
        raise ValueError(
            "Persisted summary source was invalidated; select a source again"
        )
    try:
        return SummaryJob.from_payload(payload)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"Persisted summary source is unusable: {exc}") from exc


def _capture_summary_job(
    runtime,
    source_cfg,
    session,
    *,
    selection=_CURRENT_SELECTION,
    progress=lambda _: None,
):
    """Recovery job bytes precede future configuration and selection lookup."""
    checkpoint = NATIVE_PIPELINE.at(session.session_dir)
    if checkpoint.exists():
        try:
            value = json.loads(_read_regular(checkpoint))
            if not isinstance(value, dict):
                raise ValueError("malformed_native_pipeline_checkpoint")
            if value.get("version") == 2 and value.get("admission"):
                admission = load_admission(
                    runtime.document_store, session.session_dir.name, value["admission"]
                )
                return SummaryJob.from_payload(admission.to_dict()["job"])
            if value.get("version") == 2:
                raise ValueError("version_2_checkpoint_missing_immutable_admission")
            if value.get("version") == 1:
                return None
            raise ValueError("unsupported_native_pipeline_checkpoint")
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise ValueError(
                f"Immutable summary recovery snapshot is unavailable: {exc}"
            ) from exc
    recovered = _recovered_summary_job(session)
    if recovered is not None:
        return recovered
    if selection is _CURRENT_SELECTION:
        selection = runtime.component_selection_snapshot()
    if selection is None:
        # Recovery has no live START cache. An unpinned recording may use the
        # documented production default, but never the mutable selection store.
        selection = Selection()
    if selection.asset is None and not selection.invalidated:
        from scarecrow.summarizer.gguf_discovery import _discover_gguf

        progress("Resolving the configured production summarizer")
        path = _discover_gguf(None)
        if path is None:
            raise FileNotFoundError(
                "No configured production summary GGUF is available"
            )
        asset = inspect_asset(path, progress=progress)
        selection = Selection(revision=selection.revision, asset=asset)
    return SummaryJob(
        selection,
        GenerationSettings.for_asset(
            selection.asset,
            source_cfg.SUMMARIZER_OUTPUT_BUDGET,
            chars_per_token=source_cfg.SUMMARIZER_CHARS_PER_TOKEN,
        ),
    )


def qualify_summary_job(job, owner, *, progress=lambda _: None):
    """Attach an existing owner's receipt to this job's exact frozen asset."""
    selection = job.selection
    if selection.invalidated:
        raise ValueError(
            "Captured summarizer selection was invalidated; select an asset again"
        )
    asset = selection.asset
    if asset is None:
        raise ValueError("Captured summarizer asset is unavailable")
    if selection.receipt is not None:
        if (
            selection.receipt.asset_sha256 != asset.sha256
            or getattr(owner, "owner_id", None) != selection.receipt.owner_id
        ):
            raise ValueError("Captured summarizer receipt does not match its owner")
        progress("Validating captured summarizer asset identity")
        if inspect_asset(asset.path, progress=progress) != asset:
            raise ValueError("Captured summarizer asset changed")
        return job
    if owner is None:
        raise ValueError("Processing owner is unavailable to qualify the summarizer")
    receipt = verify_with_owner(asset, owner, progress)
    return replace(job, selection=replace(selection, receipt=receipt))


def _prepare_pipeline_admission(
    store,
    session,
    job,
    *,
    skip_summary=False,
    context=None,
    task_guidance=None,
    live_draft=None,
    context_budget=None,
    n_segments=None,
    sys_audio_enabled=False,
    template=None,
    _permit,
):
    """Persist frozen snapshot/job/context before the existing worker is launched."""
    from scarecrow.pipeline import NativePipelineIncompleteError

    if skip_summary:
        return None
    recording_id = session.session_dir.name
    checkpoint = NATIVE_PIPELINE.at(session.session_dir)
    if checkpoint.exists():
        prior = json.loads(_read_regular(checkpoint))
        if prior.get("version") != 2:
            raise NativePipelineIncompleteError(
                "legacy pipeline checkpoint requires explicit admission"
            )
        if prior.get("admission"):
            existing = load_admission(store, recording_id, prior["admission"])
            from scarecrow.summarizer.generation_inputs import (
                assert_recovery_ready,
            )

            recovered = assert_recovery_ready(session.session_dir)
            existing_value = existing.to_dict()
            if existing_value.get("speech_recovery") == recovered.recovery_identity:
                return existing
            current_doc = store.load_document(recording_id)
            current_snapshot = store.snapshot_for_job(
                recording_id, current_doc.revision
            )
            current_revision = current_snapshot.to_dict()["revision"]
            admission_id = (
                "summary-"
                + digest(
                    canonical(
                        {
                            "prior_admission": existing_value["admission_id"],
                            "speech_recovery": recovered.recovery_identity,
                            "revision": current_revision,
                            "input_digest": current_snapshot.input_digest,
                        }
                    )
                )[:32]
            )
            from scarecrow.summarizer.generation import admit_generation

            rich = existing_value.get("rich_transcript", {})
            pinned_job = SummaryJob.from_payload(existing_value["job"])
            refreshed = admit_generation(
                store,
                recording_id,
                current_revision,
                pinned_job,
                admission_id=admission_id,
                context_budget=existing_value["context_budget"],
                context=existing_value.get("context", ""),
                task_guidance=existing_value.get("task_guidance", ""),
                live_draft=existing_value.get("live_draft", ""),
                template=existing_value.get("template"),
                prior_context=existing_value.get("prior_context"),
                citations=rich.get("mode") != "uncited",
                connected_sources=rich.get("connected_sources", ()),
                rich_context=existing_value.get("rich_context"),
            )
            reference = persist_admission(store, refreshed)
            _permit.check_current()
            completed = set(prior.get("completed", []))
            completed.difference_update({"summarize", "review"})
            updated = {
                **prior,
                "completed": sorted(completed),
                "admission": reference,
            }
            updated.pop("summary_version", None)
            updated.pop("review_version", None)
            atomic_json(
                checkpoint,
                updated,
            )
            return refreshed
    if job is None or not job.selection.load_verified:
        raise ValueError(
            "Pinned selection is unavailable: qualified_selection_required"
        )
    if store.validate_address(recording_id) != session.session_dir.resolve():
        raise ValueError("recording_address_mismatch")
    from scarecrow.summarizer.live_draft import load_live_draft
    from scarecrow.summarizer.prompts import (
        _load_permanent_context,
        _validated_task_guidance,
    )

    if context is None:
        context = _load_permanent_context()
    if task_guidance is None:
        task_guidance = _validated_task_guidance(session.session_dir)
    if live_draft is None:
        live_draft = load_live_draft(session.session_dir)
    admission = admit_with_prior_context(
        store,
        recording_id,
        session.session_dir,
        job,
        admission_id_factory=lambda: "summary-" + uuid.uuid4().hex,
        context_budget=context_budget,
        context=context,
        task_guidance=task_guidance,
        live_draft=live_draft,
        template=template,
    )
    reference = persist_admission(store, admission)
    _permit.check_current()
    atomic_json(
        checkpoint,
        {
            "version": 2,
            "completed": [],
            "summary_job": job.to_payload(),
            "admission": reference,
            "n_segments": n_segments
            or 1
            + sum(
                e.get("type") == "segment_boundary"
                for e in admission_events(admission.to_dict())
            ),
            "sys_audio_enabled": sys_audio_enabled,
            "skip_summary": False,
        },
    )
    return admission


def version_reference(session, version_id):
    version = read_summary_version(session, version_id)
    return {
        "version_id": version.version_id,
        "manifest_digest": digest(version.manifest_json),
        "summary_digest": digest(version.summary_bytes),
    }


def reference_path(session, reference):
    actual = version_reference(session, reference["version_id"])
    if actual != reference:
        raise ValueError("checkpoint_version_drift")
    return SUMMARY_VERSIONS.at(session) / reference["version_id"] / "summary.md"


def _select_path(store, recording_id, path, expected_revision):
    from scarecrow.summarizer.targeted_edits import freeze_parent

    session = store.validate_address(recording_id)
    _, parent = freeze_parent(session, path)
    if parent["origin"] != "version":
        raise ValueError("verified_version_required")
    current = store.snapshot_for_job(recording_id, expected_revision)
    if current.selected_summary_version_id == parent["version_id"]:
        return path
    store.select_summary_version(
        recording_id,
        parent["version_id"],
        expected_revision,
        "pipeline-select-" + digest(parent["version_id"].encode()),
    )
    return path


def capture_summary_job(runtime, source_cfg, session, **options):
    """Hold source ownership across checkpoint and captured-configuration reads."""
    with runtime.document_store.trash_fence.acquire(session.session_dir.name) as permit:
        result = _capture_summary_job(runtime, source_cfg, session, **options)
        permit.check_current()
        return result


def prepare_pipeline_admission(store, session, job, **options):
    """Fence the complete immutable admission/checkpoint transaction."""
    if options.get("skip_summary", False):
        return None
    with store.trash_fence.acquire(session.session_dir.name) as permit:
        return _prepare_pipeline_admission(
            store, session, job, _permit=permit, **options
        )


def select_path(store, recording_id, path, expected_revision):
    """Keep the verified parent read and summary selection under one permit."""
    with store.trash_fence.acquire(recording_id) as permit:
        result = _select_path(store, recording_id, path, expected_revision)
        permit.check_current()
        return result


class SummaryAdmissionMixin:
    """Root permits for the existing passive archive and post-session owners."""

    def admit_archive_job(self, *, recording_id, **request):
        """Retain root authority from passive admission through the actual worker."""
        permit = self.document_store.trash_fence.acquire(recording_id)
        try:
            return self._admit_archive_job(
                recording_id=recording_id, _permit=permit, **request
            )
        except BaseException:
            with self._archive_jobs_lock:
                for job in self._archive_jobs.values():
                    if job.get("permit") is permit:
                        job["cancel"].set()
                        job["state"] = "failed"
                        worker = job.get("worker")
                        if worker is None or (
                            not worker.is_alive() and job.get("reaped")
                        ):
                            job.pop("permit", None)
            raise
        finally:
            with self._archive_jobs_lock:
                if not any(
                    job.get("permit") is permit for job in self._archive_jobs.values()
                ):
                    permit.release()

    def start_archive_job(self, intent_id):
        """Try the shared post-session lane; deferred jobs retain their exact intent."""
        while True:
            with self._archive_jobs_lock:
                job = self._archive_jobs[safe_id(intent_id)]
                frozen = json.loads(job["raw"])
                permit = job.get("permit")
            if frozen.get("automatic") is True:
                from .automatic_reports import (
                    _read_automatic_status,
                    _speaker_publication_is_current,
                    _update_automatic_status,
                )

                status = (
                    _read_automatic_status(
                        self._archive_directory(frozen["recording_id"], intent_id)
                    )
                    or {}
                )
                if not _speaker_publication_is_current(
                    self, frozen["recording_id"], status
                ):
                    with self._archive_jobs_lock:
                        job.update(
                            state="deferred", error="speaker_publication_unproven"
                        )
                    _update_automatic_status(
                        self,
                        frozen["recording_id"],
                        intent_id,
                        state="deferred",
                        error="speaker_publication_unproven",
                        intent_digest=digest(job["raw"]),
                    )
                    return self.archive_job_status(intent_id)
            acquired = permit is None
            if acquired:
                permit = self.document_store.trash_fence.acquire(frozen["recording_id"])
            try:
                try:
                    permit.check_current()
                    if frozen.get("automatic") is True:
                        if permit.address != frozen["recording_id"]:
                            raise ValueError("archive_permit_changed")
                    elif frozen["archive_permit"] != {
                        "identity": permit.identity,
                        "address": permit.address,
                        "generation": permit.generation,
                    }:
                        raise ValueError("archive_permit_changed")
                except DocumentReadOnlyError:
                    # A finished worker's release task can drop the job's
                    # permit right after it was read above. That permit is
                    # stale, not the recording; re-read instead of failing.
                    with self._archive_jobs_lock:
                        stale = not acquired and job.get("permit") is not permit
                    if not stale:
                        raise
                    continue
                status = self._start_archive_job(
                    intent_id, permit, borrowed=not acquired
                )
                if status is not None:
                    if frozen.get("automatic") is True:
                        persist_current_automatic_report_status(self, intent_id)
                    return status
            finally:
                if acquired:
                    with self._archive_jobs_lock:
                        if job.get("permit") is not permit:
                            permit.release()

    def cancel_archive_job(self, intent_id):
        """Signal cancellation immediately; Start performs the bounded drain."""
        with self._archive_jobs_lock:
            job = self._archive_jobs[safe_id(intent_id)]
            was_running = job["state"] == "running"
            job["cancel"].set()
            if job["state"] != "completed":
                job["state"] = "cancelled"
            worker = job.get("worker")
            if not was_running and (
                worker is None or (not worker.is_alive() and job.get("reaped"))
            ):
                held = job.pop("permit", None)
                if held is not None:
                    held.release()
            child = (
                self._archive_model_child
                if self._archive_active_intent == intent_id
                else None
            )
        if child is not None:
            # Cancellation acknowledgement never waits on the pipe or C call.
            self._archive_executor.submit(
                lambda: drain_child(child, time.monotonic() + 4.0)
            )
        return self.archive_job_status(intent_id)

    def start_pending_postprocessing(self):
        """Retain the existing post-session owner's lease through its final callback."""
        session = getattr(self.capture, "session", None)
        if session is None:
            return super().start_pending_postprocessing()
        permit = self.document_store.trash_fence.acquire(session.session_dir.name)
        try:
            permit.check_current()
            started = super().start_pending_postprocessing()
            worker = (
                getattr(self.capture, "_pipeline_thread", None) if started else None
            )
            if worker is None or not worker.is_alive():
                return started
            with self._archive_jobs_lock:
                if self._postprocessing_root_permit is not None:
                    return started
                self._postprocessing_root_permit = permit
                self._postprocessing_root_worker = worker
            # Submission failure retains authority until bounded explicit drain.
            with contextlib.suppress(RuntimeError):
                self._archive_executor.submit(
                    lambda: self._release_postprocessing_permit(worker)
                )
            permit = None
            return started
        finally:
            if permit is not None:
                permit.release()

    def _release_postprocessing_permit(self, worker):
        worker.join()
        with self._archive_jobs_lock:
            if self._postprocessing_root_worker is worker:
                permit = self._postprocessing_root_permit
                self._postprocessing_root_permit = self._postprocessing_root_worker = (
                    None
                )
                if permit is not None:
                    permit.release()
