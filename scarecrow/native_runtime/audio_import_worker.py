"""Bounded archive-slot worker and checkpoint handling for file imports."""

from __future__ import annotations

import os
import stat
from datetime import datetime
from typing import Any

from scarecrow.atomic_io import fsync_directory
from scarecrow.native_runtime.audio_import_storage import (
    IMPORT_FREE_SPACE_FLOOR,
    STAGED_SESSION_NAME,
    available_bytes,
    import_error_code,
)


class AudioImportWorkerMixin:
    """Transcribe imports under the shared capture/archive worker slot."""

    def _run_import_audio_worker(self, job: dict[str, Any]) -> None:
        try:
            self._check_audio_import_root()
            if available_bytes(self._audio_import_root) < IMPORT_FREE_SPACE_FLOOR:
                raise ValueError("audio_import_free_space_floor")
            self._claim_audio_stage(job)
            if (
                job["cancel"].is_set()
                or self._archive_start_pending
                or self._archive_shutting_down
                or not self.accepting
            ):
                raise InterruptedError("audio_import_cancelled")
            if self._recover_import_publication(job):
                # A receipt-complete stage publishes without retranscribing;
                # postprocessing still starts after the permit is released.
                return
            self._restore_import_checkpoint(job)
            with job["lock"]:
                job.update(state="running", phase="transcribing", error=None)
                self._persist_audio_import_job(job)
            from scarecrow.audio_import_transcription import transcribe_audio_import

            result = transcribe_audio_import(
                job["directory"] / STAGED_SESSION_NAME,
                expected_audio_sha256=job["claim"]["manifest"]["audio_sha256"],
                is_cancelled=lambda: (
                    job["cancel"].is_set()
                    or self._archive_start_pending
                    or self._archive_shutting_down
                    or not self.accepting
                ),
                progress_callback=lambda phase, completed, total: (
                    self._audio_import_progress(job, phase, completed, total)
                ),
            )
            self._check_transcription_result(job, result)
            if (
                job["cancel"].is_set()
                or self._archive_start_pending
                or self._archive_shutting_down
                or not self.accepting
            ):
                raise InterruptedError("audio_import_cancelled")
            self._commit_import_audio(job, result)
        except InterruptedError:
            if job["cancel"].is_set():
                self._finish_cancelled_import(job)
            else:
                self._pause_import_audio_job(job)
        except Exception as exc:
            code = import_error_code(exc)
            with job["lock"]:
                if job["committed"]:
                    job.update(state="committed", phase="postprocessing", error=code)
                elif job["cancel"].is_set():
                    job.update(
                        state="cancelled", phase="cancelled", error="import_cancelled"
                    )
                    self._cleanup_uncommitted_import(job)
                elif (
                    self._archive_start_pending
                    or self._archive_shutting_down
                    or not self.accepting
                ):
                    job.update(
                        state="deferred",
                        phase="transcribing" if job["stage_claimed"] else "claiming",
                        error=None,
                    )
                else:
                    job.update(state="failed", phase="failed", error=code)
                self._persist_audio_import_job(job)
        finally:
            with job["lock"]:
                job["worker_running"] = False
                job["updated_at"] = (
                    datetime.now().astimezone().isoformat(timespec="seconds")
                )
                self._persist_audio_import_job(job)

    def _pause_import_audio_job(self, job: dict[str, Any]) -> None:
        """Keep owned audio/checkpoints intact when capture takes the worker slot."""
        with job["lock"]:
            if job["committed"] or job["cancel"].is_set():
                return
            job.update(
                state="deferred",
                phase="transcribing" if job["stage_claimed"] else "claiming",
                error=None,
            )
            job["updated_at"] = (
                datetime.now().astimezone().isoformat(timespec="seconds")
            )
            self._persist_audio_import_job(job)

    def _restore_import_checkpoint(self, job: dict[str, Any]) -> None:
        """Restore a moved retry checkpoint before processing a private stage."""
        from scarecrow.audio_import_checkpoint import CHECKPOINT_FILE

        stage = job["directory"] / STAGED_SESSION_NAME
        source = job["directory"] / CHECKPOINT_FILE
        target = stage / CHECKPOINT_FILE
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
        fsync_directory(job["directory"])
        fsync_directory(stage)

    def _audio_import_progress(
        self, job: dict[str, Any], phase: str, completed: int, total: int
    ) -> None:
        with job["lock"]:
            frames = job["total_frames"]
            if phase == "transcribing" and type(completed) is int and completed >= 0:
                job["processed_frames"] = min(frames, completed)
            job["phase"] = (
                "transcribing" if phase in {"hashing", "transcribing"} else phase
            )
            job["updated_at"] = (
                datetime.now().astimezone().isoformat(timespec="seconds")
            )
            self._persist_audio_import_job(job)


__all__ = ["AudioImportWorkerMixin"]
