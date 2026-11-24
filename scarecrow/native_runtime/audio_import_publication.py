"""Receipt validation, publication, and native handoff for file imports."""

from __future__ import annotations

import os
import shutil
import stat
from datetime import datetime
from typing import Any

from scarecrow.atomic_io import fsync_directory, rename_noreplace
from scarecrow.audio_import_receipt import (
    AUDIO_FILENAME,
    SAMPLE_FORMAT,
    SAMPLE_RATE,
    TRANSCRIPT_FILENAME,
    TRANSCRIPT_INCOMPLETE_FILENAME,
    validate_audio_import,
    write_audio_import_receipt,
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
from scarecrow.native_runtime.primitives import log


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
        """Repair only durable import boundaries after a worker or process crash."""
        if job["committed"]:
            return True
        from scarecrow.audio_import_receipt import is_audio_import_address

        candidate = job.get("candidate_recording_id")
        if not isinstance(candidate, str) or not is_audio_import_address(candidate):
            raise ValueError("audio_import_candidate_identity_missing")
        target = self.document_store.recordings_root / candidate
        stage = job["directory"] / _STAGED_SESSION_NAME
        intent = job["intent_id"]
        digest = job["intent_digest"]

        def validated_recording(directory):
            receipt = validate_audio_import(
                directory, intent_id=intent, intent_digest=digest
            )
            if receipt["recording_id"] != candidate:
                raise ValueError("audio_import_recording_mismatch")
            return receipt

        if target.exists() or target.is_symlink():
            if target.is_symlink():
                raise ValueError("audio_import_publication_target_unsafe")
            receipt = validated_recording(target)
            self._mark_audio_import_committed(job, receipt["recording_id"])
            return True

        if stage.is_symlink():
            raise ValueError("audio_import_stage_directory_unsafe")
        if not stage.is_dir():
            return False
        receipt_path = stage / "audio_import.json"
        if receipt_path.is_symlink():
            raise ValueError("audio_import_receipt_unsafe")
        if receipt_path.exists():
            receipt = validated_recording(stage)
            self._move_import_checkpoint_to_job(job)
            marker = stage / ".active"
            if marker.is_symlink():
                raise ValueError("unsafe_import_processing_marker")
            if marker.exists():
                from scarecrow.session import read_active_marker

                value = read_active_marker(stage)
                if (
                    value is None
                    or value.get("origin") != "audio-file-import"
                    or value.get("intent_id") != intent
                    or value.get("intent_digest") != digest
                ):
                    raise ValueError("invalid_import_processing_marker")
            else:
                from scarecrow.capture_executor.imported_postprocessing import (
                    mark_import_for_processing,
                )

                mark_import_for_processing(
                    stage, intent_id=intent, intent_digest=digest
                )
            rename_noreplace(stage, target)
            fsync_directory(self.document_store.recordings_root)
            self._mark_audio_import_committed(job, receipt["recording_id"])
            return True

        marker = stage / ".active"
        final = stage / TRANSCRIPT_FILENAME
        incomplete = stage / TRANSCRIPT_INCOMPLETE_FILENAME
        if marker.exists() or marker.is_symlink():
            raise ValueError("import_marker_without_receipt")
        if final.exists() or final.is_symlink():
            if final.is_symlink():
                raise ValueError("audio_import_transcript_stage_unsafe")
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
        return False

    def _mark_audio_import_committed(
        self, job: dict[str, Any], recording_id: str
    ) -> None:
        """Persist the stable public address after validating its receipt."""
        stage = job["directory"] / _STAGED_SESSION_NAME
        if stage.exists():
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
        from scarecrow.capture_executor.imported_postprocessing import (
            mark_import_for_processing,
        )

        write_audio_import_receipt(session_dir, receipt)
        # Full receipt validation re-hashes both the staged WAV and transcript
        # immediately before the visibility boundary.
        validate_audio_import(
            session_dir,
            intent_id=job["intent_id"],
            intent_digest=job["intent_digest"],
        )
        self._move_import_checkpoint_to_job(job)
        if available_bytes(self._audio_import_root) < _IMPORT_FREE_SPACE_FLOOR:
            raise ValueError("audio_import_free_space_floor")
        mark_import_for_processing(
            session_dir,
            intent_id=job["intent_id"],
            intent_digest=job["intent_digest"],
        )
        with job["lock"]:
            if (
                job["cancel"].is_set()
                or self._archive_start_pending
                or self._archive_shutting_down
                or not self.accepting
            ):
                raise InterruptedError("audio_import_cancelled")
            self._check_audio_import_root()
            target = self.document_store.recordings_root / recording_id
            rename_noreplace(session_dir, target)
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
