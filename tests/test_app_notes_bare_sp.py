"""
Bare /sp speaker-recall prefill: matching and non-matching prior sessions, second-enter
commit, JSON round trip, no-session safety.
"""

from __future__ import annotations

from pathlib import Path

from textual.widgets import Input

from scarecrow.app import ScarecrowApp
from tests.helpers import _app, _read_jsonl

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
