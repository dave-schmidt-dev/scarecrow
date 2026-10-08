"""Native SPEAKERS/NAME persistence and actual durable-close-before-rename proof."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from scarecrow.native_runtime import CommandName, RuntimeCommand
from scarecrow.pipeline import FinalizedArtifact, run_finalized_artifact_pipeline
from tests.helpers import _read_jsonl
from tests.native_pipeline_harness import (
    inject_mic_burst,
    inject_sys_burst,
    native_pipeline,
)


def _command(owner, name, **payload):
    return owner._runtime.dispatch(RuntimeCommand(name, name.value, payload))


async def test_speakers_command_writes_speakers_note(tmp_path: Path) -> None:
    async with native_pipeline(with_runtime=True, recordings_dir=tmp_path) as owner:
        assert _command(owner, CommandName.SPEAKER, text="mic:Dave sys:Mike,Justin").ok
        speaker_events = [
            e
            for e in _read_jsonl(owner.session.transcript_path)
            if e.get("tag") == "SPEAKERS"
        ]
        assert len(speaker_events) == 1
        assert "mic:Dave" in speaker_events[0]["text"]
        assert "sys:Mike,Justin" in speaker_events[0]["text"]
        assert speaker_events[0]["source"] == "native"


async def test_mn_command_sets_pending_name() -> None:
    """Native NAME projects pending state without moving live writer paths."""
    async with native_pipeline(with_runtime=True) as owner:
        session = owner.session
        original_dir = session.session_dir
        with (
            patch.object(
                session, "set_pending_name", wraps=session.set_pending_name
            ) as pending,
            patch.object(session, "rename", wraps=session.rename) as rename,
        ):
            assert _command(owner, CommandName.NAME, text="Standup with Team").ok
            pending.assert_called_once_with("Standup with Team")
            rename.assert_not_called()
        assert session._pending_name == "Standup with Team"
        assert session.session_dir == original_dir and original_dir.exists()
        assert not owner.audio_recorder.is_durably_closed
        assert owner.audio_recorder._writer_thread.is_alive()
        notes = [
            e for e in _read_jsonl(session.transcript_path) if e.get("tag") == "NAME"
        ]
        assert len(notes) == 1 and notes[0]["text"] == "Standup with Team"


async def test_mn_finalize_rename_moves_dir_only_after_durable_close() -> None:
    """Native Stop closes both actual archives before rename and FLAC derivatives."""
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        session, mic, system = owner.session, owner.audio_recorder, owner.sys_capture
        aec, batch = owner.aec_capture, owner._batch
        original_dir = session.session_dir
        assert original_dir.exists()
        inject_mic_burst(owner, amplitude=8000, loud_chunks=1, silent_chunks=0)
        inject_sys_burst(owner, amplitude=12000, loud_chunks=1, silent_chunks=0)
        assert _command(owner, CommandName.NAME, text="justin and tom").ok
        assert session.session_dir == original_dir and original_dir.exists()
        assert mic.is_durably_closed is False
        assert system.is_durably_closed is False
        rename, observations, original_wavs = session.finalize_rename, [], {}

        def after_durable_close():
            assert mic.is_durably_closed is True and system.is_durably_closed is True
            assert aec._terminal_outcome.ok and batch._impl._terminal_outcome.ok
            assert session._finalized and session._transcript_file is None
            assert session.session_dir == original_dir, (
                "dir must remain unrenamed until the actual native rename effect"
            )
            assert session.active_marker_path.exists()
            observations.append(session.session_dir)
            original_wavs.update(
                {
                    name: (original_dir / name).read_bytes()
                    for name in ("audio.wav", "audio_sys.wav")
                }
            )
            return rename()

        with patch.object(
            session, "finalize_rename", side_effect=after_durable_close
        ) as effect:
            assert _command(owner, CommandName.STOP).ok
            effect.assert_called_once_with()
        assert observations == [original_dir]
        renamed_dir = session.session_dir
        assert renamed_dir != original_dir, "finalize_rename must have moved the dir"
        assert renamed_dir.exists() and not original_dir.exists()
        assert renamed_dir.name.endswith("_justin-and-tom")
        assert session.active_marker_path.exists() and owner.post_processing_pending
        # Genuine downstream maintenance compression; skip_summary also skips
        # neural diarization. This does not fabricate a native processing receipt.
        result = run_finalized_artifact_pipeline(
            FinalizedArtifact(session, 1, True, True),
            progress_callback=lambda _message: None,
        )
        assert result.skipped
        owner.complete_postprocessing()
        derivatives = list((renamed_dir / "legacy_derivatives").glob("*/audio*.flac"))
        assert {p.name for p in derivatives} == {"audio.flac", "audio_sys.flac"}
        assert len(derivatives) == 2 and derivatives[0].parent != derivatives[1].parent
        assert all(
            (renamed_dir / name).read_bytes() == raw
            for name, raw in original_wavs.items()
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

    # Real filesystem relocation failure retains the native primary and marker.
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        session, mic, system = owner.session, owner.audio_recorder, owner.sys_capture
        original_dir = session.session_dir
        assert _command(owner, CommandName.NAME, text="failed rename").ok
        move, saved = Path.rename, {}
        primary = OSError("synthetic directory rename failure")

        def failed_move(path, target):
            if path == original_dir:
                assert mic.is_durably_closed and system.is_durably_closed
                saved.update(
                    {
                        name: (path / name).read_bytes()
                        for name in ("audio.wav", "audio_sys.wav")
                    }
                )
                raise primary
            return move(path, target)

        with patch.object(
            Path, "rename", side_effect=failed_move, autospec=True
        ) as effect:
            response = _command(owner, CommandName.STOP)
            error = owner._terminal_error
            assert not response.ok and isinstance(error, RuntimeError)
            assert str(primary) in str(error) and response.error == str(error)
            assert owner.resource_snapshot.state.value == "quarantined"
            assert session.session_dir == original_dir and original_dir.exists()
            assert (
                session.active_marker_path.exists()
                and not owner.post_processing_pending
            )
            assert set(saved) == {"audio.wav", "audio_sys.wav"}
            assert all(
                (original_dir / name).read_bytes() == raw for name, raw in saved.items()
            )
            with pytest.raises(RuntimeError) as replay:
                owner.stop()
            assert replay.value is error
            effect.assert_called_once()
