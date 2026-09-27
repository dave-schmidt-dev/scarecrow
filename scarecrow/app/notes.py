"""
Note submission, speaker-recall, context display, and the notes/context input handlers.
"""

from __future__ import annotations

import contextlib
from datetime import datetime

from rich.markup import escape
from textual.css.query import NoMatches
from textual.widgets import Input, Static

from . import state


class NotesMixin:
    """
    Note submission, speaker-recall, context display, and the notes/context input
    handlers.
    """

    def _submit_note(self) -> None:
        """Read the note input, write to overlay and transcript, then clear input."""
        try:
            input_widget = self.query_one("#note-input", Input)
        except NoMatches:
            return
        raw = input_widget.value.strip()
        if not raw:
            return

        # Parse optional prefix: /task, /t
        tag = "NOTE"
        bare_marker = False  # True when a tag prefix was typed with no body text
        for prefix, prefix_tag in self._NOTE_PREFIXES.items():
            if raw.lower().startswith(prefix + " "):
                tag = prefix_tag
                raw = raw[len(prefix) + 1 :].strip()
                break
            if raw.lower() == prefix:
                tag = prefix_tag
                raw = ""
                break

        if not raw:
            # Bare prefix with no text: only TASK and CONTEXT become zero-content
            # marker events.  Bare /sp triggers speaker recall: if a prior
            # same-class session is found, prefill the input with the recalled
            # hint string and write a dim confirmation line so the user can
            # review/edit before pressing Enter again to commit.  If no match
            # is found, fall through to a no-op (clear + return) — bare /sp has
            # never written a note on its own, so nothing is committed.
            if tag in self._BARE_MARKER_TAGS:
                bare_marker = True
            elif tag == "SPEAKERS":
                recalled = self._try_recall_speakers()
                if recalled is not None:
                    hint_str, prior_slug = recalled
                    input_widget.value = hint_str
                    msg = (
                        f"[dim italic]↻ recalled speakers from"
                        f" {prior_slug}[/dim italic]"
                    )
                    self._write_overlay(msg)
                    return
                # No match — no-op (clear + return). To diarize, the user
                # types /sp with explicit names; auto-detect diarization on an
                # existing session is available via the `reprocess` CLI.
                input_widget.value = ""
                return
            else:
                input_widget.value = ""
                return

        timestamp = datetime.now().strftime("%H:%M:%S")

        if bare_marker:
            # Zero-content marker: glanceable confirmation, no body text.
            styled_line = (
                f"[bold cyan]\u2691 [{tag}][/bold cyan]"
                f" [dim]{timestamp}[/dim]"
                " \u2014 [dim italic]moment flagged[/dim italic]"
            )
        else:
            escaped_raw = escape(raw)
            styled_line = (
                f"[bold cyan][{tag}][/bold cyan]"
                f" [dim]{timestamp}[/dim] \u2014 {escaped_raw}"
            )

        # _write_overlay suppresses NoMatches internally; the original
        # log.error("Note pane unavailable") is intentionally omitted here
        # because the helper handles both single and two_column modes.
        self._write_overlay(styled_line)
        # Show parsed confirmation for /speakers command
        if tag == "SPEAKERS":
            from scarecrow.diarizer import (
                format_speakers_confirmation,
                parse_speakers_note,
            )

            info = parse_speakers_note(raw)
            confirm = format_speakers_confirmation(info)
            self._write_overlay(f"  [dim italic]{confirm}[/dim italic]")

        if self._runtime_capture.resource_view.session is not None:
            self._runtime_capture.resource_view.session.append_event(
                {
                    "type": "note",
                    "tag": tag,
                    "elapsed": self._elapsed,
                    "timestamp": datetime.now().isoformat(timespec="seconds"),
                    "text": raw,
                }
            )

        self._note_counts[tag] = self._note_counts.get(tag, 0) + 1
        self._word_count += len(raw.split())
        self._sync_info_bar()
        self._update_context_display()
        input_widget.value = ""

    def _try_recall_speakers(self) -> tuple[str, str] | None:
        """Attempt to recall speaker hints from the most recent matching prior session.

        Delegates to :func:`scarecrow.speaker_recall.recall_speaker_hint`.
        Returns ``None`` when the current session has no class tag, no
        matching prior session exists, or the session state is unavailable.

        Returns:
            A ``(hint_string, prior_slug)`` tuple on success, or ``None``.
        """
        if self._runtime_capture.resource_view.session is None:
            return None
        from scarecrow.speaker_recall import recall_speaker_hint

        try:
            return recall_speaker_hint(
                self._cfg.DEFAULT_RECORDINGS_DIR,
                self._runtime_capture.resource_view.session.session_dir,
            )
        except Exception:
            state.log.exception("_try_recall_speakers: unexpected error")
            return None

    def _update_context_display(self) -> None:
        try:
            display = self.query_one("#context-display", Static)
        except NoMatches:
            return
        parts = []
        for label, key in [
            ("Tasks", "TASK"),
            ("Notes", "NOTE"),
            ("Context", "CONTEXT"),
            ("Speakers", "SPEAKERS"),
        ]:
            count = self._note_counts.get(key, 0)
            if count > 0:
                parts.append(f"{label}: {count}")
        if parts:
            display.update(" · ".join(parts))
            display.display = True
        else:
            display.update("")
            display.display = False

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "note-input":
            return
        raw = event.input.value.strip()
        lower = raw.lower()
        if lower in ("/help", "/h", "?"):
            self._show_help()
            return
        if lower in ("/flush", "/f"):
            self._handle_flush()
            return
        if lower.startswith("/mn ") or lower.startswith("/meeting "):
            self._handle_meeting_name(raw)
            return
        self._submit_note()

    def on_input_changed(self, event: Input.Changed) -> None:
        """Update the notes label to mirror the current command being typed."""
        if event.input.id != "note-input":
            return
        with contextlib.suppress(NoMatches):
            label = self.query_one("#notes-label", Static)
            label.update(self._notes_label_for(event.value))

    def _notes_label_for(self, raw: str) -> str:
        """Build the contextual notes-label text for the current input value."""
        stripped = raw.strip()
        lower = stripped.lower()
        prefix: str | None = None
        if lower == "/sp" or lower == "/speakers":
            prefix = lower
            args = ""
        elif lower.startswith("/sp ") or lower.startswith("/speakers "):
            prefix = "/speakers" if lower.startswith("/speakers ") else "/sp"
            args = stripped[len(prefix) + 1 :].strip()
        else:
            return self._DEFAULT_NOTES_LABEL

        if not args:
            return self._SPEAKERS_HINT_EMPTY

        from scarecrow.diarizer import parse_speakers_note

        info = parse_speakers_note(args)
        parts: list[str] = []
        if info.mic_speakers:
            parts.append(f"mic: {', '.join(info.mic_speakers)}")
        if info.sys_speakers:
            parts.append(f"sys: {', '.join(info.sys_speakers)}")
        if not parts:
            return self._SPEAKERS_HINT_EMPTY
        joined = "   ".join(parts)
        return f"Speakers  [dim](preview)[/dim]  [green]{joined}[/green]"
