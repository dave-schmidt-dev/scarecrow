"""
The composed Session class: construction/lifecycle (__init__, open_existing), path
properties, transcript append/flush, segment/end markers, and finalize.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from scarecrow.atomic_io import full_fsync
from scarecrow.meeting_types import normalize_meeting_type
from scarecrow.mic_speaker_defaults import (
    normalize_mic_speaker_default_identity,
    normalize_mic_speaker_defaults,
)
from scarecrow.session_layout import (
    create_state_dir,
    record_hidden_layout_client,
)

from . import audio_layout
from .active_marker import (
    SessionMarkerMixin,
    _atomic_active_marker,
    _this_process_create_time,
)
from .audio_layout import log, resolve_audio_path
from .rename import RenameMixin

if TYPE_CHECKING:
    from scarecrow.config import Config


class Session(SessionMarkerMixin, RenameMixin):
    """Manages a recording session's files."""

    def __init__(
        self,
        base_dir: Path | None = None,
        *,
        cfg: Config | None = None,
        name: str | None = None,
        meeting_type: str | None = None,
        mic_speaker_defaults: list[str] | None = None,
        mic_speaker_default_identity: str | None = None,
        prior_context_series: dict | None = None,
        automatic_report: bool = False,
        automatic_report_template: str | None = None,
        hidden_layout: bool = False,
    ) -> None:
        if type(automatic_report) is not bool:
            raise ValueError("automatic_report must be a boolean")
        if automatic_report_template is not None and (
            not isinstance(automatic_report_template, str)
            or re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", automatic_report_template) is None
        ):
            raise ValueError("automatic_report_template must be a valid template id")
        if automatic_report_template is not None and not automatic_report:
            raise ValueError(
                "automatic_report_template requires automatic_report opt-in"
            )
        if prior_context_series is not None:
            from scarecrow.prior_context.series import validate_start_settings

            prior_context_series = validate_start_settings(prior_context_series)
        normalized_meeting_type = normalize_meeting_type(meeting_type, strict=True)
        normalized_mic_defaults = (
            normalize_mic_speaker_defaults(mic_speaker_defaults)
            if mic_speaker_defaults is not None
            else []
        )
        normalized_mic_identity = (
            normalize_mic_speaker_default_identity(mic_speaker_default_identity)
            if mic_speaker_default_identity is not None
            else None
        )
        if base_dir is None:
            if cfg is not None:
                base_dir = cfg.DEFAULT_RECORDINGS_DIR
            else:
                base_dir = Path("recordings")

        # ``now`` remains the real creation moment, used below for the
        # session_start event + active-marker timestamps (audit records of when
        # the session was actually created).
        now = audio_layout.datetime.now()
        # Single source of truth for the session's directory *name*. The caller
        # (``ScarecrowApp`` via ``__main__``) generates the launch timestamp
        # ONCE and threads it in as ``name`` so the startup banner's advertised
        # path matches the directory actually created here. Without a shared
        # value the banner computes its own ``datetime.now()`` and this __init__
        # computes another, so the two race across a second boundary and the
        # banner advertises a path that never gets made. ``name=None`` (the
        # default, e.g. tests / direct construction) preserves the original
        # behavior of stamping the creation time into the basename. ``name``
        # must be a single path component (no separators) — it is the sole
        # directory basename.
        base = name if name is not None else now.strftime("%Y-%m-%d_%H-%M-%S")
        session_dir = base_dir / base
        counter = 1
        while True:
            try:
                session_dir.mkdir(parents=True, exist_ok=False)
                break
            except FileExistsError:
                counter += 1
                session_dir = base_dir / f"{base}-{counter}"
        # mkdir(parents=True) may have just created base_dir (the recordings
        # root) too. chmod both EXPLICITLY — mkdir's default mode is subject
        # to umask, which can leave these group/world-readable even though
        # they hold raw audio and transcripts. Idempotent and cheap to repeat
        # on every session.
        with contextlib.suppress(OSError):
            os.chmod(base_dir, 0o700)
        try:
            os.chmod(session_dir, 0o700)
        except OSError:
            # Filesystems without Unix permission bits (exFAT USB, some
            # network mounts) can't chmod. Degrade to default perms with a
            # visible warning rather than blocking recording entirely — a
            # crash here would mean no session at all.
            log.warning(
                "Could not restrict permissions on session dir %s "
                "(recording continues with default perms)",
                session_dir,
                exc_info=True,
            )
        if hidden_layout:
            # First write into the new recording, before any other file, so a
            # crash leaves either an empty directory or a complete hidden
            # layout, never a flat start with stray state.
            try:
                create_state_dir(session_dir)
            except OSError:
                with contextlib.suppress(OSError):
                    session_dir.rmdir()
                raise
        self._session_dir = session_dir
        self._automatic_report_indexed = False
        self._automatic_report_template = (
            (automatic_report_template or "meeting-report")
            if automatic_report
            else None
        )

        self._transcript_file = None
        # Every canonical session mutation shares this lock.  In particular,
        # rename/finalize can never close the JSONL handle between an
        # append's write and flush.
        self._mutation_lock = threading.RLock()
        self._finalized = False
        self._write_failed: bool = False
        self._event_observer = None
        self._pending_name: str | None = None
        self._pending_slug: str | None = None
        start_event = {
            "type": "session_start",
            "schema_version": 1,
            "timestamp": now.isoformat(timespec="seconds"),
            "session_dir": str(self._session_dir),
        }
        if normalized_meeting_type != "general":
            start_event["meeting_type"] = normalized_meeting_type
        if normalized_mic_defaults:
            start_event["mic_speaker_defaults"] = normalized_mic_defaults
        if normalized_mic_identity is not None:
            start_event["mic_speaker_default_identity"] = normalized_mic_identity
        if prior_context_series is not None:
            start_event["prior_context_series"] = prior_context_series
        if automatic_report:
            start_event["automatic_report"] = True
            start_event["automatic_report_template"] = self._automatic_report_template
        start_written = self.append_event(start_event)
        if hidden_layout:
            record_hidden_layout_client(base_dir)
        if automatic_report:
            from scarecrow.automatic_report_index import (
                register_pending_automatic_report,
            )

            try:
                if not start_written:
                    raise OSError("automatic report Start metadata was not written")
                register_pending_automatic_report(
                    base_dir, self._session_dir.name, self._automatic_report_template
                )
                self._automatic_report_indexed = True
            except Exception as exc:
                log.warning(
                    "Automatic report recovery index unavailable for %s: %s",
                    self._session_dir.name,
                    exc,
                    exc_info=True,
                )
                from scarecrow.automatic_report_index import (
                    persist_automatic_report_start_index_failure,
                )

                try:
                    persist_automatic_report_start_index_failure(
                        self._session_dir,
                        self._session_dir.name,
                        self._automatic_report_template,
                        error="automatic_report_index_unavailable",
                    )
                except Exception:
                    log.warning(
                        "Could not persist automatic-report index failure for %s",
                        self._session_dir.name,
                        exc_info=True,
                    )
        with contextlib.suppress(OSError):
            marker = {
                "pid": os.getpid(),
                "start": now.isoformat(timespec="seconds"),
                "owner": "local-capture",
            }
            create_time = _this_process_create_time()
            if create_time is not None:
                marker["create_time"] = create_time
            _atomic_active_marker(self.active_marker_path, marker)

    @classmethod
    def open_existing(cls, session_dir: Path) -> Session:
        """Open a durably closed session without creating or appending files."""
        instance = cls.__new__(cls)
        instance._session_dir = Path(session_dir)
        instance._transcript_file = None
        instance._mutation_lock = threading.RLock()
        instance._finalized = True
        instance._write_failed = False
        instance._event_observer = None
        instance._pending_name = None
        instance._pending_slug = None
        return instance

    def validate_archive_attachment(self, recording_id):
        """Reject closed-session reuse before any binder or journal mutation."""
        from .archive_spans import ArchiveSpanError

        with self._mutation_lock:
            existing = getattr(self, "archive_registry", None)
            journal = getattr(self, "archive_turn_journal", None)
            if self._finalized or (
                journal is not None and (journal._closing or journal._closed)
            ):
                raise ArchiveSpanError("archive session is closed to new turns")
            if existing is not None and existing.recording_id != recording_id:
                raise ArchiveSpanError("archive recording identity changed")

    def begin_archive_spans(self, recording_id):
        """Attach registry and authoritative journal under session ownership."""
        from .archive_spans import ArchiveRegistry
        from .archive_turn_spans import ArchiveTurnJournal

        with self._mutation_lock:
            self.validate_archive_attachment(recording_id)
            existing = getattr(self, "archive_registry", None)
            if existing is not None:
                return existing
            self.archive_registry = ArchiveRegistry(self, recording_id)
            self.archive_turn_journal = ArchiveTurnJournal(self, recording_id)
            return self.archive_registry

    def drain_archive_spans(self, deadline):
        """Join the owned journal before finalization, detach or address changes."""
        from .archive_spans import ArchiveUnavailableError

        sealer = getattr(self, "_archive_turn_admission_sealer", None)
        if sealer is not None:
            sealer(deadline)
        journal = getattr(self, "archive_turn_journal", None)
        if journal is not None:
            try:
                journal.close(deadline)
            except ArchiveUnavailableError as exc:
                if journal.worker_alive:
                    raise
                self._archive_spans_unavailable = str(exc)
                return False
        return True

    def rename(self, name):
        self._guard_archive_rename()
        return super().rename(name)

    def _move_session_dir(self, new_dir: Path) -> None:
        """Keep the global auto-report index resolvable across directory moves."""
        old_dir = self._session_dir
        indexed = getattr(self, "_automatic_report_indexed", False)
        alias_prepared = False
        if indexed:
            from scarecrow.automatic_report_index import (
                prepare_pending_automatic_report_rename,
            )

            try:
                prepare_pending_automatic_report_rename(
                    old_dir.parent, old_dir.name, new_dir.name
                )
                alias_prepared = True
            except Exception:
                log.warning(
                    "Could not prepare automatic-report index address %s; "
                    "continuing rename without removing the old index entry",
                    old_dir.name,
                    exc_info=True,
                )
        super()._move_session_dir(new_dir)
        if indexed and alias_prepared:
            from scarecrow.automatic_report_index import (
                remove_pending_automatic_report,
            )

            try:
                remove_pending_automatic_report(old_dir.parent, old_dir.name)
            except Exception:
                log.warning(
                    "Could not remove old automatic-report index address %s",
                    old_dir.name,
                    exc_info=True,
                )

    def finalize_rename(self, target: str | None = None):
        self._guard_archive_rename()
        return super().finalize_rename(target=target)

    def _guard_archive_rename(self):
        journal = getattr(self, "archive_turn_journal", None)
        if journal is not None and journal.worker_alive:
            raise RuntimeError("archive journal must drain before rename")

    @property
    def session_dir(self) -> Path:
        """Returns the session directory."""
        return self._session_dir

    @property
    def audio_path(self) -> Path:
        """Returns path to audio.wav in session dir."""
        return self._session_dir / "audio.wav"

    @property
    def audio_sys_path(self) -> Path:
        """Returns path to system audio WAV in session dir."""
        return self._session_dir / "audio_sys.wav"

    def audio_path_for_segment(self, n: int) -> Path:
        """Return audio WAV path for segment *n* (1-based)."""
        if n == 1:
            return self._session_dir / "audio.wav"
        return self._session_dir / f"audio_seg{n}.wav"

    def audio_sys_path_for_segment(self, n: int) -> Path:
        """Return sys-audio WAV path for segment *n* (1-based)."""
        if n == 1:
            return self._session_dir / "audio_sys.wav"
        return self._session_dir / f"audio_sys_seg{n}.wav"

    @property
    def final_audio_path(self) -> Path:
        """Returns the audio file path — FLAC if compressed, WAV otherwise."""
        return resolve_audio_path(self._session_dir, "mic", 1) or self.audio_path

    @property
    def transcript_path(self) -> Path:
        """Returns path to transcript.jsonl in session dir."""
        return self._session_dir / "transcript.jsonl"

    @property
    def write_failed(self) -> bool:
        """True if a transcript write has failed (e.g. disk full)."""
        return self._write_failed

    def append_event(self, event: dict) -> bool:
        """Append a JSON event to transcript.jsonl and flush immediately.

        Returns True only when the line was durably handed to the file; the
        event observer (if any) sees exactly the lines that were written.
        """
        with self._mutation_lock:
            if self._finalized or self._write_failed:
                return False
            line = json.dumps(event) + "\n"
            try:
                if self._transcript_file is None:
                    self._transcript_file = self.transcript_path.open(
                        "a", encoding="utf-8"
                    )
                self._transcript_file.write(line)
                self._transcript_file.flush()
            except (OSError, ValueError):
                log.exception("Failed to write to transcript file")
                self._write_failed = True
                return False
            observer = self._event_observer
            if observer is not None:
                try:
                    observer(event, line.encode("utf-8"))
                except Exception:
                    log.exception("Transcript event observer failed")
            return True

    def observe_events(self, observer) -> None:
        """Replay the durable lines to ``observer(event, raw_line)``, then follow.

        Replay and registration share the write lock, so the observer sees
        every line of ``transcript.jsonl`` exactly once and in file order.
        Passing ``None`` stops observing.
        """
        with self._mutation_lock:
            self._event_observer = None
            if observer is None:
                return
            if self._transcript_file is not None:
                self._transcript_file.flush()
            if self.transcript_path.exists():
                for raw in self.transcript_path.read_bytes().splitlines(keepends=True):
                    observer(json.loads(raw), raw)
            self._event_observer = observer

    def force_flush(self) -> None:
        """Durably flush the current JSONL handle without finalizing it."""
        with self._mutation_lock:
            if self._write_failed:
                raise OSError("session transcript is unavailable")
            if self._transcript_file is None:
                return
            try:
                self._transcript_file.flush()
                # Only on explicit commands (annotations, mutes, flush), never per line.
                full_fsync(self._transcript_file.fileno())
            except (OSError, ValueError) as exc:
                self._write_failed = True
                raise OSError("could not flush session transcript") from exc

    def write_segment_boundary(self, segment: int, elapsed: int) -> None:
        """Write a segment_boundary event to the transcript."""
        self.append_event(
            {
                "type": "segment_boundary",
                "segment": segment,
                "elapsed": elapsed,
                "timestamp": audio_layout.datetime.now().isoformat(timespec="seconds"),
            }
        )

    def write_end_header(self) -> None:
        """Write session end timestamp to transcript."""
        ts = audio_layout.datetime.now().isoformat(timespec="seconds")
        self.append_event({"type": "session_end", "timestamp": ts})

    def finalize(self) -> None:
        """Closes any open file handles (phase-1 / TUI-shutdown teardown).

        Deliberately does NOT release the ``.active`` liveness marker — a
        session's phase-2 post-processing (compress/diarize/summarize, see
        ``ScarecrowApp.post_exit_cleanup``) can still be running after this
        returns, and ``scripts/cleanup.py`` / ``scripts/report.py`` must keep
        treating the session as live until that work finishes (INV-5). Call
        ``release_active_marker()`` once phase-2 has actually completed (or
        been skipped for good, e.g. a discard).
        """
        import time

        journal = getattr(self, "archive_turn_journal", None)
        if journal is not None and (not journal._closed or journal.error):
            self.drain_archive_spans(time.monotonic() + 5.0)
        with self._mutation_lock:
            self._finalized = True
            if self._transcript_file is not None:
                self._transcript_file.close()
                self._transcript_file = None
