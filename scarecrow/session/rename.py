"""
Session rename mixin (RenameMixin): pending-name staging, slug computation, and rename
finalization against the transcript file and session directory.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from scarecrow.atomic_io import fsync_directory, full_fsync, rename_noreplace

from . import audio_layout
from .audio_layout import log


class RenameMixin:
    """
    Session rename mixin (RenameMixin): pending-name staging, slug computation, and
    rename finalization against the transcript file and session directory.
    """

    def rename(self, name: str) -> None:
        """Rename the session directory by appending a slugified name."""
        with self._mutation_lock:
            self._rename_locked(name)

    def _rename_locked(self, name: str) -> None:
        slug = self._slugify(name)
        if not slug:
            return

        # Close transcript file before rename
        self._close_transcript_file()

        new_dir = self._rename_target(slug)
        if new_dir == self._session_dir:
            return
        self._move_session_dir(new_dir)

        # Write rename event (lazy open will reopen transcript at new path)
        self.append_event(self._session_renamed_event(name, slug))

    def _close_transcript_file(self) -> None:
        """Flush and close the transcript handle if open (lazy open reopens it)."""
        if self._transcript_file is not None:
            self._transcript_file.flush()
            self._transcript_file.close()
            self._transcript_file = None

    def _session_renamed_event(self, name: str | None, slug: str) -> dict:
        """The ``session_renamed`` transcript event for the current directory."""
        return {
            "type": "session_renamed",
            "timestamp": audio_layout.datetime.now().isoformat(timespec="seconds"),
            "name": name,
            "slug": slug,
            "session_dir": str(self._session_dir),
        }

    def _rename_target(self, slug: str) -> Path:
        """First free ``<timestamp>_<slug>[-N]`` sibling, or the current directory.

        Always built from the timestamp prefix (``YYYY-MM-DD_HH-MM-SS``, 19
        chars) so repeated renames replace the slug instead of appending. A
        name taken by another recording gets a ``-2``..``-99`` suffix rather
        than colliding with it.
        """
        base = f"{self._session_dir.name[:19]}_{slug}"
        parent = self._session_dir.parent
        for attempt in range(1, 100):
            candidate = parent / (base if attempt == 1 else f"{base}-{attempt}")
            if candidate == self._session_dir:
                return candidate
            if not candidate.exists() and not candidate.is_symlink():
                return candidate
        raise FileExistsError(f"no free rename target for {base}")

    def _move_session_dir(self, new_dir: Path) -> None:
        """Move without ever replacing a target, then commit the parent entry."""
        rename_noreplace(self._session_dir, new_dir)
        self._session_dir = new_dir
        fsync_directory(new_dir.parent)

    @staticmethod
    def _slugify(name: str) -> str:
        """Slug logic shared by ``rename()`` and ``set_pending_name()``."""
        slug = re.sub(r"[^a-z0-9-]", "", name.lower().replace(" ", "-"))
        return re.sub(r"-+", "-", slug).strip("-")[:60]

    def set_pending_name(self, name: str | None) -> None:
        """Record *name* to be applied at ``finalize_rename()`` time.

        Deliberately does NOT move the session directory — the live
        directory must never move while a writer may still be appending to
        it (INV-5). Call sites that used to invoke ``rename()`` mid-session
        (e.g. the ``/mn`` command) now call this instead, and the actual
        move happens once via ``finalize_rename()`` after recording has
        durably stopped. A later call replaces the pending name rather than
        stacking, mirroring ``rename()``'s "twice replaces the slug"
        behavior.  Passing ``None`` clears a previously pending name after its
        active Name annotation is deleted.
        """
        with self._mutation_lock:
            if name is None:
                self._pending_name = None
                self._pending_slug = None
                return
            slug = self._slugify(name)
            if not slug:
                return
            self._pending_name = name
            self._pending_slug = slug

    def finalize_rename(self, target: str | None = None) -> None:
        """Apply a name set via ``set_pending_name()``, moving the session
        directory now that recording has durably stopped.

        No-op if no rename is pending. This performs the same directory
        move ``rename()`` does inline, deferred to finalize time so nothing
        ever moves the live directory out from under an open writer
        (INV-5). Must run before ``release_active_marker()`` so external
        tools (``scripts/cleanup.py``, ``scripts/report.py``) still see the
        ``.active`` marker — and therefore leave the directory alone — for
        the duration of the move.
        """
        with self._mutation_lock:
            self._finalize_rename_locked(target=target)

    def pending_rename_target(self) -> str | None:
        """Directory name ``finalize_rename()`` will move to, or None."""
        with self._mutation_lock:
            if self._pending_slug is None:
                return None
            return self._rename_target(self._pending_slug).name

    def _finalize_rename_locked(self, *, target: str | None = None) -> None:
        if self._pending_slug is None:
            return
        if not self._session_dir.is_dir():
            # A stale address must never recreate or move a missing directory.
            log.warning("Session directory missing; rename skipped")
            self._pending_slug = None
            self._pending_name = None
            return
        # The pending name is cleared only after the move succeeds, so a
        # failed move keeps the owner's name for a retry or recovery.
        slug = self._pending_slug
        name = self._pending_name

        # Close the transcript handle before the move, if a caller still
        # has it open — mirrors rename()'s behavior for the still-live
        # case. In the normal flow finalize_rename() runs after finalize()
        # has already closed it.
        transcript_was_live = self._transcript_file is not None and not self._finalized
        self._close_transcript_file()

        new_dir = self._rename_target(slug)
        if target is not None and new_dir.name != target:
            raise RuntimeError(
                f"Rename target changed from journaled address {target!r} "
                f"to {new_dir.name!r}"
            )
        unchanged = new_dir == self._session_dir
        if not unchanged:
            self._move_session_dir(new_dir)
        self._pending_slug = None
        self._pending_name = None
        if unchanged:
            return

        event = self._session_renamed_event(name, slug)
        if transcript_was_live:
            # Lazy reopen (via append_event) picks the transcript back up
            # at the new path, same as rename()'s live-session path.
            self.append_event(event)
        else:
            # append_event() no-ops once finalize() has run — the normal
            # case, since finalize_rename() runs during phase-2
            # post-processing, after phase-1 finalize() already closed the
            # transcript. Write the event directly so the rename is still
            # recorded even though the session is no longer "live".
            try:
                with self.transcript_path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(event) + "\n")
                    f.flush()
                    full_fsync(f.fileno())
            except OSError:
                log.exception(
                    "Failed to write session_renamed event to transcript file"
                )
