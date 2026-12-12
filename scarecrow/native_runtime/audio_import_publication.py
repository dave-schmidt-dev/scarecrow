"""Receipt validation, publication, and native handoff for file imports."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import stat
from datetime import datetime
from pathlib import Path
from typing import Any

from scarecrow.atomic_io import fsync_directory, rename_noreplace
from scarecrow.audio_import_receipt import (
    AUDIO_FILENAME,
    RECEIPT_FILENAME,
    SAMPLE_FORMAT,
    SAMPLE_RATE,
    TRANSCRIPT_FILENAME,
    TRANSCRIPT_INCOMPLETE_FILENAME,
    is_audio_import_address,
    validate_audio_import,
    write_audio_import_receipt,
)
from scarecrow.native_runtime.audio_import_storage import (
    CLAIM_FILENAME as _CLAIM_FILENAME,
)
from scarecrow.native_runtime.audio_import_storage import (
    IMPORT_FREE_SPACE_FLOOR as _IMPORT_FREE_SPACE_FLOOR,
)
from scarecrow.native_runtime.audio_import_storage import (
    SHA256_RE as _SHA256,
)
from scarecrow.native_runtime.audio_import_storage import (
    STAGED_SESSION_NAME as _STAGED_SESSION_NAME,
)
from scarecrow.native_runtime.audio_import_storage import (
    available_bytes,
    import_error_code,
)
from scarecrow.native_runtime.audio_import_storage import load_json as _load_json
from scarecrow.native_runtime.primitives import log
from scarecrow.recording_audio_import_document import (
    _dependency_identity as _audio_import_dependency_identity,
)
from scarecrow.recording_audio_import_document import (
    remember_audio_import_status,
)
from scarecrow.recording_document_io import _dependency as _read_import_dependency
from scarecrow.recording_document_io import _identity as _file_identity


class RuntimeAudioImportPublicationMixin:
    """Validate, publish, and attach one staged import."""

    def _move_import_checkpoint_to_job(self, job: dict[str, Any]) -> None:
        """Keep retry checkpoints private from the published recording tree."""
        from scarecrow.audio_import_checkpoint import CHECKPOINT_FILE

        stage = job["directory"] / _STAGED_SESSION_NAME
        source = stage / CHECKPOINT_FILE
        target = job["directory"] / CHECKPOINT_FILE
        if source.is_symlink() or target.is_symlink():
            raise ValueError("audio_import_checkpoint_unsafe")
        if not source.exists():
            return
        if target.exists():
            raise ValueError("audio_import_checkpoint_conflict")
        info = os.lstat(source)
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) & 0o077
            or (hasattr(os, "getuid") and info.st_uid != os.getuid())
        ):
            raise ValueError("audio_import_checkpoint_unsafe")
        os.replace(source, target)
        fsync_directory(stage)
        fsync_directory(job["directory"])

    def _remove_import_checkpoint(self, job: dict[str, Any]) -> None:
        """Retire private retry data after a validated public commit."""
        from scarecrow.audio_import_checkpoint import CHECKPOINT_FILE

        path = job["directory"] / CHECKPOINT_FILE
        if path.is_symlink():
            raise ValueError("audio_import_checkpoint_unsafe")
        if not path.exists():
            return
        info = os.lstat(path)
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) & 0o077
            or (hasattr(os, "getuid") and info.st_uid != os.getuid())
        ):
            raise ValueError("audio_import_checkpoint_unsafe")
        path.unlink()
        fsync_directory(job["directory"])

    def _reconcile_audio_import_job(self, job: dict[str, Any]) -> bool:
        """Adopt only an already public verified folder after a crash.

        A private stage is never published or repaired from status polls or
        pre-admission: those must not create public recordings. A previously
        failed private import reaches the shared publication guard only
        through an admitted Resume worker.
        """
        if job["committed"]:
            return True
        candidate = job.get("candidate_recording_id")
        if not isinstance(candidate, str) or not is_audio_import_address(candidate):
            raise ValueError("audio_import_candidate_identity_missing")
        target = self.document_store.recordings_root / candidate
        if not target.exists() and not target.is_symlink():
            return False
        if target.is_symlink():
            raise ValueError("audio_import_publication_target_unsafe")
        before = _audio_import_dependency_identity(target)
        receipt = validate_audio_import(
            target, intent_id=job["intent_id"], intent_digest=job["intent_digest"]
        )
        after = _audio_import_dependency_identity(target)
        if before != after:
            raise ValueError("audio import changed during publication recovery")
        if receipt["recording_id"] != candidate:
            raise ValueError("audio_import_recording_mismatch")
        self._mark_audio_import_committed(job, receipt["recording_id"])
        remember_audio_import_status(
            target,
            receipt,
            cache=self._audio_import_status_cache,
            expected_identity=after,
        )
        return True

    def _verify_import_processing_marker(
        self,
        directory: Path,
        job: dict[str, Any],
        *,
        allow_missing: bool = False,
    ) -> dict[str, Any] | None:
        """Require a marker owned by exactly this import before visibility."""
        directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            marker = None
            for attempt in range(2 if allow_missing else 1):
                try:
                    marker_fd = os.open(
                        ".active",
                        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                        dir_fd=directory_fd,
                    )
                except FileNotFoundError as exc:
                    if allow_missing:
                        return None
                    raise ValueError("invalid_import_processing_marker") from exc
                except OSError as exc:
                    raise ValueError("unsafe_import_processing_marker") from exc
                try:
                    info = os.fstat(marker_fd)
                    if allow_missing and info.st_nlink == 0 and attempt == 0:
                        continue
                    if (
                        not stat.S_ISREG(info.st_mode)
                        or info.st_nlink != 1
                        or info.st_size > 64 * 1024
                        or stat.S_IMODE(info.st_mode) & 0o077
                        or (hasattr(os, "getuid") and info.st_uid != os.getuid())
                    ):
                        raise ValueError("unsafe_import_processing_marker")
                    raw = bytearray()
                    while len(raw) <= 64 * 1024:
                        chunk = os.read(marker_fd, min(4096, 64 * 1024 + 1 - len(raw)))
                        if not chunk:
                            break
                        raw.extend(chunk)
                    after = os.fstat(marker_fd)
                    if _file_identity(info) != _file_identity(after):
                        if (
                            allow_missing
                            and attempt == 0
                            and info.st_nlink == 1
                            and after.st_nlink == 0
                        ):
                            continue
                        raise ValueError("audio_import_processing_marker_changed")
                    marker = json.loads(raw)
                except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ValueError("invalid_import_processing_marker") from exc
                finally:
                    os.close(marker_fd)
                break
        finally:
            os.close(directory_fd)
        if (
            not isinstance(marker, dict)
            or marker.get("owner") != "local-capture"
            or marker.get("origin") != "audio-file-import"
            or marker.get("intent_id") != job["intent_id"]
            or marker.get("intent_digest") != job["intent_digest"]
        ):
            raise ValueError("invalid_import_processing_marker")
        return marker

    def _repair_transcript_without_receipt(self, stage: Path) -> None:
        """Demote a promoted transcript whose receipt never became durable.

        A transcript that still has its receipt is never demoted; it is
        recovered through the shared guarded publication instead.
        """
        marker = stage / ".active"
        final = stage / TRANSCRIPT_FILENAME
        incomplete = stage / TRANSCRIPT_INCOMPLETE_FILENAME
        try:
            os.lstat(marker)
        except FileNotFoundError:
            pass
        else:
            raise ValueError("import_marker_without_receipt")
        if final.is_symlink():
            raise ValueError("audio_import_transcript_stage_unsafe")
        if not final.exists():
            return
        info = os.lstat(final)
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) & 0o077
            or (hasattr(os, "getuid") and info.st_uid != os.getuid())
        ):
            raise ValueError("audio_import_transcript_stage_unsafe")
        if incomplete.exists() or incomplete.is_symlink():
            raise ValueError("audio_import_transcript_stage_conflict")
        os.replace(final, incomplete)
        fsync_directory(stage)

    def _recover_import_publication(self, job: dict[str, Any]) -> bool:
        """Publish a receipt-complete private stage without retranscribing."""
        stage = job["directory"] / _STAGED_SESSION_NAME
        if stage.is_symlink():
            raise ValueError("audio_import_stage_directory_unsafe")
        if not stage.is_dir():
            return False
        receipt_path = stage / RECEIPT_FILENAME
        if receipt_path.is_symlink():
            raise ValueError("audio_import_receipt_unsafe")
        if not receipt_path.exists():
            self._repair_transcript_without_receipt(stage)
            return False
        candidate = job.get("candidate_recording_id")
        if not isinstance(candidate, str) or not is_audio_import_address(candidate):
            raise ValueError("audio_import_candidate_identity_missing")
        before = _audio_import_dependency_identity(stage)
        receipt = validate_audio_import(
            stage, intent_id=job["intent_id"], intent_digest=job["intent_digest"]
        )
        identity = _audio_import_dependency_identity(stage)
        if before != identity:
            raise ValueError("audio import changed during publication recovery")
        if receipt["recording_id"] != candidate:
            raise ValueError("audio_import_recording_mismatch")
        marker_path = stage / ".active"
        try:
            os.lstat(marker_path)
        except FileNotFoundError:
            from scarecrow.capture_executor.imported_postprocessing import (
                mark_import_for_processing,
            )

            mark_import_for_processing(
                stage, intent_id=job["intent_id"], intent_digest=job["intent_digest"]
            )
        self._publish_imported_recording(job, receipt, expected_identity=identity)
        return True

    def _validate_import_receipt_claim(
        self, job: dict[str, Any], receipt: dict[str, Any]
    ) -> None:
        """Bind a validated receipt to the durable admission and source claim."""
        claim = _load_json(job["directory"] / _CLAIM_FILENAME)
        manifest = claim.get("manifest")
        if (
            claim != job["claim"]
            or claim.get("stage_id") != job["stage_id"]
            or claim.get("intent_id") != job["intent_id"]
            or claim.get("intent_digest") != job["intent_digest"]
            or claim.get("root_identity") != list(self._audio_import_root_identity)
            or not isinstance(manifest, dict)
            or receipt.get("stage_id") != job["stage_id"]
            or receipt.get("intent_id") != job["intent_id"]
            or receipt.get("intent_digest") != job["intent_digest"]
            or receipt.get("recording_id") != job.get("candidate_recording_id")
            or receipt.get("source") != manifest.get("source")
            or receipt.get("audio_sha256") != manifest.get("audio_sha256")
            or receipt.get("audio_bytes") != manifest.get("audio_bytes")
            or receipt.get("frames") != manifest.get("frames")
        ):
            raise ValueError("audio_import_receipt_claim_mismatch")

    def _publish_imported_recording(
        self,
        job: dict[str, Any],
        receipt: dict[str, Any],
        *,
        expected_identity: tuple,
    ) -> None:
        """Guarded visibility boundary shared by fresh commits and recovery."""
        recording_id = receipt["recording_id"]
        candidate = job.get("candidate_recording_id")
        if (
            not isinstance(candidate, str)
            or recording_id != candidate
            or receipt["intent_id"] != job["intent_id"]
            or receipt["intent_digest"] != job["intent_digest"]
        ):
            raise ValueError("audio_import_recording_mismatch")
        stage = job["directory"] / _STAGED_SESSION_NAME
        target = self.document_store.recordings_root / recording_id
        self._move_import_checkpoint_to_job(job)
        capture_lock = getattr(self.capture, "_lock", None)
        capture_context = (
            capture_lock if capture_lock is not None else contextlib.nullcontext()
        )
        with (
            job["lock"],
            self._archive_jobs_lock,
            self._lock,
            capture_context,
        ):
            active = self.lifecycle.active
            if (
                active is not None
                or self._state.value in {"recording", "paused", "processing"}
                or getattr(self.capture, "_recording", False)
                or self._archive_start_pending
                or self._archive_shutting_down
                or not self._accepting
            ):
                raise ValueError("audio_import_capture_or_stop_busy")
            if job["cancel"].is_set():
                raise InterruptedError("audio_import_cancelled")
            if not job["stage_claimed"]:
                raise ValueError("audio_import_stage_claim_lost")
            self._validate_import_receipt_claim(job, receipt)
            self._verify_import_processing_marker(stage, job)
            current_identity = _audio_import_dependency_identity(stage)
            if (
                current_identity[0][:2] != expected_identity[0][:2]
                or current_identity[1] != expected_identity[1]
            ):
                raise ValueError("audio_import_changed_before_publication")
            self._check_audio_import_root()
            if available_bytes(self._audio_import_root) < _IMPORT_FREE_SPACE_FLOOR:
                raise ValueError("audio_import_free_space_floor")
            rename_noreplace(stage, target)
            fsync_directory(self.document_store.recordings_root)
            job.update(
                state="committed",
                phase="postprocessing",
                committed=True,
                recording_id=recording_id,
                candidate_recording_id=recording_id,
                error=None,
                processed_frames=job["total_frames"],
            )
            job["updated_at"] = (
                datetime.now().astimezone().isoformat(timespec="seconds")
            )
            self._persist_audio_import_job(job)
        self._remove_import_checkpoint(job)
        remember_audio_import_status(
            target,
            receipt,
            cache=self._audio_import_status_cache,
            expected_identity=expected_identity,
        )

    def _mark_audio_import_committed(
        self, job: dict[str, Any], recording_id: str
    ) -> None:
        """Persist the stable public address after validating its receipt."""
        stage = job["directory"] / _STAGED_SESSION_NAME
        if stage.exists() or stage.is_symlink():
            self._claim_audio_stage(job)
        with job["lock"]:
            job.update(
                state="committed",
                phase="postprocessing",
                committed=True,
                recording_id=recording_id,
                stage_claimed=True,
                error=None,
                processed_frames=job["total_frames"],
                updated_at=datetime.now().astimezone().isoformat(timespec="seconds"),
            )
            self._persist_audio_import_job(job)
            self._remove_import_checkpoint(job)

    def _check_transcription_result(self, job: dict[str, Any], result: Any) -> None:
        manifest = job["claim"]["manifest"]
        expected = {
            "audio_sha256": manifest["audio_sha256"],
            "audio_bytes": manifest["audio_bytes"],
            "audio_frames": manifest["frames"],
            "audio_sample_rate": SAMPLE_RATE,
            "audio_channels": 1,
            "audio_subtype": "PCM_16",
            "segment_count": 1,
            "source_kind": "audio_file",
        }
        for name, value in expected.items():
            if getattr(result, name, None) != value:
                raise ValueError("audio_import_transcription_result_mismatch")
        for name in (
            "transcript_sha256",
            "transcript_bytes",
            "transcript_entries",
            "transcript_segments",
            "chunk_config_digest",
        ):
            if not hasattr(result, name):
                raise ValueError("audio_import_transcription_result_incomplete")
        if (
            not isinstance(result.transcript_sha256, str)
            or _SHA256.fullmatch(result.transcript_sha256) is None
            or type(result.transcript_bytes) is not int
            or not 1 <= result.transcript_bytes <= 256 * 1024**2
            or type(result.transcript_entries) is not int
            or not 1 <= result.transcript_entries <= 1_000_000
            or type(result.transcript_segments) is not int
            or not 0 <= result.transcript_segments <= result.transcript_entries
            or not isinstance(result.chunk_config_digest, str)
            or _SHA256.fullmatch(result.chunk_config_digest) is None
        ):
            raise ValueError("audio_import_transcription_result_invalid")

    def _commit_import_audio(self, job: dict[str, Any], result: Any) -> None:
        session_dir = job["directory"] / _STAGED_SESSION_NAME
        transcript_incomplete = session_dir / TRANSCRIPT_INCOMPLETE_FILENAME
        transcript_final = session_dir / TRANSCRIPT_FILENAME
        if transcript_final.exists() or transcript_final.is_symlink():
            raise ValueError("audio_import_transcript_already_promoted")
        info = os.lstat(transcript_incomplete)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_size != result.transcript_bytes
            or stat.S_IMODE(info.st_mode) & 0o077
        ):
            raise ValueError("invalid_audio_import_transcript_stage")
        os.replace(transcript_incomplete, transcript_final)
        fsync_directory(session_dir)
        recording_id = job.get("candidate_recording_id")
        if not isinstance(recording_id, str):
            raise ValueError("audio_import_candidate_identity_missing")
        with job["lock"]:
            job["phase"] = "publishing"
            self._persist_audio_import_job(job)
        manifest = job["claim"]["manifest"]
        receipt = {
            "schema_version": 1,
            "origin": "audio-file-import",
            "stage_id": job["stage_id"],
            "intent_id": job["intent_id"],
            "intent_digest": job["intent_digest"],
            "recording_id": recording_id,
            "source": manifest["source"],
            "audio_file": AUDIO_FILENAME,
            "audio_sha256": result.audio_sha256,
            "audio_bytes": result.audio_bytes,
            "sample_rate": SAMPLE_RATE,
            "channels": 1,
            "sample_format": SAMPLE_FORMAT,
            "frames": result.audio_frames,
            "transcript_file": TRANSCRIPT_FILENAME,
            "transcript_sha256": result.transcript_sha256,
            "transcript_bytes": result.transcript_bytes,
            "transcript_entries": result.transcript_entries,
            "transcript_segments": result.transcript_segments,
            "speaker_input": "auto_detect",
        }
        before = _audio_import_dependency_identity(session_dir, include_receipt=False)
        # The receipt writer re-opens the receipt through the full validator;
        # its verified return is reused through the visibility boundary.
        receipt = write_audio_import_receipt(session_dir, receipt)
        receipt_bytes, receipt_identity = _read_import_dependency(
            session_dir / RECEIPT_FILENAME, 64 * 1024
        )
        canonical_receipt = (
            json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n"
        ).encode()
        if receipt_bytes != canonical_receipt:
            raise ValueError("audio_import_receipt_changed_after_validation")
        identity = _audio_import_dependency_identity(session_dir)
        if (
            before[1]
            != tuple(
                dependency
                for dependency in identity[1]
                if dependency[0] != RECEIPT_FILENAME
            )
            or identity[1][0][1] != receipt_identity[:-1]
        ):
            raise ValueError("audio_import_changed_during_receipt_validation")
        from scarecrow.capture_executor.imported_postprocessing import (
            mark_import_for_processing,
        )

        mark_import_for_processing(
            session_dir,
            intent_id=job["intent_id"],
            intent_digest=job["intent_digest"],
        )
        self._publish_imported_recording(job, receipt, expected_identity=identity)

    def _cleanup_uncommitted_import(self, job: dict[str, Any]) -> None:
        if job["committed"]:
            return
        session_dir = job["directory"] / _STAGED_SESSION_NAME
        if session_dir.exists() and not session_dir.is_symlink():
            shutil.rmtree(session_dir)
            fsync_directory(job["directory"])
        self._remove_import_checkpoint(job)

    def _finish_cancelled_import(self, job: dict[str, Any]) -> None:
        with job["lock"]:
            if job["committed"]:
                return
            self._cleanup_uncommitted_import(job)
            job.update(state="cancelled", phase="cancelled", error="import_cancelled")
            job["updated_at"] = (
                datetime.now().astimezone().isoformat(timespec="seconds")
            )
            self._persist_audio_import_job(job)

    def _audio_import_on_release(self, job: dict[str, Any]) -> None:
        with job["lock"]:
            committed = job["committed"]
            recording_id = job["recording_id"]
            cancel_requested = job["cancel"].is_set()
        if not committed or not recording_id:
            return
        try:
            if cancel_requested:
                hold = self.hold_imported_postprocessing
                hold(recording_id)
            else:
                start = self.start_imported_postprocessing
                start(
                    recording_id,
                    job["intent_id"],
                    job["intent_digest"],
                    resume=False,
                )
            with job["lock"]:
                job["state"] = "committed"
                job["phase"] = "postprocessing"
                job["error"] = None
                self._persist_audio_import_job(job)
        except Exception as exc:
            with job["lock"]:
                job["state"] = "committed"
                job["phase"] = "held" if cancel_requested else "postprocessing"
                job["error"] = import_error_code(exc)
                self._persist_audio_import_job(job)
            log.exception("imported postprocessing handoff failed")


__all__ = ["RuntimeAudioImportPublicationMixin"]
