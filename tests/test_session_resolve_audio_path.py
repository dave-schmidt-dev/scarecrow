"""
resolve_audio_path canonical FLAC-preference resolver (INV-6) and session-
directory/recordings-root chmod 0o700 permissions.
"""

import stat
from pathlib import Path

import pytest

from scarecrow.session import (
    Session,
    resolve_audio_path,
)

# ---------------------------------------------------------------------------
# resolve_audio_path — canonical FLAC-preference resolver (INV-6)
# ---------------------------------------------------------------------------


def test_resolve_audio_path_prefers_flac(tmp_path: Path) -> None:
    """Returns the .flac when a complete .flac exists."""
    (tmp_path / "audio.flac").write_bytes(b"flac-data")
    (tmp_path / "audio.wav").write_bytes(b"wav-data")
    result = resolve_audio_path(tmp_path, "mic", 1)
    assert result == tmp_path / "audio.flac"


def test_resolve_audio_path_falls_back_to_wav(tmp_path: Path) -> None:
    """Returns the .wav when only a .wav exists."""
    (tmp_path / "audio.wav").write_bytes(b"wav-data")
    result = resolve_audio_path(tmp_path, "mic", 1)
    assert result == tmp_path / "audio.wav"


def test_resolve_audio_path_ignores_stray_tmp(tmp_path: Path) -> None:
    """Returns the .wav (not the in-progress .tmp) when both audio.wav and a
    stray audio.flac.tmp exist — the resolver must never mistake an
    in-progress compression artifact for a complete FLAC (INV-6).
    """
    (tmp_path / "audio.wav").write_bytes(b"wav-data")
    (tmp_path / "audio.flac.tmp").write_bytes(b"partial-flac-data")
    result = resolve_audio_path(tmp_path, "mic", 1)
    assert result == tmp_path / "audio.wav"


def test_resolve_audio_path_none_when_neither_exists(tmp_path: Path) -> None:
    """Returns None when neither .flac nor .wav exists."""
    assert resolve_audio_path(tmp_path, "mic", 1) is None


def test_resolve_audio_path_sys_channel_segment_names(tmp_path: Path) -> None:
    """Segment > 1 and channel='sys' resolve to the correctly-suffixed names."""
    (tmp_path / "audio_sys_seg3.wav").write_bytes(b"wav-data")
    result = resolve_audio_path(tmp_path, "sys", 3)
    assert result == tmp_path / "audio_sys_seg3.wav"

    (tmp_path / "audio_sys_seg3.flac").write_bytes(b"flac-data")
    result = resolve_audio_path(tmp_path, "sys", 3)
    assert result == tmp_path / "audio_sys_seg3.flac"


def test_resolve_audio_path_mic_segment_names(tmp_path: Path) -> None:
    """Segment > 1 for the mic channel resolves to audio_seg<N>.*."""
    (tmp_path / "audio_seg2.flac").write_bytes(b"flac-data")
    result = resolve_audio_path(tmp_path, "mic", 2)
    assert result == tmp_path / "audio_seg2.flac"


def test_resolve_audio_path_unknown_channel_raises(tmp_path: Path) -> None:
    """An unrecognized channel raises ValueError."""
    with pytest.raises(ValueError):
        resolve_audio_path(tmp_path, "bogus", 1)


def test_session_directory_is_chmod_0o700(tmp_path: Path) -> None:
    """A freshly created session directory must be restricted to 0o700.

    mkdir's default mode is subject to umask, which can leave the directory
    (holding raw audio + transcripts) group/world-readable. Session must
    chmod it explicitly after creation.
    """
    session = Session(base_dir=tmp_path)
    mode = stat.S_IMODE(session.session_dir.stat().st_mode)
    assert mode == 0o700
    session.finalize()


def test_recordings_root_is_chmod_0o700_on_session_creation(tmp_path: Path) -> None:
    """The recordings root (base_dir) is also restricted to 0o700.

    mkdir(parents=True) can implicitly create base_dir alongside the session
    directory; both must end up explicitly chmod'd, not left at whatever
    umask-derived mode mkdir happened to produce.
    """
    base_dir = tmp_path / "recordings-root"
    assert not base_dir.exists()
    session = Session(base_dir=base_dir)
    mode = stat.S_IMODE(base_dir.stat().st_mode)
    assert mode == 0o700
    session.finalize()


def test_explicit_legacy_layout_validates_real_wav_flac_and_segment_ten(tmp_path):
    import numpy as np
    import soundfile as sf

    from scarecrow.capture_executor.legacy_reprocessing import legacy_audio_layout

    for segment in range(1, 11):
        stem = "audio" if segment == 1 else f"audio_seg{segment}"
        sf.write(tmp_path / f"{stem}.flac", np.zeros(32), 16000, subtype="PCM_16")
        system = "audio_sys" if segment == 1 else f"audio_sys_seg{segment}"
        sf.write(tmp_path / f"{system}.wav", np.zeros((32, 2)), 16000, subtype="PCM_16")
    assert legacy_audio_layout(tmp_path) == (10, True)


@pytest.mark.parametrize("defect", ["symlink", "truncated", "partial", "missing"])
def test_explicit_legacy_layout_refuses_incomplete_inputs(tmp_path, defect):
    import numpy as np
    import soundfile as sf

    from scarecrow.capture_executor.legacy_reprocessing import legacy_audio_layout

    audio = tmp_path / "audio.wav"
    sf.write(audio, np.zeros(32), 16000, subtype="PCM_16")
    before = audio.read_bytes()
    if defect == "symlink":
        audio.rename(tmp_path / "original.wav")
        audio.symlink_to(tmp_path / "original.wav")
    elif defect == "truncated":
        audio.write_bytes(before[:-2])
    elif defect == "partial":
        (tmp_path / "audio.wav.partial").touch()
    elif defect == "missing":
        audio.rename(tmp_path / "audio_seg2.wav")
    with pytest.raises(ValueError):
        legacy_audio_layout(tmp_path)
