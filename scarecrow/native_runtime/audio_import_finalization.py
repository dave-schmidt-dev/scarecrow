"""Status, cancellation, and recovery for audio-import jobs."""

from __future__ import annotations

import contextlib
from datetime import datetime
from typing import Any

from scarecrow.capture_lifecycle import OperationKind
from scarecrow.native_runtime.audio_import_publication import (
    RuntimeAudioImportPublicationMixin,
)
from scarecrow.native_runtime.audio_import_storage import (
    TERMINAL_STATES as _TERMINAL_STATES,
)
from scarecrow.native_runtime.audio_import_storage import (
    import_error_code,
)
from scarecrow.native_runtime.audio_import_storage import (
    safe_digest as _safe_digest,
)
from scarecrow.native_runtime.audio_import_storage import (
    safe_uuid as _safe_uuid,
)


class RuntimeAudioImportFinalizationMixin(RuntimeAudioImportPublicationMixin):
    """Complete, recover or hold one already-admitted import."""

    def import_audio_status(self, intent_id: str, intent_digest: str) -> dict[str, Any]:
        return self._status_for_job(self._verified_import_job(intent_id, intent_digest))

    def _verified_import_job(
        self, intent_id: str, intent_digest: str
    ) -> dict[str, Any]:
        intent_id = _safe_uuid(intent_id)
        intent_digest = _safe_digest(
            intent_digest, "invalid_audio_import_intent_digest"
        )
        self._check_audio_import_root()
        with self._audio_import_lock:
            job = self._audio_import_jobs.get(intent_id)
            if job is None:
                job = self._load_audio_import_job(intent_id)
                self._audio_import_jobs[intent_id] = job
        if job["intent_digest"] != intent_digest:
            raise ValueError("audio_import_intent_digest_mismatch")
        return job

    def cancel_import_audio(self, intent_id: str, intent_digest: str) -> dict[str, Any]:
        job = self._verified_import_job(intent_id, intent_digest)
        with job["lock"]:
            if job["committed"]:
                recording_id = job["recording_id"]
                if not recording_id:
                    raise ValueError("audio_import_committed_identity_missing")
                if job["state"] == "completed":
                    return self._status_for_job(job)
                job["cancel"].set()
            else:
                job["cancel"].set()
                if not job["worker_running"]:
                    self._cleanup_uncommitted_import(job)
                    job.update(
                        state="cancelled", phase="cancelled", error="import_cancelled"
                    )
                    self._persist_audio_import_job(job)
                    return self._status_for_job(job)
                job.update(state="cancelling", phase="cancelling")
                self._persist_audio_import_job(job)
                return self._status_for_job(job)
        hold = getattr(self, "hold_imported_postprocessing", None)
        if callable(hold):
            with contextlib.suppress(ValueError):
                hold(recording_id)
        with job["lock"]:
            job["phase"] = "held"
            job["updated_at"] = (
                datetime.now().astimezone().isoformat(timespec="seconds")
            )
            self._persist_audio_import_job(job)
        return self._status_for_job(job)

    def resume_import_audio(self, intent_id: str, intent_digest: str) -> dict[str, Any]:
        job = self._verified_import_job(intent_id, intent_digest)
        with job["lock"]:
            if job["committed"]:
                recording_id = job["recording_id"]
                if not recording_id:
                    raise ValueError("audio_import_committed_identity_missing")
                status = self._status_for_job(job)
                if status["state"] == "completed":
                    return status
                if self._import_capture_busy_for_resume(recording_id):
                    return status
            else:
                if job["state"] == "cancelled":
                    return self._status_for_job(job)
                if job["worker_running"]:
                    return self._status_for_job(job)
        if job["committed"]:
            start = getattr(self, "start_imported_postprocessing", None)
            if not callable(start):
                raise ValueError("imported postprocessing unavailable")
            try:
                start(recording_id, job["intent_id"], job["intent_digest"])
            except Exception as exc:
                if self._import_capture_busy_for_resume(recording_id):
                    return self._status_for_job(job)
                raise ValueError(import_error_code(exc)) from exc
            return self._status_for_job(job)
        self._start_import_audio_worker(job)
        return self._status_for_job(job)

    def _import_capture_busy_for_resume(self, recording_id: str) -> bool:
        active = self.lifecycle.active
        state = self.state.value
        capture = self.capture
        if state == "processing":
            current = getattr(capture, "_import_processing_session", None)
            if current is None:
                current = getattr(capture, "_session", None)
            same_recording = (
                current is not None
                and current.session_dir.name == recording_id
                and current.session_dir.parent == self.document_store.recordings_root
            )
            thread = getattr(capture, "_pipeline_thread", None)
            if same_recording and not (thread is not None and thread.is_alive()):
                return bool(
                    (active is not None and active.token.kind is OperationKind.STOP)
                    or getattr(self, "_archive_start_pending", False)
                )
            return True
        return bool(
            state in {"recording", "paused"}
            or (active is not None and active.token.kind is OperationKind.STOP)
            or getattr(self, "_archive_start_pending", False)
        )

    def drain_audio_import_jobs_for_start(self) -> None:
        """Pause imports without deleting owned media before capture admission."""
        with self._audio_import_lock:
            jobs = list(self._audio_import_jobs.values())
        for job in jobs:
            with job["lock"]:
                if (
                    job["committed"]
                    or job["state"] in _TERMINAL_STATES
                    or job["state"] == "failed"
                ):
                    continue
                if not job["worker_running"]:
                    job.update(
                        state="deferred",
                        phase="transcribing" if job["stage_claimed"] else "claiming",
                        error=None,
                    )
                    self._persist_audio_import_job(job)


__all__ = ["RuntimeAudioImportFinalizationMixin"]
