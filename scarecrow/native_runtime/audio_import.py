"""Durable runtime lifecycle for private generic audio-file imports."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import os
import stat
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from scarecrow.atomic_io import fsync_directory
from scarecrow.audio_import_receipt import AUDIO_FILENAME, is_audio_import_address
from scarecrow.capture_lifecycle import OperationKind
from scarecrow.native_runtime.audio_import_commands import AudioImportCommandMixin
from scarecrow.native_runtime.audio_import_finalization import (
    RuntimeAudioImportFinalizationMixin,
)
from scarecrow.native_runtime.audio_import_storage import (
    CLAIM_FILENAME as _CLAIM_FILENAME,
)
from scarecrow.native_runtime.audio_import_storage import (
    IMPORT_FREE_SPACE_FLOOR as _IMPORT_FREE_SPACE_FLOOR,
)
from scarecrow.native_runtime.audio_import_storage import (
    INBOX_NAME as _INBOX_NAME,
)
from scarecrow.native_runtime.audio_import_storage import (
    JOB_FILENAME as _JOB_FILENAME,
)
from scarecrow.native_runtime.audio_import_storage import (
    JOBS_NAME as _JOBS_NAME,
)
from scarecrow.native_runtime.audio_import_storage import (
    LOCK_NAME as _LOCK_NAME,
)
from scarecrow.native_runtime.audio_import_storage import (
    MAP_NAME as _MAP_NAME,
)
from scarecrow.native_runtime.audio_import_storage import (
    MAX_JOBS as _MAX_JOBS,
)
from scarecrow.native_runtime.audio_import_storage import (
    STAGED_SESSION_NAME as _STAGED_SESSION_NAME,
)
from scarecrow.native_runtime.audio_import_storage import (
    TERMINAL_STATES as _TERMINAL_STATES,
)
from scarecrow.native_runtime.audio_import_storage import (
    available_bytes as _available_bytes,
)
from scarecrow.native_runtime.audio_import_storage import (
    canonical as _canonical,
)
from scarecrow.native_runtime.audio_import_storage import (
    ensure_private_directory as _ensure_private_directory,
)
from scarecrow.native_runtime.audio_import_storage import (
    hash_fd as _hash_fd,
)
from scarecrow.native_runtime.audio_import_storage import (
    import_error_code as _import_error_code,
)
from scarecrow.native_runtime.audio_import_storage import (
    load_json as _load_json,
)
from scarecrow.native_runtime.audio_import_storage import (
    safe_uuid as _safe_uuid,
)
from scarecrow.native_runtime.audio_import_storage import (
    validate_audio_header as _validate_audio_header,
)
from scarecrow.native_runtime.audio_import_storage import (
    write_json as _write_json,
)
from scarecrow.native_runtime.audio_import_worker import AudioImportWorkerMixin
from scarecrow.native_runtime.phone_import_commands import PhoneImportCommandMixin
from scarecrow.native_runtime.primitives import log
from scarecrow.recording_audio_import_document import verify_audio_import_status
from scarecrow.recording_document import (
    RecordingDocumentError,
    validate_session_address,
)
from scarecrow.recording_document_io import ImportVerificationCache


class RuntimeAudioImportMixin(
    AudioImportCommandMixin,
    PhoneImportCommandMixin,
    AudioImportWorkerMixin,
    RuntimeAudioImportFinalizationMixin,
):
    """Admit, own, retry, publish and resume generic audio import jobs."""

    def _init_audio_import_jobs(self) -> None:
        self._audio_import_lock = threading.RLock()
        self._audio_import_jobs: dict[str, dict[str, Any]] = {}
        # Generic status evidence stays distinct from the phone and document
        # provenance proofs, which own their own cache instances.
        self._audio_import_status_cache = ImportVerificationCache()
        root = self.document_store.recordings_root
        self._audio_import_root = root
        try:
            root_info = os.lstat(root)
            if not stat.S_ISDIR(root_info.st_mode) or stat.S_ISLNK(root_info.st_mode):
                raise ValueError("invalid_audio_import_recordings_root")
            self._audio_import_root_identity = (root_info.st_dev, root_info.st_ino)
        except FileNotFoundError:
            self._audio_import_root_identity = None
        self._audio_import_inbox = root / _INBOX_NAME
        self._audio_import_jobs_root = root / _JOBS_NAME
        self._audio_import_map_root = self._audio_import_jobs_root / _MAP_NAME
        self._restore_audio_import_index()

    def _ensure_audio_import_directories(self) -> None:
        root = self._audio_import_root
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        root_info = os.lstat(root)
        if not stat.S_ISDIR(root_info.st_mode) or stat.S_ISLNK(root_info.st_mode):
            raise ValueError("invalid_audio_import_recordings_root")
        current = (root_info.st_dev, root_info.st_ino)
        if (
            self._audio_import_root_identity is not None
            and current != self._audio_import_root_identity
        ):
            raise ValueError("audio_import_root_changed")
        self._audio_import_root_identity = current
        _ensure_private_directory(self._audio_import_jobs_root)
        _ensure_private_directory(self._audio_import_map_root)

    def _check_audio_import_root(self) -> None:
        info = os.lstat(self._audio_import_root)
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise ValueError("audio_import_root_changed")
        if self._audio_import_root_identity is None:
            raise ValueError("audio_import_root_unavailable")
        if (info.st_dev, info.st_ino) != self._audio_import_root_identity:
            raise ValueError("audio_import_root_changed")

    @contextlib.contextmanager
    def _audio_import_file_lock(self):
        path = self._audio_import_jobs_root / _LOCK_NAME
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _job_directory(self, intent_id: str) -> Path:
        return self._audio_import_jobs_root / _safe_uuid(intent_id)

    def _map_path(self, stage_id: str) -> Path:
        return self._audio_import_map_root / f"{_safe_uuid(stage_id)}.json"

    def _restore_audio_import_index(self) -> None:
        """Load bounded claim/status records without reading large audio files."""
        if not self._audio_import_map_root.exists():
            return
        try:
            names = sorted(self._audio_import_map_root.iterdir())
        except OSError:
            log.exception("audio import index could not be listed")
            return
        for path in names:
            if path.suffix != ".json" or path.is_symlink():
                continue
            try:
                mapping = _load_json(path)
                stage_id = _safe_uuid(mapping.get("stage_id"))
                intent_id = _safe_uuid(mapping.get("intent_id"))
                job = self._load_audio_import_job(intent_id)
                if job["stage_id"] != stage_id:
                    raise ValueError("audio_import_mapping_mismatch")
                self._audio_import_jobs[intent_id] = job
            except (ValueError, OSError, KeyError):
                log.warning("ignoring invalid audio import index entry %s", path.name)

    def _load_audio_import_job(self, intent_id: str) -> dict[str, Any]:
        directory = self._job_directory(intent_id)
        if directory.is_symlink() or not directory.is_dir():
            raise ValueError("audio_import_job_missing")
        raw = _load_json(directory / _JOB_FILENAME)
        claim = _load_json(directory / _CLAIM_FILENAME)
        if (
            raw.get("schema_version") != 1
            or raw.get("intent_id") != intent_id
            or raw.get("intent_digest") != claim.get("intent_digest")
            or raw.get("stage_id") != claim.get("stage_id")
            or claim.get("root_identity") != list(self._audio_import_root_identity)
        ):
            raise ValueError("audio_import_job_identity_mismatch")
        raw.update(
            {
                "directory": directory,
                "claim": claim,
                "lock": threading.RLock(),
                "cancel": threading.Event(),
                "worker": None,
                "worker_running": False,
            }
        )
        if raw["state"] == "running":
            raw["state"] = "failed"
            raw["phase"] = "failed"
            raw["error"] = "import_interrupted"
            self._persist_audio_import_job(raw)
        return raw

    def _persist_audio_import_job(self, job: dict[str, Any]) -> None:
        public = {
            key: job[key]
            for key in (
                "schema_version",
                "stage_id",
                "intent_id",
                "intent_digest",
                "state",
                "phase",
                "processed_frames",
                "total_frames",
                "committed",
                "recording_id",
                "candidate_recording_id",
                "error",
                "stage_claimed",
                "created_at",
                "updated_at",
            )
        }
        _write_json(job["directory"] / _JOB_FILENAME, public)

    def _status_for_job(self, job: dict[str, Any]) -> dict[str, Any]:
        with job["lock"]:
            if not job["committed"] and not job["worker_running"]:
                try:
                    self._reconcile_audio_import_job(job)
                except (OSError, RecordingDocumentError, ValueError) as exc:
                    failure = _import_error_code(exc)
                    if (
                        job["state"] != "failed"
                        or job["phase"] != "failed"
                        or job["error"] != failure
                    ):
                        job.update(
                            state="failed",
                            phase="failed",
                            error=failure,
                        )
                        self._persist_audio_import_job(job)
            state = job["state"]
            phase = job["phase"]
            error = job["error"]
            status_errors = {
                "committed_import_invalid",
                "import_completion_unverified",
                "invalid_import_processing_marker",
            }
            committed = bool(job["committed"])
            recording_id = job["recording_id"]
            if committed and recording_id:
                completion_unverified = False
                try:
                    self.document_store.trash_fence.check(recording_id)
                    directory = validate_session_address(
                        self.document_store.recordings_root, recording_id
                    )
                    if not is_audio_import_address(directory.name):
                        raise ValueError("audio_import_recording_address_invalid")
                    receipt = verify_audio_import_status(
                        directory,
                        intent_id=job["intent_id"],
                        intent_digest=job["intent_digest"],
                        cache=self._audio_import_status_cache,
                    )
                    if receipt["recording_id"] != recording_id:
                        raise ValueError("audio_import_recording_mismatch")
                    marker = self._verify_import_processing_marker(
                        directory, job, allow_missing=True
                    )
                    if marker is not None:
                        if marker.get("import_held") is True:
                            running = self._import_processing_running(directory)
                            state, phase = (
                                ("processing", "held") if running else ("held", "held")
                            )
                        elif self._import_processing_running(directory):
                            state, phase = "processing", "postprocessing"
                        else:
                            # Publication is durable; the release callback may
                            # not have attached the native pipeline yet.
                            state, phase = "committed", "postprocessing"
                    else:
                        from scarecrow.capture_executor.imported_postprocessing import (
                            import_completion_matches,
                        )

                        if import_completion_matches(directory, receipt):
                            state, phase = "completed", "complete"
                        elif self._import_processing_running(directory):
                            state, phase = "processing", "postprocessing"
                        else:
                            state, phase = "committed", "postprocessing"
                            completion_unverified = True
                    if completion_unverified:
                        error = "import_completion_unverified"
                    elif error in status_errors:
                        error = None
                except (OSError, RecordingDocumentError, ValueError):
                    state, phase = "failed", "failed"
                    if error is None or error in status_errors:
                        error = "committed_import_invalid"
            result = {
                "schema_version": 1,
                "stage_id": job["stage_id"],
                "intent_id": job["intent_id"],
                "intent_digest": job["intent_digest"],
                "state": state,
                "phase": phase,
                "processed_frames": job["processed_frames"],
                "total_frames": job["total_frames"],
                "committed": committed,
                "recording_id": recording_id,
                "error": error,
                "stage_claimed": bool(job["stage_claimed"]),
            }
            if state in {"failed", "completed", "held", "processing", "committed"} and (
                job["state"],
                job["phase"],
                job["error"],
            ) != (
                state,
                phase,
                error,
            ):
                # Warm unchanged polls never replace the durable journal.
                job["state"] = state
                job["phase"] = phase
                job["error"] = error
                job["updated_at"] = (
                    datetime.now().astimezone().isoformat(timespec="seconds")
                )
                self._persist_audio_import_job(job)
            return result

    def _import_processing_running(self, directory: Path) -> bool:
        capture = self.capture
        thread = getattr(capture, "_pipeline_thread", None)
        session = getattr(capture, "_import_processing_session", None)
        return bool(
            thread is not None
            and thread.is_alive()
            and session is not None
            and session.session_dir == directory
        )

    def _import_capture_admitted(self) -> None:
        active = self.lifecycle.active
        if (
            self.state.value in {"recording", "paused", "processing"}
            or (active is not None and active.token.kind is OperationKind.STOP)
            or getattr(self, "_archive_start_pending", False)
        ):
            raise ValueError("audio_import_capture_or_stop_busy")

    def begin_import_audio(self, **metadata: Any) -> dict[str, Any]:
        """Create a stable root-scoped intent before returning to the Mac."""
        allowed = {
            "stage_id",
            "source_sha256",
            "source_bytes",
            "source_format",
            "audio_sha256",
            "audio_bytes",
            "sample_rate",
            "channels",
            "sample_format",
            "frames",
        }
        if set(metadata) != allowed:
            raise ValueError("invalid_audio_import_begin_fields")
        normalized = self._validate_begin_metadata(**metadata)
        stage_id = metadata["stage_id"]
        manifest = {"schema_version": 1, "stage_id": stage_id, **normalized}
        self._ensure_audio_import_directories()
        self._check_audio_import_root()
        self._import_capture_admitted()
        if self._archive_shutting_down or not self.accepting:
            raise ValueError("audio_import_runtime_closed")
        if _available_bytes(self._audio_import_root) < _IMPORT_FREE_SPACE_FLOOR:
            raise ValueError("audio_import_free_space_floor")
        start_worker = False
        with self._audio_import_lock, self._audio_import_file_lock():
            existing_path = self._map_path(stage_id)
            if existing_path.exists() or existing_path.is_symlink():
                mapping = _load_json(existing_path)
                intent_id = _safe_uuid(mapping.get("intent_id"))
                job = self._audio_import_jobs.get(intent_id)
                if job is None:
                    job = self._load_audio_import_job(intent_id)
                    self._audio_import_jobs[intent_id] = job
                claim = job["claim"]
                if claim.get("manifest") != manifest:
                    raise ValueError("audio_import_stage_collision")
                self._import_capture_admitted()
                # Begin is idempotent for an existing intent. Only Resume
                # retries a worker after its first admission attempt.
            else:
                _ensure_private_directory(self._audio_import_inbox)
                active_jobs = sum(
                    not item["committed"] and item["state"] not in _TERMINAL_STATES
                    for item in self._audio_import_jobs.values()
                )
                if active_jobs >= _MAX_JOBS:
                    raise ValueError("audio_import_job_capacity")
                stage_path = self._audio_import_inbox / f"{stage_id}.wav"
                stage_info = os.lstat(stage_path)
                if (
                    not stat.S_ISREG(stage_info.st_mode)
                    or stat.S_ISLNK(stage_info.st_mode)
                    or stage_info.st_size != normalized["audio_bytes"]
                    or stat.S_IMODE(stage_info.st_mode) & 0o077
                    or (hasattr(os, "getuid") and stage_info.st_uid != os.getuid())
                ):
                    raise ValueError("invalid_audio_import_stage")
                intent_id = str(uuid.uuid4())
                root_identity = list(self._audio_import_root_identity)
                intent_digest = hashlib.sha256(
                    _canonical(
                        {
                            "intent_id": intent_id,
                            "manifest": manifest,
                            "root_identity": root_identity,
                        }
                    )
                ).hexdigest()
                directory = self._job_directory(intent_id)
                directory.mkdir(mode=0o700)
                session_dir = directory / _STAGED_SESSION_NAME
                session_dir.mkdir(mode=0o700)
                from scarecrow.transcription_models import (
                    resolve_transcription_model,
                    write_session_transcription_model,
                )

                snapshot_fn = getattr(
                    self, "transcription_model_snapshot", resolve_transcription_model
                )
                write_session_transcription_model(session_dir, snapshot_fn())
                claim = {
                    "schema_version": 1,
                    "stage_id": stage_id,
                    "intent_id": intent_id,
                    "intent_digest": intent_digest,
                    "manifest": manifest,
                    "root_identity": root_identity,
                    "stage_identity": {
                        "device": stage_info.st_dev,
                        "inode": stage_info.st_ino,
                        "size": stage_info.st_size,
                        "mtime_ns": stage_info.st_mtime_ns,
                        "ctime_ns": stage_info.st_ctime_ns,
                    },
                }
                now = datetime.now().astimezone().isoformat(timespec="seconds")
                recording_id = (
                    datetime.now().astimezone().strftime("%Y-%m-%d_%H-%M-%S")
                    + "_audioimport_"
                    + str(uuid.uuid4())
                )
                job = {
                    "schema_version": 1,
                    "stage_id": stage_id,
                    "intent_id": intent_id,
                    "intent_digest": intent_digest,
                    "state": "admitted",
                    "phase": "claiming",
                    "processed_frames": 0,
                    "total_frames": normalized["frames"],
                    "committed": False,
                    "recording_id": None,
                    "candidate_recording_id": recording_id,
                    "error": None,
                    "stage_claimed": False,
                    "created_at": now,
                    "updated_at": now,
                    "directory": directory,
                    "claim": claim,
                    "lock": threading.RLock(),
                    "cancel": threading.Event(),
                    "worker": None,
                    "worker_running": False,
                }
                _write_json(directory / _CLAIM_FILENAME, claim)
                self._persist_audio_import_job(job)
                _write_json(
                    self._map_path(stage_id),
                    {
                        "schema_version": 1,
                        "stage_id": stage_id,
                        "intent_id": intent_id,
                        "intent_digest": intent_digest,
                    },
                )
                fsync_directory(directory)
                fsync_directory(self._audio_import_map_root)
                self._audio_import_jobs[intent_id] = job
                start_worker = True
        if start_worker:
            self._start_import_audio_worker(job)
        return self._status_for_job(job)

    def _start_import_audio_worker(self, job: dict[str, Any]) -> dict[str, Any]:
        with job["lock"]:
            if not job["committed"] and not job["worker_running"]:
                try:
                    if self._reconcile_audio_import_job(job):
                        return self._status_for_job(job)
                except (OSError, RecordingDocumentError, ValueError) as exc:
                    job.update(
                        state="failed",
                        phase="failed",
                        error=_import_error_code(exc),
                    )
                    self._persist_audio_import_job(job)
                    return self._status_for_job(job)
            if job["committed"] or job["state"] in _TERMINAL_STATES:
                return self._status_for_job(job)
            if job["worker_running"]:
                return self._status_for_job(job)
            if job["cancel"].is_set():
                job.update(
                    state="cancelled", phase="cancelled", error="import_cancelled"
                )
                self._persist_audio_import_job(job)
                return self._status_for_job(job)
            job.update(state="running", phase="claiming", error=None)
            job["worker_running"] = True
            job["updated_at"] = (
                datetime.now().astimezone().isoformat(timespec="seconds")
            )
            self._persist_audio_import_job(job)

        def worker() -> None:
            self._run_import_audio_worker(job)

        def on_release() -> None:
            self._audio_import_on_release(job)

        begin = getattr(self.capture, "begin_archive_model_job", None)
        if not callable(begin) or not begin(worker, on_release=on_release):
            with job["lock"]:
                job["worker_running"] = False
                if not job["committed"]:
                    job.update(state="deferred", phase="claiming")
                    self._persist_audio_import_job(job)
        return self._status_for_job(job)

    def _claim_audio_stage(self, job: dict[str, Any]) -> Path:
        """Hard-link, verify, and unlink only the exact caller stage inode."""
        manifest = job["claim"]["manifest"]
        stage_id = job["stage_id"]
        inbox = self._audio_import_inbox
        if inbox.is_symlink() or not inbox.is_dir():
            raise ValueError("audio_import_inbox_unavailable")
        inbox_fd = os.open(inbox, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        inbox_info = os.fstat(inbox_fd)
        if (
            not stat.S_ISDIR(inbox_info.st_mode)
            or (hasattr(os, "getuid") and inbox_info.st_uid != os.getuid())
            or stat.S_IMODE(inbox_info.st_mode) & 0o077
        ):
            os.close(inbox_fd)
            raise ValueError("unsafe_audio_import_directory")
        session_dir = job["directory"] / _STAGED_SESSION_NAME
        target = session_dir / AUDIO_FILENAME
        expected_identity = job["claim"]["stage_identity"]
        source_name = f"{stage_id}.wav"
        target_verified = False
        try:
            if target.exists() or target.is_symlink():
                if target.is_symlink():
                    raise ValueError("audio_import_stage_replaced")
                fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                try:
                    info = os.fstat(fd)
                    if (
                        not stat.S_ISREG(info.st_mode)
                        or info.st_size != manifest["audio_bytes"]
                        or stat.S_IMODE(info.st_mode) & 0o077
                        or (hasattr(os, "getuid") and info.st_uid != os.getuid())
                        or (info.st_dev, info.st_ino)
                        != (expected_identity["device"], expected_identity["inode"])
                    ):
                        raise ValueError("audio_import_stage_replaced")
                    _validate_audio_header(
                        fd,
                        expected_frames=manifest["frames"],
                        expected_bytes=info.st_size,
                    )
                    actual = _hash_fd(fd, job["cancel"])
                    if actual != manifest["audio_sha256"]:
                        raise ValueError("audio_import_audio_digest_mismatch")
                finally:
                    os.close(fd)
                target_verified = True
                self._unlink_claimed_inbox_stage(job, inbox_fd=inbox_fd)
                with job["lock"]:
                    job["stage_claimed"] = True
                    job["phase"] = "transcribing"
                    self._persist_audio_import_job(job)
                return target

            try:
                source_fd = os.open(
                    source_name,
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=inbox_fd,
                )
            except FileNotFoundError as exc:
                raise ValueError("audio_import_stage_missing") from exc
            try:
                before = os.fstat(source_fd)
                if (
                    not stat.S_ISREG(before.st_mode)
                    or stat.S_IMODE(before.st_mode) & 0o077
                    or before.st_size != manifest["audio_bytes"]
                    or (hasattr(os, "getuid") and before.st_uid != os.getuid())
                    or (before.st_dev, before.st_ino)
                    != (expected_identity["device"], expected_identity["inode"])
                ):
                    raise ValueError("audio_import_stage_replaced")
                _validate_audio_header(
                    source_fd,
                    expected_frames=manifest["frames"],
                    expected_bytes=before.st_size,
                )
                if target.exists() or target.is_symlink():
                    raise ValueError("audio_import_target_exists")
                try:
                    os.link(
                        source_name,
                        target,
                        src_dir_fd=inbox_fd,
                        follow_symlinks=False,
                    )
                except FileExistsError as exc:
                    raise ValueError("audio_import_target_exists") from exc
                fsync_directory(session_dir)
                target_fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                try:
                    linked = os.fstat(target_fd)
                    if (linked.st_dev, linked.st_ino) != (before.st_dev, before.st_ino):
                        raise ValueError("audio_import_stage_replaced")
                    actual = _hash_fd(target_fd, job["cancel"])
                    if actual != manifest["audio_sha256"]:
                        raise ValueError("audio_import_audio_digest_mismatch")
                    after_read = os.fstat(source_fd)
                    if (
                        after_read.st_dev,
                        after_read.st_ino,
                        after_read.st_size,
                        after_read.st_mtime_ns,
                    ) != (
                        before.st_dev,
                        before.st_ino,
                        before.st_size,
                        before.st_mtime_ns,
                    ):
                        raise ValueError("audio_import_stage_changed_during_read")
                    current = os.stat(
                        source_name, dir_fd=inbox_fd, follow_symlinks=False
                    )
                    if (current.st_dev, current.st_ino) != (
                        before.st_dev,
                        before.st_ino,
                    ):
                        raise ValueError("audio_import_stage_replaced")
                finally:
                    os.close(target_fd)
                if job["cancel"].is_set():
                    raise InterruptedError("audio_import_cancelled")
                # The verified hard link is now the runtime-owned stage. If a
                # crash follows unlink but precedes state persistence, retry
                # re-verifies this target and persists the acknowledgement.
                target_verified = True
                os.close(source_fd)
                source_fd = -1
                self._unlink_claimed_inbox_stage(
                    job, expected=(before.st_dev, before.st_ino), inbox_fd=inbox_fd
                )
                with job["lock"]:
                    job["stage_claimed"] = True
                    job["phase"] = "transcribing"
                    self._persist_audio_import_job(job)
                return target
            finally:
                if source_fd >= 0:
                    os.close(source_fd)
        except Exception:
            if not target_verified:
                with contextlib.suppress(OSError):
                    target.unlink()
                    fsync_directory(session_dir)
            raise
        finally:
            os.close(inbox_fd)

    def _unlink_claimed_inbox_stage(
        self,
        job: dict[str, Any],
        *,
        expected: tuple[int, int] | None = None,
        inbox_fd: int | None = None,
    ) -> None:
        owns_fd = inbox_fd is None
        if owns_fd:
            inbox_fd = os.open(
                self._audio_import_inbox,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            )
        name = f"{job['stage_id']}.wav"
        try:
            try:
                info = os.stat(name, dir_fd=inbox_fd, follow_symlinks=False)
            except FileNotFoundError:
                return
            identity = expected or (
                job["claim"]["stage_identity"]["device"],
                job["claim"]["stage_identity"]["inode"],
            )
            if (info.st_dev, info.st_ino) != identity or not stat.S_ISREG(info.st_mode):
                raise ValueError("audio_import_stage_replaced")
            current = os.stat(name, dir_fd=inbox_fd, follow_symlinks=False)
            if (current.st_dev, current.st_ino) != identity or not stat.S_ISREG(
                current.st_mode
            ):
                raise ValueError("audio_import_stage_replaced")
            os.unlink(name, dir_fd=inbox_fd)
        finally:
            if owns_fd:
                os.close(inbox_fd)
        fsync_directory(self._audio_import_inbox)


__all__ = ["RuntimeAudioImportMixin"]
