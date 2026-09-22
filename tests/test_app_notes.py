"""Note submission and note event tests."""

from __future__ import annotations

import json
import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
from textual.widgets import Input

from scarecrow.app import AppState, ScarecrowApp
from tests.helpers import _app, _mock_recorder, _mock_transcriber, _read_jsonl, _sys_app

# ---------------------------------------------------------------------------
# Phase 5: Note submission logic
# ---------------------------------------------------------------------------


async def test_note_submission_writes_to_overlay() -> None:
    """_submit_note must write the note text to the overlay (_overlay_lines)."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "test note text"

        # Clear overlay so we can measure deltas
        app._overlay_lines.clear()

        app._submit_note()
        await pilot.pause()

        overlay_text = " ".join(str(line) for line in app._overlay_lines)
        assert "test note text" in overlay_text


async def test_note_submission_clears_input() -> None:
    """_submit_note must clear the Input widget value after submission."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "clear me"

        app._submit_note()
        await pilot.pause()

        assert input_widget.value == ""


async def test_note_submission_includes_tag_prefix() -> None:
    """_submit_note must include the tag in the overlay output."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "/task follow up on this"

        app._overlay_lines.clear()

        app._submit_note()
        await pilot.pause()

        overlay_text = " ".join(str(line) for line in app._overlay_lines)
        assert "TASK" in overlay_text


async def test_note_submission_increments_word_count() -> None:
    """_submit_note must increment _word_count by the number of words in the note."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._word_count = 0
        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "hello world"

        app._submit_note()
        await pilot.pause()

        assert app._word_count == 2


async def test_empty_note_submission_is_noop() -> None:
    """_submit_note with empty or whitespace input must not write to overlay."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause(delay=0.2)

        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "   "

        initial_overlay_count = len(app._overlay_lines)
        initial_word_count = app._word_count

        app._submit_note()
        await pilot.pause()

        assert len(app._overlay_lines) == initial_overlay_count
        assert app._word_count == initial_word_count


async def test_note_submission_when_idle() -> None:
    """_submit_note without a session must still write to overlay (UI-only)."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._runtime_capture.update_resources(session=None)
        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "no session note"

        app._overlay_lines.clear()

        app._submit_note()
        await pilot.pause()

        overlay_text = " ".join(str(line) for line in app._overlay_lines)
        assert "no session note" in overlay_text


async def test_note_submission_writes_to_session(tmp_path: Path) -> None:
    """_submit_note must write the note line to the transcript file via session."""
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._runtime_capture.update_resources(session=real_session)
        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "/task save this note"

        app._submit_note()
        await pilot.pause()

    events = _read_jsonl(real_session.transcript_path)
    note_events = [e for e in events if e.get("type") == "note"]
    assert any(
        e.get("tag") == "TASK" and "save this note" in e.get("text", "")
        for e in note_events
    )


async def test_enter_submits_note() -> None:
    """Pressing Enter in the note Input must submit the note to overlay."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        input_widget = app.query_one("#note-input", Input)
        await pilot.click("#note-input")
        await pilot.pause()

        input_widget.value = "enter key note"

        app._overlay_lines.clear()

        await pilot.press("enter")
        await pilot.pause()

        overlay_text = " ".join(str(line) for line in app._overlay_lines)
        assert "enter key note" in overlay_text


# ---------------------------------------------------------------------------
# Note count tracking
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_note_counts_increment(mock_session_cls, mock_recorder_cls) -> None:
    """_note_counts must track counts per type after each submission."""
    mock_recorder_cls.return_value = _mock_recorder()
    mock_session_cls.return_value = MagicMock()

    async with _app(with_transcriber=True).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._start_recording()
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        input_widget = app.query_one("#note-input", Input)

        # Submit a plain note
        input_widget.value = "plain note here"
        app._submit_note()
        await pilot.pause()

        # Submit a /task note
        input_widget.value = "/task follow up on this"
        app._submit_note()
        await pilot.pause()

        assert app._note_counts["NOTE"] == 1
        assert app._note_counts["TASK"] == 1


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_note_display_shows_task_and_note_counts(
    mock_session_cls, mock_recorder_cls
) -> None:
    """_note_counts must track Tasks and Notes counts after submissions."""
    mock_recorder_cls.return_value = _mock_recorder()
    mock_session_cls.return_value = MagicMock()

    async with _app(with_transcriber=True).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._start_recording()
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        input_widget = app.query_one("#note-input", Input)

        # Add a task note
        input_widget.value = "/task follow up"
        app._submit_note()
        await pilot.pause()

        # Add a plain note
        input_widget.value = "plain note"
        app._submit_note()
        await pilot.pause()

        assert app._note_counts["TASK"] == 1
        assert app._note_counts["NOTE"] == 1


async def test_note_event_has_timestamp_and_elapsed(tmp_path: Path) -> None:
    """note events must include both an ISO 8601 timestamp field and elapsed."""
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._runtime_capture.update_resources(session=real_session)
        app._elapsed = 55
        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "note with timestamp"

        app._submit_note()
        await pilot.pause()

    events = [
        json.loads(line)
        for line in real_session.transcript_path.read_text().splitlines()
    ]
    note_events = [e for e in events if e.get("type") == "note"]
    assert note_events, "Expected at least one note event"
    ev = note_events[0]
    assert "elapsed" in ev, "note event must have 'elapsed' field"
    assert "timestamp" in ev, "note event must have 'timestamp' field"
    pattern = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$"
    assert re.match(pattern, ev["timestamp"]), (
        f"note timestamp {ev['timestamp']!r} does not match ISO 8601"
    )


async def test_speakers_command_writes_speakers_note(tmp_path: Path) -> None:
    """The /speakers command must write a SPEAKERS-tagged note to the session."""
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._runtime_capture.update_resources(session=real_session)
        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "/sp mic:Dave sys:Mike,Justin"

        app._submit_note()
        await pilot.pause()

    events = _read_jsonl(real_session.transcript_path)
    speaker_events = [e for e in events if e.get("tag") == "SPEAKERS"]
    assert len(speaker_events) == 1
    assert "mic:Dave" in speaker_events[0]["text"]
    assert "sys:Mike,Justin" in speaker_events[0]["text"]


async def test_speakers_command_shows_confirmation() -> None:
    """The /speakers command must show a parsed confirmation in the overlay."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "/speakers mic:Dave sys:Mike"

        app._overlay_lines.clear()

        app._submit_note()
        await pilot.pause()

        overlay_text = " ".join(str(line) for line in app._overlay_lines)
        assert "Speakers set" in overlay_text
        assert "Dave" in overlay_text


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_mn_command_sets_pending_name(
    mock_session_cls, mock_recorder_cls
) -> None:
    """The /mn command must defer the rename via set_pending_name(), never
    calling session.rename() directly.

    Bug 1 fix: the live session directory must never move while a writer
    may still be appending to it (INV-5). ``/mn`` used to call
    ``session.rename()`` immediately (mid-session); it now records the name
    in-memory only via ``set_pending_name()``. The actual move happens once,
    later, via ``session.finalize_rename()`` — called from
    ``ScarecrowApp.post_exit_cleanup()`` after recording has durably
    stopped. See ``test_mn_finalize_rename_moves_dir_only_after_durable_close``
    for the end-to-end regression coverage of that deferred path.
    """
    mock_rec = _mock_recorder()
    mock_recorder_cls.return_value = mock_rec
    mock_session = MagicMock()
    mock_session_cls.return_value = mock_session

    app = ScarecrowApp(transcriber=_mock_transcriber())
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        app._start_recording()
        await pilot.pause(delay=0.3)

        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "/mn Standup with Team"
        await pilot.press("enter")
        await pilot.pause()

        mock_session.set_pending_name.assert_called_once_with("Standup with Team")
        mock_session.rename.assert_not_called()


# ---------------------------------------------------------------------------
# Bug 1 (Track A) regression: /mn must defer the rename past durable close
# ---------------------------------------------------------------------------


async def test_mn_finalize_rename_moves_dir_only_after_durable_close() -> None:
    """CR-7 / INV-5 regression: the live session dir must never move while a
    writer may still be appending to it — it only moves once BOTH channels
    have durably closed, via the real ``cleanup_after_exit`` (phase 1) ->
    ``post_exit_cleanup`` -> ``finalize_rename`` (phase 2) path.

    Real ``Session`` + real ``AudioRecorder`` + real ``SystemAudioCapture``
    drive this end-to-end. Only ``sounddevice`` is mocked (headless — no
    CoreAudio hardware touched); ``soundfile`` is the genuine package, so
    both channels perform a real durable close and real FLAC compression.
    Diarization/summarization self-skip here (no /speakers
    note was set, and the autouse ``_no_summarizer`` fixture stubs the
    summarizer), so no heavy ML model gets loaded.

    Pre-fix, ``/mn`` called ``Session.rename()`` immediately — i.e. while
    the mic/sys writers could still be live. This test pins that race shut:
    the on-disk directory must be provably unchanged (and neither writer
    durably closed) right after ``/mn``, and only renamed once
    ``post_exit_cleanup`` has actually run.
    """
    mock_sd_module = MagicMock()
    mock_sd_module.InputStream.return_value = MagicMock()
    mock_sd_module.query_devices.return_value = {
        "default_samplerate": 48000.0,
        "max_input_channels": 2,
    }

    with patch.dict("sys.modules", {"sounddevice": mock_sd_module}):
        app = _sys_app()
        async with app.run_test() as pilot:
            await pilot.pause(delay=0.3)
            assert app.state is AppState.RECORDING
            session = app._runtime_capture.resource_view.session
            mic_recorder = app._runtime_capture.resource_view.mic
            sys_capture = app._runtime_capture.resource_view.system
            assert session is not None
            assert mic_recorder is not None
            assert sys_capture is not None

            original_dir = session.session_dir
            assert original_dir.exists()

            # Push one real chunk to each writer's queue — real soundfile
            # writes land on disk from here on.
            mic_recorder._write_queue.put(("audio", np.zeros((1024, 1), dtype="int16")))
            sys_capture._write_queue.put(("audio", np.zeros(1024, dtype="int16")))
            await pilot.pause(delay=0.2)

            input_widget = app.query_one("#note-input", Input)
            input_widget.value = "/mn justin and tom"
            await pilot.press("enter")
            await pilot.pause()

            # (1) Not observable while writers are live: /mn is in-memory
            # only — the on-disk dir must be untouched, and neither writer
            # has durably closed yet.
            assert session.session_dir == original_dir
            assert original_dir.exists()
            assert mic_recorder.is_durably_closed is False
            assert sys_capture.is_durably_closed is False

            # Phase 1: hardware teardown (stop + durable close). No rename.
            app.cleanup_after_exit(include_ui=False)
            completed = app._completed_session
            assert completed is session

            # (3) Both writers durably closed after phase-1 teardown.
            assert mic_recorder.is_durably_closed is True
            assert sys_capture.is_durably_closed is True
            assert completed.session_dir == original_dir, (
                "dir must still be unrenamed immediately after phase-1 teardown"
            )

            # Phase 2: finalize_rename() + compression.
            app.post_exit_cleanup()

    renamed_dir = completed.session_dir
    assert renamed_dir != original_dir, "finalize_rename() must have moved the dir"
    assert renamed_dir.exists()
    assert not original_dir.exists()

    # (2) Both channels present as FLAC — no incomplete/partial artifacts.
    assert (renamed_dir / "audio.flac").exists()
    assert (renamed_dir / "audio_sys.flac").exists()
    for stray in (
        "audio.wav",
        "audio_sys.wav",
        "audio.wav.partial",
        "audio_sys.wav.partial",
        "audio.wav.incomplete",
        "audio_sys.wav.incomplete",
    ):
        assert not (renamed_dir / stray).exists(), (
            f"stray artifact left behind: {stray}"
        )


# ---------------------------------------------------------------------------
# _notes_label_for — pure helper, no TUI needed
# ---------------------------------------------------------------------------


class TestNotesLabelFor:
    """Direct unit tests for the _notes_label_for pure helper."""

    def _make_app(self) -> ScarecrowApp:
        from scarecrow.app import ScarecrowApp

        return ScarecrowApp()

    def test_non_sp_command_returns_default_label(self) -> None:
        app = self._make_app()
        result = app._notes_label_for("/task do something")
        assert result == app._DEFAULT_NOTES_LABEL

    def test_empty_input_returns_default_label(self) -> None:
        app = self._make_app()
        assert app._notes_label_for("") == app._DEFAULT_NOTES_LABEL

    def test_sp_alone_returns_hint_empty(self) -> None:
        app = self._make_app()
        assert app._notes_label_for("/sp") == app._SPEAKERS_HINT_EMPTY

    def test_speakers_alone_returns_hint_empty(self) -> None:
        app = self._make_app()
        assert app._notes_label_for("/speakers") == app._SPEAKERS_HINT_EMPTY

    def test_sp_with_mic_and_sys_renders_preview(self) -> None:
        app = self._make_app()
        result = app._notes_label_for("/sp mic:Dave sys:Mike,Justin")
        assert "mic: Dave" in result
        assert "sys: Mike, Justin" in result
        assert "preview" in result

    def test_speakers_long_form_with_args_renders_preview(self) -> None:
        app = self._make_app()
        result = app._notes_label_for("/speakers sys:Alice,Bob")
        assert "sys: Alice, Bob" in result

    def test_sp_with_bare_names_renders_mic_preview(self) -> None:
        """Bare names (no prefix) are treated as mic speakers in the hint."""
        app = self._make_app()
        result = app._notes_label_for("/sp Dave Sarah")
        assert "mic: Dave, Sarah" in result

    def test_sp_with_only_whitespace_args_returns_hint_empty(self) -> None:
        """'/sp ' (trailing space, no real content) should show the empty hint."""
        app = self._make_app()
        result = app._notes_label_for("/sp   ")
        assert result == app._SPEAKERS_HINT_EMPTY

    def test_case_insensitive_prefix(self) -> None:
        app = self._make_app()
        result = app._notes_label_for("/SP mic:Dave")
        assert "mic: Dave" in result


# ---------------------------------------------------------------------------
# Bare /t and /c marker-flag tests (Task 3)
# ---------------------------------------------------------------------------


async def test_bare_t_emits_zero_content_task_event(tmp_path: Path) -> None:
    """Bare /t (no args) must emit a zero-content TASK note event to the session."""
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._runtime_capture.update_resources(session=real_session)
        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "/t"

        app._submit_note()
        await pilot.pause()

    events = _read_jsonl(real_session.transcript_path)
    note_events = [e for e in events if e.get("type") == "note"]
    assert len(note_events) == 1
    ev = note_events[0]
    assert ev["tag"] == "TASK"
    assert ev["text"] == ""


async def test_bare_task_emits_zero_content_task_event(tmp_path: Path) -> None:
    """Bare /task (no args) must emit a zero-content TASK note event."""
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._runtime_capture.update_resources(session=real_session)
        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "/task"

        app._submit_note()
        await pilot.pause()

    events = _read_jsonl(real_session.transcript_path)
    note_events = [e for e in events if e.get("type") == "note"]
    assert len(note_events) == 1
    assert note_events[0]["tag"] == "TASK"
    assert note_events[0]["text"] == ""


async def test_bare_c_emits_zero_content_context_event(tmp_path: Path) -> None:
    """Bare /c (no args) must emit a zero-content CONTEXT note event."""
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._runtime_capture.update_resources(session=real_session)
        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "/c"

        app._submit_note()
        await pilot.pause()

    events = _read_jsonl(real_session.transcript_path)
    note_events = [e for e in events if e.get("type") == "note"]
    assert len(note_events) == 1
    assert note_events[0]["tag"] == "CONTEXT"
    assert note_events[0]["text"] == ""


async def test_bare_t_shows_flag_confirmation_in_overlay() -> None:
    """Bare /t must show the ⚑ [TASK] flagged confirmation in the overlay."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "/t"

        app._overlay_lines.clear()
        app._submit_note()
        await pilot.pause()

        overlay_text = " ".join(str(line) for line in app._overlay_lines)
        assert "TASK" in overlay_text
        assert "moment flagged" in overlay_text or "⚑" in overlay_text


async def test_t_with_text_unchanged(tmp_path: Path) -> None:
    """/t <text> must still write a TASK note with the provided text."""
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._runtime_capture.update_resources(session=real_session)
        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "/t follow up on budget"

        app._submit_note()
        await pilot.pause()

    events = _read_jsonl(real_session.transcript_path)
    note_events = [e for e in events if e.get("type") == "note"]
    assert len(note_events) == 1
    assert note_events[0]["tag"] == "TASK"
    assert note_events[0]["text"] == "follow up on budget"


async def test_bare_t_increments_task_count() -> None:
    """Bare /t must increment the TASK note counter."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "/t"

        app._submit_note()
        await pilot.pause()

        assert app._note_counts.get("TASK", 0) == 1


# ---------------------------------------------------------------------------
# Bare /sp recall — speaker hint prefill (Task: speaker recall)
# ---------------------------------------------------------------------------


async def test_bare_sp_with_match_prefills_input_and_does_not_write_note(
    tmp_path: Path,
) -> None:
    """Bare /sp with a matching prior session prefills the input; no note written."""
    import json as _json

    from scarecrow.session import Session

    # Build a prior matching session with a sys: speaker note
    prior_dir = tmp_path / "2026-01-14_10-00-00_itn260-week1"
    prior_dir.mkdir()
    prior_transcript = prior_dir / "transcript.jsonl"
    prior_transcript.write_text(
        "\n".join(
            [
                _json.dumps(
                    {
                        "type": "note",
                        "tag": "SPEAKERS",
                        "elapsed": 5,
                        "timestamp": "2026-01-14T10:00:05",
                        "text": "sys:Dr. Smith",
                    }
                ),
                _json.dumps(
                    {"type": "session_end", "timestamp": "2026-01-14T10:01:00"}
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # Create current session with a matching tag slug
    real_session = Session(base_dir=tmp_path)
    real_session.rename("itn260-week2")

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._runtime_capture.update_resources(session=real_session)
        app._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "/sp"

        app._overlay_lines.clear()
        app._submit_note()
        await pilot.pause()

        # Input must be prefilled with the recalled hint — not empty
        assert input_widget.value.startswith("/sp")
        assert "Dr. Smith" in input_widget.value

        # The overlay must show the recall confirmation, not a SPEAKERS write
        overlay_text = " ".join(str(line) for line in app._overlay_lines)
        assert "recalled" in overlay_text.lower() or "itn260" in overlay_text.lower()

    # No SPEAKERS note must have been written to the transcript
    events = _read_jsonl(real_session.transcript_path)
    speaker_events = [e for e in events if e.get("tag") == "SPEAKERS"]
    assert len(speaker_events) == 0, "bare /sp recall must NOT write a SPEAKERS note"


async def test_bare_sp_no_match_clears_input_and_does_not_prefill(
    tmp_path: Path,
) -> None:
    """Bare /sp with no matching prior session: clears input, writes no note."""
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)
    real_session.rename("itn260-week1")

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._runtime_capture.update_resources(session=real_session)
        app._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "/sp"

        app._submit_note()
        await pilot.pause()

        # No match → input must be cleared (original no-op behavior)
        assert input_widget.value == ""

    # No SPEAKERS note written
    events = _read_jsonl(real_session.transcript_path)
    speaker_events = [e for e in events if e.get("tag") == "SPEAKERS"]
    assert len(speaker_events) == 0


async def test_bare_sp_second_enter_commits_speakers_note(tmp_path: Path) -> None:
    """After recall prefills the input, second Enter commits the SPEAKERS note."""
    import json as _json

    from scarecrow.session import Session

    # Build prior session with speaker data
    prior_dir = tmp_path / "2026-01-14_10-00-00_itn260-week1"
    prior_dir.mkdir()
    (prior_dir / "transcript.jsonl").write_text(
        _json.dumps(
            {
                "type": "note",
                "tag": "SPEAKERS",
                "elapsed": 5,
                "timestamp": "2026-01-14T10:00:05",
                "text": "sys:Dr. Smith",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    real_session = Session(base_dir=tmp_path)
    real_session.rename("itn260-week2")

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._runtime_capture.update_resources(session=real_session)
        app._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        input_widget = app.query_one("#note-input", Input)

        # First Enter: bare /sp → recall prefills
        input_widget.value = "/sp"
        app._submit_note()
        await pilot.pause()

        assert input_widget.value.startswith("/sp")
        assert "Dr. Smith" in input_widget.value

        # Second Enter: the prefilled value is now a normal /sp <hint> → writes note
        app._submit_note()
        await pilot.pause()

    events = _read_jsonl(real_session.transcript_path)
    speaker_events = [e for e in events if e.get("tag") == "SPEAKERS"]
    assert len(speaker_events) == 1, "second Enter must commit the SPEAKERS note"
    assert "Dr. Smith" in speaker_events[0].get("text", "")


async def test_bare_sp_speakers_json_multiword_round_trips_end_to_end(
    tmp_path: Path,
) -> None:
    """speakers.json multi-word recall round-trips: prefill → commit → parses back.

    The speakers.json source quotes names with spaces, so the committed
    SPEAKERS note must parse back to the exact multi-word name (no edit
    needed before the second Enter). This is the end-to-end proof at the
    app layer that the "Dr. Smith" caveat is resolved.
    """
    import json as _json

    from scarecrow.diarizer import parse_speakers_note
    from scarecrow.session import Session

    # Prior matching session whose names live in speakers.json (the quote-safe
    # source), not a raw /sp note.
    prior_dir = tmp_path / "2026-01-14_10-00-00_itn260-week1"
    prior_dir.mkdir()
    (prior_dir / "speakers.json").write_text(
        _json.dumps(
            {
                "version": 1,
                "mappings": {"SPEAKER_00": "Dr. Smith", "SPEAKER_01": "Jane"},
            }
        ),
        encoding="utf-8",
    )

    real_session = Session(base_dir=tmp_path)
    real_session.rename("itn260-week2")

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._runtime_capture.update_resources(session=real_session)
        app._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        input_widget = app.query_one("#note-input", Input)

        # First Enter: bare /sp → recall prefills a quoted hint.
        input_widget.value = "/sp"
        app._submit_note()
        await pilot.pause()
        assert 'sys:"Dr. Smith"' in input_widget.value

        # Second Enter: commit the prefilled hint unchanged.
        app._submit_note()
        await pilot.pause()

    events = _read_jsonl(real_session.transcript_path)
    speaker_events = [e for e in events if e.get("tag") == "SPEAKERS"]
    assert len(speaker_events) == 1
    # The committed note text must parse back to the exact multi-word name.
    info = parse_speakers_note(speaker_events[0]["text"])
    assert set(info.sys_speakers) == {"Dr. Smith", "Jane"}
    assert info.mic_speakers == []


async def test_bare_sp_no_session_does_not_crash(tmp_path: Path) -> None:
    """Bare /sp with no active session must not raise — clears input gracefully."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._runtime_capture.update_resources(session=None)
        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "/sp"

        # Must not raise
        app._submit_note()
        await pilot.pause()

        assert input_widget.value == ""
