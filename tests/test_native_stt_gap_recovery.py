"""Startup adoption rules for saved speech-gap recovery."""

from __future__ import annotations

import json
import wave

from scarecrow.config import Config
from scarecrow.native_runtime import ScarecrowHeadlessCaptureOwner
from scarecrow.session import Session
from scarecrow.session_layout import STT_GAPS


def _closed_wav(path) -> None:
    with wave.open(str(path), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16_000)
        output.writeframes(b"\0\0" * 16)


def _mark_dead(session: Session) -> None:
    marker = json.loads(session.active_marker_path.read_text(encoding="utf-8"))
    marker.update({"pid": 2_000_000_000, "create_time": 1.0})
    session.active_marker_path.write_text(json.dumps(marker), encoding="utf-8")


def test_startup_recovers_dead_capture_with_saved_stt_gaps(tmp_path) -> None:
    recordings = tmp_path / "recordings"
    session = Session(base_dir=recordings)
    _closed_wav(session.audio_path)
    _closed_wav(session.audio_sys_path)
    STT_GAPS.at(session.session_dir).write_text("synthetic gap manifest")
    _mark_dead(session)
    owner = ScarecrowHeadlessCaptureOwner(cfg=Config(DEFAULT_RECORDINGS_DIR=recordings))

    assert owner.recover_postprocessing() == "resumable"
    assert owner.session.session_dir == session.session_dir
    assert owner.post_processing_pending and owner.postprocessing_resumable


def test_startup_leaves_live_capture_owner_untouched(tmp_path) -> None:
    recordings = tmp_path / "recordings"
    session = Session(base_dir=recordings)
    _closed_wav(session.audio_path)
    _closed_wav(session.audio_sys_path)
    STT_GAPS.at(session.session_dir).write_text("synthetic gap manifest")
    owner = ScarecrowHeadlessCaptureOwner(cfg=Config(DEFAULT_RECORDINGS_DIR=recordings))

    assert owner.recover_postprocessing() is None
    assert owner.session is None
