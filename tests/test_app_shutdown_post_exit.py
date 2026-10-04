"""
Shutdown-summary visibility on quit, the diarization phase inside post_exit_cleanup
(including quick-quit skip), and the INV-6/INV-5 regressions: genuine compression-
failure surfacing and the .active marker staying live for all of phase 2.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from scarecrow.app import ScarecrowApp

# ---------------------------------------------------------------------------
# Bug: shutdown metrics not visible — TUI exits too fast.
# Metrics must be saved to app._shutdown_summary for __main__.py to print.
# ---------------------------------------------------------------------------


async def test_shutdown_summary_saved_on_quit() -> None:
    """action_quit must save _shutdown_summary before exiting."""
    from scarecrow.app import ScarecrowApp

    async with ScarecrowApp().run_test() as pilot:
        app = pilot.app
        with patch.object(app, "_deferred_quit"):
            app.action_quit()
            await pilot.pause()
        assert hasattr(app, "_shutdown_summary")
        assert "Duration" in app._shutdown_summary
        assert "Words" in app._shutdown_summary


# ---------------------------------------------------------------------------
# Diarization phase in post_exit_cleanup
# ---------------------------------------------------------------------------


def test_post_exit_cleanup_calls_diarize_session(tmp_path: Path) -> None:
    """post_exit_cleanup must call diarize_session before summarization."""
    from scarecrow.config import Config
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)
    # Write a minimal transcript with a SPEAKERS note
    real_session.append_event(
        {"type": "note", "tag": "SPEAKERS", "elapsed": 0, "text": "mic:Dave sys:Mike"}
    )
    real_session.append_event(
        {"type": "transcript", "elapsed": 5, "text": "Hello", "source": "sys"}
    )

    cfg = Config(DEFAULT_RECORDINGS_DIR=tmp_path, OBSIDIAN_VAULT_DIR=None)
    app = ScarecrowApp(cfg=cfg)
    app._completed_session = real_session
    app._current_segment = 1
    app._skip_summary = False
    app._sys_audio_enabled = True

    diarize_calls = []

    with (
        patch(
            "scarecrow.diarizer.diarize_session",
            side_effect=lambda *_a, **kw: diarize_calls.append(True) or False,
        ),
        patch("scarecrow.summarizer.summarize_session_segments", return_value=None),
    ):
        app.post_exit_cleanup()

    assert len(diarize_calls) == 1


def test_post_exit_cleanup_skips_diarize_on_quick_quit(tmp_path: Path) -> None:
    """post_exit_cleanup must skip diarization when _skip_summary is True."""
    from scarecrow.config import Config
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)

    cfg = Config(DEFAULT_RECORDINGS_DIR=tmp_path, OBSIDIAN_VAULT_DIR=None)
    app = ScarecrowApp(cfg=cfg)
    app._completed_session = real_session
    app._current_segment = 1
    app._skip_summary = True
    app._sys_audio_enabled = True

    with patch("scarecrow.diarizer.diarize_session") as mock_diar:
        app.post_exit_cleanup()

    mock_diar.assert_not_called()


# ---------------------------------------------------------------------------
# INV-6: a genuine compression failure (None return, WAV still on disk) must
# print a terminal warning, not just log.exception silently.
# ---------------------------------------------------------------------------


def test_post_exit_cleanup_surfaces_audio_compression_failure(
    tmp_path: Path, capsys
) -> None:
    """post_exit_cleanup must print a ⚠ warning when compress_audio_segment
    returns None while the source WAV still exists on disk."""
    from scarecrow.config import Config
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)
    mic_wav = real_session.audio_path_for_segment(1)
    mic_wav.write_bytes(b"RIFF....WAVEfmt ")  # placeholder — presence is what matters

    cfg = Config(DEFAULT_RECORDINGS_DIR=tmp_path, OBSIDIAN_VAULT_DIR=None)
    app = ScarecrowApp(cfg=cfg)
    app._completed_session = real_session
    app._current_segment = 1
    app._skip_summary = True  # avoid diarize/summarize path
    app._sys_audio_enabled = False

    with patch.object(real_session, "compress_audio_segment", return_value=None):
        app.post_exit_cleanup()

    captured = capsys.readouterr()
    assert "⚠ Audio compression failed" in captured.out
    assert mic_wav.name in captured.out


# ---------------------------------------------------------------------------
# INV-5: the .active marker must stay live for the full duration of phase-2
# (compress/diarize/summarize) and only be released once post_exit_cleanup
# actually finishes — success or failure. Phase-1 finalize() must never
# release it (see tests/test_session.py and tests/test_cleanup.py for the
# session/script-level half of this gate).
# ---------------------------------------------------------------------------


def test_post_exit_cleanup_keeps_marker_live_during_phase2(tmp_path: Path) -> None:
    """The .active marker must still exist WHILE phase-2 is running, and be
    released only once post_exit_cleanup completes."""
    from scarecrow.config import Config
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)
    real_session.finalize()  # phase-1 / TUI shutdown already ran
    assert real_session.active_marker_path.exists(), (
        "marker must survive phase-1 finalize() going into phase-2"
    )

    marker_seen_during_pipeline = []

    def _fake_compress(root, _wav, progress):
        marker_seen_during_pipeline.append(real_session.active_marker_path.exists())
        return None

    cfg = Config(DEFAULT_RECORDINGS_DIR=tmp_path, OBSIDIAN_VAULT_DIR=None)
    app = ScarecrowApp(cfg=cfg)
    app._completed_session = real_session
    app._current_segment = 1
    app._skip_summary = True
    app._sys_audio_enabled = False

    with patch(
        "scarecrow.legacy_summary.pipeline.compress_legacy_audio",
        side_effect=_fake_compress,
    ):
        app.post_exit_cleanup()

    assert marker_seen_during_pipeline == [True], (
        "the .active marker must still be present while phase-2 (compress/"
        "diarize/summarize) is running (INV-5) — cleanup.py/report.py must not "
        "treat the session as reclaimable mid-processing"
    )
    assert not real_session.active_marker_path.exists(), (
        "marker must be released once post_exit_cleanup (phase-2) completes"
    )


def test_post_exit_cleanup_releases_marker_even_if_pipeline_raises(
    tmp_path: Path,
) -> None:
    """The .active marker must still be released if the phase-2 pipeline
    raises — no permanently-stuck marker on an error path."""
    from scarecrow.config import Config
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)
    real_session.finalize()

    cfg = Config(DEFAULT_RECORDINGS_DIR=tmp_path, OBSIDIAN_VAULT_DIR=None)
    app = ScarecrowApp(cfg=cfg)
    app._completed_session = real_session
    app._current_segment = 1
    app._skip_summary = True
    app._sys_audio_enabled = False

    with (
        patch(
            "scarecrow.pipeline.run_post_session_pipeline",
            side_effect=RuntimeError("boom"),
        ),
        pytest.raises(RuntimeError),
    ):
        app.post_exit_cleanup()

    assert not real_session.active_marker_path.exists(), (
        "marker must be released even when the phase-2 pipeline raises"
    )
