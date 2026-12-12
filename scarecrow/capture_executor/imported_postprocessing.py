"""Hand a completed file import to the existing speaker and summary pipeline."""

from __future__ import annotations

import json
import os
import stat
import uuid
from datetime import UTC, datetime
from pathlib import Path

from scarecrow.atomic_io import atomic_write_bytes, fsync_directory, rename_noreplace
from scarecrow.capture_resources import ResourceState
from scarecrow.runtime_protocol import RuntimeState
from scarecrow.session import PHASE_DIARIZE, Session, read_active_marker
from scarecrow.session.active_marker import _this_process_create_time


def _completion_bytes(receipt: dict) -> bytes:
    fields = (
        "recording_id",
        "intent_id",
        "intent_digest",
        "audio_sha256",
        "transcript_sha256",
    )
    identity = {key: receipt[key] for key in fields}
    return json.dumps({"version": 1, **identity}, sort_keys=True).encode()


def import_completion_matches(directory: Path, receipt: dict) -> bool:
    """Verify terminal evidence for exactly this previously validated import."""
    expected = _completion_bytes(receipt)
    try:
        fd = os.open(
            directory / "audio_import_complete.json",
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
        )
        try:
            info = os.fstat(fd)
            return (
                stat.S_ISREG(info.st_mode)
                and info.st_size == len(expected)
                and os.read(fd, len(expected) + 1) == expected
            )
        finally:
            os.close(fd)
    except OSError:
        return False


def record_import_completion(directory: Path, proof: bytes) -> None:
    """Persist terminal evidence before releasing the resumable marker."""
    try:
        payload = json.loads(proof)
    except json.JSONDecodeError:
        payload = None
    if (
        isinstance(payload, dict)
        and payload.get("version") == 1
        and "pair_id" in payload
        and "receipt_sha256" in payload
    ):
        from scarecrow.session.phone_import_processing import (
            ADMISSION_FILENAME,
            COMPLETION_FILENAME,
            persist_admission_state,
        )

        atomic_write_bytes(directory / COMPLETION_FILENAME, proof, mode=0o600)
        admission_path = directory / ADMISSION_FILENAME
        if admission_path.is_file():
            admission = json.loads(admission_path.read_bytes())
            if isinstance(admission, dict):
                persist_admission_state(directory, admission, state="completed")
        return
    atomic_write_bytes(directory / "audio_import_complete.json", proof, mode=0o600)


_IMPORT_ORIGINS = frozenset({"audio-file-import", "phone-import"})


def mark_import_for_processing(
    directory: Path,
    *,
    intent_id: str,
    intent_digest: str,
    origin: str = "audio-file-import",
) -> None:
    """Claim an unpublished import or restore the marker on explicit recovery."""
    if origin not in _IMPORT_ORIGINS:
        raise ValueError("Unsupported import processing origin")
    marker = directory / ".active"
    if marker.exists() or marker.is_symlink():
        raise ValueError("Imported recording already has a processing owner")
    created = _this_process_create_time()
    if created is None:
        raise RuntimeError("Cannot establish the import worker's identity")
    pending = directory / f".import-owner-{uuid.uuid4().hex}.tmp"
    try:
        atomic_write_bytes(
            pending,
            json.dumps(
                {
                    "owner": "local-capture",
                    "origin": origin,
                    "intent_id": intent_id,
                    "intent_digest": intent_digest,
                    "phase": PHASE_DIARIZE,
                    "pid": os.getpid(),
                    "create_time": created,
                    "start": datetime.now(UTC).isoformat(timespec="seconds"),
                }
            ).encode(),
            mode=0o600,
        )
        rename_noreplace(pending, marker)
        fsync_directory(directory)
    finally:
        pending.unlink(missing_ok=True)


def _import_marker(directory: Path):
    path = directory / ".active"
    if path.is_symlink():
        raise ValueError("Unsafe import processing marker")
    marker = read_active_marker(directory)
    if marker is None and path.exists():
        raise ValueError("Import processing marker is unreadable")
    return marker


def _claim(session: Session, marker: dict) -> None:
    if (
        marker.get("owner") != "local-capture"
        or marker.get("origin") not in _IMPORT_ORIGINS
    ):
        raise ValueError("Recording is not owned by the file import pipeline")
    created = _this_process_create_time()
    if (
        created is not None
        and marker.get("pid") == os.getpid()
        and marker.get("create_time") == created
    ):
        return
    if not session.adopt_stale_active_marker(marker):
        raise ValueError("A different process owns this imported recording")


def _phone_completion_bytes(admission: dict) -> bytes:
    identity = {
        "session_id": admission["session_id"],
        "recording_id": admission["directory"],
        "intent_id": admission["intent_id"],
        "intent_digest": admission["intent_digest"],
        "receipt_sha256": admission["receipt_sha256"],
        "pair_id": admission["pair_id"],
    }
    return json.dumps({"version": 1, **identity}, sort_keys=True).encode()


def start_phone_imported_postprocessing(
    runtime,
    recording_id: str,
    *,
    intent_id: str,
    intent_digest: str,
    resume: bool = False,
    phone_index_snapshot=None,
) -> bool:
    """Resume a verified phone import on the same exclusive processing owner."""
    from scarecrow.session.phone_import_processing import (
        ORIGIN,
        validate_phone_admission,
    )

    evidence = validate_phone_admission(
        runtime.document_store.recordings_root,
        directory_name=recording_id,
        intent_id=intent_id,
        intent_digest=intent_digest,
        verification_cache=runtime.document_store._import_cache,
        phone_index_snapshot=phone_index_snapshot,
    )
    directory = evidence["directory"]
    admission = evidence["admission"]
    with runtime.document_store.trash_fence.acquire(recording_id):
        capture = runtime.capture
        session = Session.open_existing(directory)
        initial_marker = _import_marker(directory)
        selection = (
            runtime.component_selection_snapshot()
            if "summary_job" not in (initial_marker or {})
            else None
        )
        with runtime._archive_jobs_lock, runtime._lock, capture._lock:
            previous = capture._session
            active = (
                capture._pipeline_thread is not None
                and capture._pipeline_thread.is_alive()
            )
            same_session = previous is not None and previous.session_dir == directory
            if runtime._state is RuntimeState.PROCESSING and active and same_session:
                if capture._import_hold_requested:
                    raise ValueError("Import processing is pausing")
                return True
            ready = runtime._state in {
                RuntimeState.IDLE,
                RuntimeState.STOPPED,
                RuntimeState.DISCARDED,
            }
            retry = runtime._state is RuntimeState.PROCESSING and same_session
            prior_worker = runtime._postprocessing_root_worker
            if (
                (prior_worker is not None and prior_worker.is_alive())
                or not (ready or retry)
                or not runtime._accepting
                or runtime._archive_shutting_down
                or runtime._archive_start_pending
                or runtime.lifecycle.active is not None
                or active
                or capture._recording
                or (capture._post_processing_pending and not same_session)
            ):
                raise ValueError("The recording processor is busy")
            marker = _import_marker(directory)
            if marker is None:
                if not resume:
                    return False
                mark_import_for_processing(
                    directory,
                    intent_id=intent_id,
                    intent_digest=intent_digest,
                    origin=ORIGIN,
                )
                marker = _import_marker(directory)
                if marker is None:
                    raise ValueError("Import processing marker disappeared")
            if marker.get("origin") != ORIGIN:
                raise ValueError("Recording is not owned by the phone import pipeline")
            if marker.get("import_held") is True and not resume:
                return False
            if (
                marker.get("intent_id") != intent_id
                or marker.get("intent_digest") != intent_digest
            ):
                raise ValueError(
                    "Import processing marker belongs to a different intent"
                )
            if phone_index_snapshot is not None:
                # Recheck index evidence immediately before consuming the marker.
                phone_index_snapshot.assert_current(
                    runtime.document_store._import_cache
                )
            _claim(session, marker)
            if not session.update_active_metadata(import_held=False):
                raise ValueError("Could not resume the import processing marker")
            runtime._reset_terminal_latches_for_new_session()
            capture._session = session
            capture._import_processing_session = session
            capture._import_completion_proof = _phone_completion_bytes(admission)
            capture._import_hold_requested = False
            capture._segment = 1
            capture._skip_summary = False
            capture._post_processing_pending = True
            capture._postprocessing_resumable = True
            capture._settled_processing_session = None
            capture._discarded = False
            capture._component_job_binding = None
            capture._sync_resource_projection(state=ResourceState.CLOSED)
            runtime.freeze_capture_component_selection(selection, session)
            runtime._postprocessing_ready = True
            runtime._transition(RuntimeState.PROCESSING)
        try:
            bind = getattr(runtime.decision_adapter, "bind_session", None)
            if callable(bind):
                bind(directory)
            runtime.replay_pending_decisions()
            if not runtime.start_pending_postprocessing():
                raise RuntimeError("Import processing did not start")
        except Exception:
            with runtime._lock, capture._lock:
                if capture._session is session and capture._pipeline_thread is None:
                    session.update_active_metadata(import_held=True)
                    capture._post_processing_pending = False
                    capture._postprocessing_resumable = False
                    runtime._postprocessing_ready = False
                    runtime._transition(RuntimeState.STOPPED)
            raise
    return True


class ImportedPostprocessingMixin:
    """Run committed imports on the same exclusive native processing owner as calls."""

    def start_imported_postprocessing(
        self, recording_id, intent_id, intent_digest, *, resume=True
    ):
        """Resume the published session, including any unanswered durable decision."""
        from scarecrow.audio_import_receipt import validate_audio_import

        directory = self.document_store.validate_address(recording_id)
        with self.document_store.trash_fence.acquire(recording_id):
            receipt = validate_audio_import(
                directory, intent_id=intent_id, intent_digest=intent_digest
            )
            if receipt["recording_id"] != recording_id:
                raise ValueError("Import receipt belongs to another recording")
            capture = self.capture
            session = Session.open_existing(directory)
            initial_marker = _import_marker(directory)
            selection = (
                self.component_selection_snapshot()
                if "summary_job" not in (initial_marker or {})
                else None
            )
            with self._archive_jobs_lock, self._lock, capture._lock:
                previous = capture._session
                active = (
                    capture._pipeline_thread is not None
                    and capture._pipeline_thread.is_alive()
                )
                same_session = (
                    previous is not None and previous.session_dir == directory
                )
                if self._state is RuntimeState.PROCESSING and active and same_session:
                    if capture._import_hold_requested:
                        raise ValueError("Import processing is pausing")
                    return True
                ready = self._state in {
                    RuntimeState.IDLE,
                    RuntimeState.STOPPED,
                    RuntimeState.DISCARDED,
                }
                retry = self._state is RuntimeState.PROCESSING and same_session
                prior_worker = self._postprocessing_root_worker
                if (
                    (prior_worker is not None and prior_worker.is_alive())
                    or not (ready or retry)
                    or not self._accepting
                    or self._archive_shutting_down
                    or self._archive_start_pending
                    or self.lifecycle.active is not None
                    or active
                    or capture._recording
                    or (capture._post_processing_pending and not same_session)
                ):
                    raise ValueError("The recording processor is busy")
                marker = _import_marker(directory)
                if marker is None:
                    if not resume or import_completion_matches(directory, receipt):
                        return False
                    completion = directory / "audio_import_complete.json"
                    if completion.exists() or completion.is_symlink():
                        raise ValueError("Invalid import completion evidence")
                    mark_import_for_processing(
                        directory, intent_id=intent_id, intent_digest=intent_digest
                    )
                    marker = _import_marker(directory)
                    if marker is None:
                        raise ValueError("Import processing marker disappeared")
                if marker.get("import_held") is True and not resume:
                    return False
                if (
                    marker.get("intent_id") != intent_id
                    or marker.get("intent_digest") != intent_digest
                ):
                    raise ValueError(
                        "Import processing marker belongs to a different intent"
                    )
                _claim(session, marker)
                if not session.update_active_metadata(import_held=False):
                    raise ValueError("Could not resume the import processing marker")
                self._reset_terminal_latches_for_new_session()
                capture._session = session
                capture._import_processing_session = session
                capture._import_completion_proof = _completion_bytes(receipt)
                capture._import_hold_requested = False
                capture._segment = 1
                capture._skip_summary = False
                capture._post_processing_pending = True
                capture._postprocessing_resumable = True
                capture._settled_processing_session = None
                capture._discarded = False
                capture._component_job_binding = None
                capture._sync_resource_projection(state=ResourceState.CLOSED)
                self.freeze_capture_component_selection(selection, session)
                self._postprocessing_ready = True
                self._transition(RuntimeState.PROCESSING)
            try:
                bind = getattr(self.decision_adapter, "bind_session", None)
                if callable(bind):
                    bind(directory)
                self.replay_pending_decisions()
                if not self.start_pending_postprocessing():
                    raise RuntimeError("Import processing did not start")
            except Exception:
                with self._lock, capture._lock:
                    if capture._session is session and capture._pipeline_thread is None:
                        session.update_active_metadata(import_held=True)
                        capture._post_processing_pending = False
                        capture._postprocessing_resumable = False
                        self._postprocessing_ready = False
                        self._transition(RuntimeState.STOPPED)
                raise
        return True

    def hold_imported_postprocessing(self, recording_id):
        """Request a non-destructive stop at the next safe pipeline boundary."""
        directory = self.document_store.validate_address(recording_id)
        capture = self.capture
        with self._lock, capture._lock:
            session = capture._session
            if (
                session is None
                or session is not getattr(capture, "_import_processing_session", None)
                or session.session_dir != directory
            ):
                marker = _import_marker(directory)
                if not marker or marker.get("origin") not in _IMPORT_ORIGINS:
                    raise ValueError("This import is not being processed")
                session = Session.open_existing(directory)
                _claim(session, marker)
                return session.update_active_metadata(import_held=True)
            if capture._settled_processing_session is session:
                raise ValueError("Import processing has already finished")
            if not session.update_active_metadata(import_held=True):
                raise ValueError("Import processing has already finished")
            capture._import_hold_requested = True
        return True
