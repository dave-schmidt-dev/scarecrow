"""Sparse capture-layout recovery and registered never-produced WAV stubs."""

from __future__ import annotations

import json
import sys
import time
import wave
from pathlib import Path

from scarecrow.session import Session, durable_wav_capture_layout, resolve_audio_path
from scarecrow.session.audio_layout import sparse_capture_layout_warning
from scarecrow.source_sample_clock import ClockContext

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

import cleanup as cleanup_script  # noqa: E402


def _write_wav(path: Path, *, frames: int = 16) -> None:
    """Write a small real PCM WAV, including a zero-frame header when requested."""
    with wave.open(str(path), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16_000)
        output.writeframes(b"\0\0" * frames)


def _context(recording_id: str, stem: str, segment: int) -> ClockContext:
    source = "sys" if "_sys" in stem else "mic"
    return ClockContext(
        recording_id,
        1,
        source,
        str(segment),
        stem,
        stem,
        16_000,
        ("ch0",),
        "a" * 64,
        None,
        None,
        stem,
    )


def _failed_start(session: Session, stem: str, segment: int, *, opened: bool) -> None:
    registry = session.begin_archive_spans(session.session_dir.name)
    context = _context(session.session_dir.name, stem, segment)
    registry.register(context)
    registry.failed_start(context, opened=opened)
    session.drain_archive_spans(time.monotonic() + 2)


def _mark_not_live(session: Session) -> None:
    marker = json.loads(session.active_marker_path.read_text(encoding="utf-8"))
    marker.update({"pid": 2_000_000_000, "create_time": 1.0})
    session.active_marker_path.write_text(json.dumps(marker), encoding="utf-8")


def test_shorter_system_set_is_accepted_with_a_warning(tmp_path: Path) -> None:
    _write_wav(tmp_path / "audio.wav")
    _write_wav(tmp_path / "audio_seg2.wav")
    _write_wav(tmp_path / "audio_sys.wav")

    assert durable_wav_capture_layout(tmp_path) == (2, True)
    warning = sparse_capture_layout_warning(tmp_path)
    assert warning is not None
    assert "audio_sys_seg2.wav" in warning


def test_sys_hole_before_two_digit_segment_is_accepted_with_warning(
    tmp_path: Path,
) -> None:
    for segment in range(1, 12):
        _write_wav(
            tmp_path / ("audio.wav" if segment == 1 else f"audio_seg{segment}.wav")
        )
    for segment in (*range(1, 10), 11):
        name = "audio_sys.wav" if segment == 1 else f"audio_sys_seg{segment}.wav"
        _write_wav(tmp_path / name)

    assert durable_wav_capture_layout(tmp_path) == (11, True)
    warning = sparse_capture_layout_warning(tmp_path)
    assert warning is not None
    assert "audio_sys_seg10.wav" in warning


def test_system_start_failure_is_accepted_from_registry_evidence(
    tmp_path: Path,
) -> None:
    session = Session(base_dir=tmp_path)
    _write_wav(session.audio_path)
    _failed_start(session, "audio_sys", 1, opened=False)

    assert durable_wav_capture_layout(session.session_dir) == (1, False)


def test_mic_hole_covered_by_system_audio_is_accepted(tmp_path: Path) -> None:
    _write_wav(tmp_path / "audio.wav")
    _write_wav(tmp_path / "audio_sys.wav")
    _write_wav(tmp_path / "audio_sys_seg2.wav")

    assert durable_wav_capture_layout(tmp_path) == (2, True)


def test_durable_layout_accepts_mic_hole_before_two_digit_segment(
    tmp_path: Path,
) -> None:
    for segment in (*range(1, 10), 11):
        _write_wav(
            tmp_path / ("audio.wav" if segment == 1 else f"audio_seg{segment}.wav")
        )
    for segment in range(1, 12):
        _write_wav(
            tmp_path
            / ("audio_sys.wav" if segment == 1 else f"audio_sys_seg{segment}.wav")
        )

    assert durable_wav_capture_layout(tmp_path) == (11, True)


def test_durable_layout_accepts_system_hole_before_two_digit_segment(
    tmp_path: Path,
) -> None:
    for segment in range(1, 12):
        _write_wav(
            tmp_path / ("audio.wav" if segment == 1 else f"audio_seg{segment}.wav")
        )
    for segment in (*range(1, 10), 11):
        _write_wav(
            tmp_path
            / ("audio_sys.wav" if segment == 1 else f"audio_sys_seg{segment}.wav")
        )

    assert durable_wav_capture_layout(tmp_path) == (11, True)


def test_failed_system_reopen_stub_is_accepted_with_registry(tmp_path: Path) -> None:
    session = Session(base_dir=tmp_path)
    _write_wav(session.audio_path)
    _write_wav(session.audio_sys_path)
    _write_wav(session.session_dir / "audio_seg2.wav")
    _failed_start(session, "audio_sys_seg2", 2, opened=True)
    stub = session.session_dir / "audio_sys_seg2.wav"
    _write_wav(stub, frames=0)
    stub.with_name(stub.name + ".incomplete").touch()

    assert durable_wav_capture_layout(session.session_dir) == (2, True)


def test_registered_opened_missing_segment_is_refused(tmp_path: Path) -> None:
    session = Session(base_dir=tmp_path)
    _write_wav(session.audio_path)
    registry = session.begin_archive_spans(session.session_dir.name)
    context = _context(session.session_dir.name, "audio_sys_seg2", 2)
    registry.register(context)

    assert durable_wav_capture_layout(session.session_dir) is None


def test_gap_in_both_channels_is_refused_before_segment_ten(tmp_path: Path) -> None:
    for segment in range(1, 10):
        mic = "audio.wav" if segment == 1 else f"audio_seg{segment}.wav"
        system = "audio_sys.wav" if segment == 1 else f"audio_sys_seg{segment}.wav"
        _write_wav(tmp_path / mic)
        _write_wav(tmp_path / system)
    _write_wav(tmp_path / "audio_seg11.wav")
    _write_wav(tmp_path / "audio_sys_seg11.wav")

    assert durable_wav_capture_layout(tmp_path) is None


def test_garbage_capture_wav_is_refused(tmp_path: Path) -> None:
    (tmp_path / "audio.wav").write_bytes(b"not a wav")

    assert durable_wav_capture_layout(tmp_path) is None


def test_stub_system_wav_resolves_as_absent_and_is_not_system_audio(
    tmp_path: Path,
) -> None:
    session = Session(base_dir=tmp_path)
    _write_wav(session.audio_path)
    _failed_start(session, "audio_sys", 1, opened=True)
    _write_wav(session.audio_sys_path, frames=0)
    session.audio_sys_path.with_name("audio_sys.wav.incomplete").touch()

    assert resolve_audio_path(session.session_dir, "sys", 1) is None
    from scarecrow.__main__ import _detect_sys_audio

    assert _detect_sys_audio(session.session_dir, 1) is False
    assert durable_wav_capture_layout(session.session_dir) == (1, False)


def test_stub_marker_is_accepted_by_compaction_cleanup_and_legacy_reprocessing(
    tmp_path: Path,
) -> None:
    session = Session(base_dir=tmp_path)
    _write_wav(session.audio_path)
    _failed_start(session, "audio_sys", 1, opened=True)
    _write_wav(session.audio_sys_path, frames=0)
    session.audio_sys_path.with_name("audio_sys.wav.incomplete").touch()
    session.finalize()
    session.release_active_marker()

    from scarecrow.capture_executor.legacy_reprocessing import legacy_audio_layout
    from scarecrow.session.audio_compaction import (
        _session_eligibility,
        compact_recording,
    )

    assert _session_eligibility(session.session_dir) is None
    assert cleanup_script.cleanup_protection(session.session_dir, force=False) is None
    assert legacy_audio_layout(session.session_dir) == (1, False)
    result = compact_recording(session.session_dir)
    assert result.skipped["audio_sys"] == "never-produced stub"


def test_sparse_stale_capture_recovers_resumable_with_warning(
    tmp_path: Path, monkeypatch
) -> None:
    from scarecrow import config as config_module
    from scarecrow.native_runtime import ScarecrowHeadlessCaptureOwner

    recordings = tmp_path / "recordings"
    session = Session(base_dir=recordings)
    _write_wav(session.audio_path)
    _write_wav(session.audio_path_for_segment(2))
    _write_wav(session.audio_sys_path)
    _mark_not_live(session)
    monkeypatch.setattr(config_module.config, "DEFAULT_RECORDINGS_DIR", recordings)
    owner = ScarecrowHeadlessCaptureOwner()

    assert owner.recover_postprocessing(session.session_dir.name) == "resumable"
    assert owner.recovery_warning is not None
    assert "audio_sys_seg2.wav" in owner.recovery_warning


def test_sparse_layout_refusal_does_not_change_recording_bytes(
    tmp_path: Path, monkeypatch
) -> None:
    from scarecrow import config as config_module
    from scarecrow.native_runtime import ScarecrowHeadlessCaptureOwner

    recordings = tmp_path / "recordings"
    session = Session(base_dir=recordings)
    _write_wav(session.audio_path)
    _write_wav(session.audio_path_for_segment(3))
    _mark_not_live(session)
    before_marker = session.active_marker_path.read_bytes()
    before_transcript = session.transcript_path.read_bytes()
    before_audio = {
        path.name: path.read_bytes()
        for path in (session.audio_path, session.audio_path_for_segment(3))
    }
    monkeypatch.setattr(config_module.config, "DEFAULT_RECORDINGS_DIR", recordings)
    owner = ScarecrowHeadlessCaptureOwner()

    assert owner.recover_postprocessing(session.session_dir.name) == "protected"
    assert session.active_marker_path.read_bytes() == before_marker
    assert session.transcript_path.read_bytes() == before_transcript
    assert {
        path.name: path.read_bytes()
        for path in (session.audio_path, session.audio_path_for_segment(3))
    } == before_audio
