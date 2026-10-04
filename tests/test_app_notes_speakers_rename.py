"""
/speakers and /sp note persistence, /mn pending-name state, and the CR-7/INV-5 durable-
close-before-rename regression.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
from textual.widgets import Input

from scarecrow.app import AppState, ScarecrowApp
from tests.helpers import _app, _mock_recorder, _mock_transcriber, _read_jsonl, _sys_app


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

            original_wavs = {
                name: (original_dir / name).read_bytes()
                for name in ("audio.wav", "audio_sys.wav")
            }
            # Phase 2: finalize_rename() + compression.
            app.post_exit_cleanup()

    renamed_dir = completed.session_dir
    assert renamed_dir != original_dir, "finalize_rename() must have moved the dir"
    assert renamed_dir.exists()
    assert not original_dir.exists()

    # (2) Both channels have separate FLAC derivatives; original WAVs stay exact.
    derivatives = list((renamed_dir / "legacy_derivatives").glob("*/audio*.flac"))
    assert {p.name for p in derivatives} == {"audio.flac", "audio_sys.flac"}
    assert len(derivatives) == 2 and derivatives[0].parent != derivatives[1].parent
    assert all(
        (renamed_dir / name).read_bytes() == raw for name, raw in original_wavs.items()
    )
    for stray in (
        "audio.wav.partial",
        "audio_sys.wav.partial",
        "audio.wav.incomplete",
        "audio_sys.wav.incomplete",
    ):
        assert not (renamed_dir / stray).exists(), (
            f"stray artifact left behind: {stray}"
        )
