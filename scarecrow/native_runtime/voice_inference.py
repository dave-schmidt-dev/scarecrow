"""Runtime commands for isolated excerpt-embedding jobs and pending references.

The serving process only resolves the canonical PCM, enqueues a bounded job and
reads state. Status, cancel and stop never wait on inference; the supervisor
(created lazily on first submit) owns the isolated child. Real source spans
stay unavailable until a trusted provider exists, and a missing artifact
reports ``unavailable`` while names persist.
"""

from __future__ import annotations

import math
import threading
import time
from concurrent.futures import Future
from pathlib import Path

from scarecrow.capture_executor import RuntimeCommandError
from scarecrow.capture_lifecycle import (
    OperationHandle,
    OperationKind,
    OperationOutcome,
    OperationState,
    OperationToken,
)
from scarecrow.diarizer.excerpt_embeddings import (
    ExcerptEmbedding,
    ExcerptEmbeddingError,
    build_provenance,
)
from scarecrow.recording_document import DocumentConflictError, DocumentValidationError
from scarecrow.runtime_protocol import CommandName, RuntimeErrorCode, RuntimeResponse
from scarecrow.voice_excerpt_audio import PCMError, decode_source_span
from scarecrow.voice_inference_protocol import AdapterPin
from scarecrow.voice_inference_supervisor import (
    QueueFullError,
    VoiceInferenceSupervisor,
)
from scarecrow.voice_reference_store import ReferenceError, VoiceReferenceStore

from .managed_voice import manage_managed_voice
from .people_management import PEOPLE_ACTIONS, manage_people
from .voice_management import MANAGE_ACTIONS, manage_reference
from .voices import SyntheticSourceSpan, _artifact_digest, _sha

# Declared operation deadlines (seconds) for the non-blocking commands.
STATUS_DEADLINE_S = 0.5
STOP_DEADLINE_S = 6.0
_SUBMIT_KEYS = {
    "recording_id",
    "entry_id",
    "expected_revision",
    "expected_source_sha256",
    "snapshot_digest",
}
_MAX_TEXT = 128


def _text(payload: dict, key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not 0 < len(value.encode()) <= _MAX_TEXT:
        raise PCMError(f"{key} must be a bounded non-empty string")
    return value


class RuntimeVoiceInferenceMixin:
    """Voice inference and pending-reference commands for the coordinator."""

    def _init_voice_inference(self, pin, supervisor_kwargs, reference_path) -> None:
        self._vi_pin: AdapterPin | None = pin
        self._vi_kwargs = dict(supervisor_kwargs or {})
        self._vi_lock = threading.Lock()
        self._vi_supervisor: VoiceInferenceSupervisor | None = None
        self._vi_sources: dict[str, str] = {}
        self._vi_reference_path = Path(reference_path) if reference_path else None
        self._vi_store: VoiceReferenceStore | None = None
        self._vi_voices_enabled = True  # rollback switch for Voices management

    def shutdown_voice_inference(self) -> None:
        """Stop the child (bounded, idempotent)."""
        with self._vi_lock:
            sup, self._vi_supervisor = self._vi_supervisor, None
            self._vi_sources.clear()
        enrollment = getattr(self, "_managed_voice_enrollment", None)
        if enrollment is not None:
            enrollment.invalidate()
        if sup is not None:
            sup.stop()

    # -- helpers -----------------------------------------------------------
    def _vi_get_supervisor(self) -> VoiceInferenceSupervisor:
        with self._vi_lock:
            if self._vi_pin is None:
                raise RuntimeCommandError(
                    RuntimeErrorCode.UNAVAILABLE, "voice inference is not configured"
                )
            if self._vi_supervisor is None:
                self._vi_supervisor = VoiceInferenceSupervisor(
                    self._vi_pin, **self._vi_kwargs
                )
            return self._vi_supervisor

    def _vi_reference_store(self) -> VoiceReferenceStore:
        with self._vi_lock:
            if self._vi_store is None:
                path = self._vi_reference_path or (
                    self.document_store.recordings_root / "voice_references.json"
                )
                self._vi_store = VoiceReferenceStore(path)
            return self._vi_store

    def _vi_resolve_pcm(self, payload: dict):
        provider = self._voice_clip_test_provider
        if provider is None:
            raise RuntimeCommandError(
                RuntimeErrorCode.UNAVAILABLE,
                "source artifact unavailable until source/span qualification",
            )
        if set(payload) != _SUBMIT_KEYS:
            raise PCMError("submit requires exactly the clip guard fields")
        recording, entry = _text(payload, "recording_id"), _text(payload, "entry_id")
        revision = payload["expected_revision"]
        if type(revision) is not int or revision < 0:
            raise PCMError("expected_revision must be a non-negative integer")
        if not _sha(payload["expected_source_sha256"]) or not _sha(
            payload["snapshot_digest"]
        ):
            raise PCMError("source and snapshot digests must be SHA256")
        snapshot = self.document_store.snapshot_for_job(recording, revision).to_dict()
        if (
            snapshot["source_digest"] != payload["expected_source_sha256"]
            or snapshot["projection_digest"] != payload["snapshot_digest"]
        ):
            raise DocumentConflictError("stale source or snapshot")
        if not any(
            e["entry_id"] == entry and not e["is_deleted"] for e in snapshot["entries"]
        ):
            raise PCMError("unknown or deleted entry")
        span = provider(snapshot, entry)
        if not isinstance(span, SyntheticSourceSpan) or not _sha(span.artifact_sha256):
            raise PCMError("provider must return explicit span provenance")

        def noop() -> None:
            return None

        artifact = _artifact_digest(Path(span.path), noop)
        if artifact != span.artifact_sha256:
            raise DocumentConflictError("source artifact digest changed")
        pcm = decode_source_span(
            span.path, start_frame=span.start_frame, frame_count=span.frame_count
        )
        return pcm, artifact

    # -- command handlers (each returns a payload or raises) ---------------
    def _vi_submit(self, command) -> dict:
        pcm, artifact = self._vi_resolve_pcm(command.payload)
        sup = self._vi_get_supervisor()
        try:
            job_id = sup.submit(pcm)
        except QueueFullError as exc:
            raise RuntimeCommandError(RuntimeErrorCode.BUSY, str(exc)) from exc
        except RuntimeError as exc:
            raise RuntimeCommandError(RuntimeErrorCode.SHUTTING_DOWN, str(exc)) from exc
        with self._vi_lock:
            self._vi_sources[job_id] = artifact
        return {"job_id": job_id, "artifact_sha256": pcm.metadata.sha256}

    def _vi_status(self) -> dict:
        with self._vi_lock:
            sup = self._vi_supervisor
        if sup is None:
            return {"started": False, "stopped": False, "jobs": {}}
        return {"started": True, **sup.status()}

    def _vi_cancel(self, command) -> dict:
        job_id = _text(command.payload, "job_id")
        with self._vi_lock:
            sup = self._vi_supervisor
        return {"job_id": job_id, "cancelled": bool(sup and sup.cancel(job_id))}

    def _vi_stop(self) -> dict:
        self.shutdown_voice_inference()
        return {"stopped": True}

    def _vi_reference(self, command) -> dict:
        payload = command.payload
        action = payload.get("action")
        if isinstance(action, str) and action.startswith("managed_"):
            if not self._vi_voices_enabled:
                raise RuntimeCommandError(
                    RuntimeErrorCode.UNAVAILABLE, "Voices is disabled"
                )
            return manage_managed_voice(self, payload)
        if isinstance(action, str) and action in PEOPLE_ACTIONS:
            return manage_people(
                self.document_store.recordings_root,
                payload,
                enabled=self._vi_voices_enabled,
            )
        store = self._vi_reference_store()
        if action in MANAGE_ACTIONS:
            return manage_reference(store, payload, enabled=self._vi_voices_enabled)
        if action == "read":
            return {
                "schema": "voice_references_v1",
                "names": store.names(),
                "references": store.summary(),
            }
        if action != "confirm":
            raise PCMError("unknown voice reference action")
        label, name = _text(payload, "label"), _text(payload, "name")
        remember_on, confirmed = payload.get("remember_on"), payload.get("confirmed")
        if type(remember_on) is not bool or type(confirmed) is not bool:
            raise PCMError("remember_on and confirmed must be booleans")
        embedding = None
        job_id = payload.get("job_id")
        if remember_on and confirmed and job_id is not None:
            embedding = self._vi_embedding(_text(payload, "job_id"))
        result = store.remember(
            label,
            name,
            remember_on=remember_on,
            confirmed=confirmed,
            embedding=embedding,
        )
        return {
            "schema": "voice_reference_confirm_v1",
            "label": label,
            "status": result.status,
            "reason": result.reason,
            "name_persisted": result.name_persisted,
            "reference_created": result.reference_created,
        }

    def _vi_embedding(self, job_id: str) -> ExcerptEmbedding | None:
        """Completed job to embedding; any missing piece means unavailable."""
        with self._vi_lock:
            sup, source = self._vi_supervisor, self._vi_sources.get(job_id)
        job = sup.job(job_id) if sup is not None else None
        if job is None or source is None or job.state != "done" or not job.vector:
            return None
        try:
            prov = build_provenance(job.pcm, sup, source_digest=source)
        except ExcerptEmbeddingError:
            return None
        return ExcerptEmbedding(tuple(job.vector), prov)

    def _vi_response(self, command) -> RuntimeResponse:
        try:
            if not self.accepting:
                raise RuntimeCommandError(
                    RuntimeErrorCode.SHUTTING_DOWN, "runtime is shutting down"
                )
            name = command.name
            if name is CommandName.VOICE_INFERENCE_SUBMIT:
                payload = self._vi_submit(command)
            elif name is CommandName.VOICE_INFERENCE_STATUS:
                payload = self._vi_status()
            elif name is CommandName.VOICE_INFERENCE_CANCEL:
                payload = self._vi_cancel(command)
            elif name is CommandName.VOICE_INFERENCE_STOP:
                payload = self._vi_stop()
            else:
                payload = self._vi_reference(command)
            return RuntimeResponse(
                command.request_id,
                True,
                self.state,
                payload=payload,
                command=name.value,
            )
        except RuntimeCommandError as exc:
            code, error = exc.code, str(exc)
        except DocumentConflictError as exc:
            code, error = RuntimeErrorCode.STALE, str(exc)
        except (
            PCMError,
            ReferenceError,
            DocumentValidationError,
            ValueError,
            TypeError,
            KeyError,
        ) as exc:
            code, error = RuntimeErrorCode.DOCUMENT_VALIDATION, str(exc)
        except Exception:
            code, error = RuntimeErrorCode.UNAVAILABLE, "voice inference unavailable"
        return RuntimeResponse(
            command.request_id,
            False,
            self.state,
            error_code=code,
            error=error,
            command=command.name.value,
        )

    def dispatch_voice_inference_operation(
        self, command, *, deadline=None, on_complete=None
    ) -> OperationHandle:
        """Keep source and library I/O off the capture command reader."""
        now = time.monotonic()
        token = OperationToken(
            command.request_id, 0, OperationKind.COMMAND, now, now + 30.0
        )
        future: Future = Future()
        if deadline is not None and (
            type(deadline) not in (int, float)
            or not math.isfinite(deadline)
            or deadline <= 0
        ):
            deadline = None

        def finish(response: RuntimeResponse) -> None:
            if future.done():
                return
            outcome = OperationOutcome(
                command.request_id,
                0,
                OperationKind.COMMAND,
                OperationState.COMPLETED if response.ok else OperationState.FAILED,
                response.ok,
                result=response,
                admitted_at=now,
                completed_at=time.monotonic(),
            )
            future.set_result(outcome)
            if on_complete is not None:
                try:
                    on_complete(outcome)
                except Exception:
                    from .primitives import log

                    log.exception("voice inference completion callback failed")

        action = command.payload.get("action")
        managed_request = (
            command.name is CommandName.RECORDING_VOICE_REFERENCE
            and isinstance(action, str)
            and action.startswith("managed_")
        )
        if (
            command.name is not CommandName.VOICE_INFERENCE_SUBMIT
            and not managed_request
        ):
            finish(self._vi_response(command))
            return OperationHandle(token, future)
        try:
            self._archive_executor.submit(lambda: finish(self._vi_response(command)))
        except RuntimeError as exc:
            code = (
                RuntimeErrorCode.BUSY
                if "queue full" in str(exc)
                else RuntimeErrorCode.SHUTTING_DOWN
            )
            finish(
                RuntimeResponse(
                    command.request_id,
                    False,
                    self.state,
                    error_code=code,
                    error=str(exc),
                    command=command.name.value,
                )
            )
        return OperationHandle(token, future)
