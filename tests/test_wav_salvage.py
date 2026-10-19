"""Recover salvages capture WAVs a killed writer left open (audit R13)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import soundfile as sf

from scarecrow.config import Config
from scarecrow.native_runtime import ScarecrowHeadlessCaptureOwner
from scarecrow.session import Session, durable_wav_capture_layout, wav_salvage
from scarecrow.session.wav_salvage import RECORD_NAME, salvage_interrupted_wavs

FRAMES = 1600 * 5

# The capture writer's exact libsndfile setup, killed before close() so the
# header keeps the sizes it was opened with.
_KILLED_WRITER = r"""
import os, sys
import numpy as np
import soundfile as sf
path, subtype = sys.argv[1], sys.argv[3]
channels, extra, frames = int(sys.argv[2]), int(sys.argv[4]), int(sys.argv[5])
with open(path + ".incomplete", "w") as marker:
    marker.write(f"pid={os.getpid()}\n")
sink = sf.SoundFile(
    path, mode="w", samplerate=16000, channels=channels, subtype=subtype
)
sink.write(np.full((frames, channels), 7, dtype="int16"))
sink.flush()
if extra:
    with open(path, "ab") as raw:
        raw.write(b"\x01" * extra)
os._exit(9)
"""


def _killed_wav(path: Path, *, channels: int = 1, extra: int = 0) -> None:
    subprocess.run(
        [
            sys.executable,
            "-c",
            _KILLED_WRITER,
            str(path),
            str(channels),
            Config().SUBTYPE,
            str(extra),
            str(FRAMES),
        ],
        check=False,
        timeout=60,
    )
    assert path.with_name(path.name + ".incomplete").exists()


def _stranded_session(recordings: Path, *, sys_extra: int = 0) -> Session:
    """A local capture whose worker died mid-recording: marker, open WAVs."""
    session = Session(base_dir=recordings)
    _killed_wav(session.audio_path)
    _killed_wav(session.audio_sys_path, channels=2, extra=sys_extra)
    marker = json.loads(session.active_marker_path.read_text(encoding="utf-8"))
    marker.update({"pid": 2_000_000_000, "create_time": 1.0})
    session.active_marker_path.write_text(json.dumps(marker), encoding="utf-8")
    return session


def _snapshot(directory: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(directory.iterdir()) if p.is_file()}


@pytest.fixture
def recordings(tmp_path, monkeypatch) -> Path:
    from scarecrow import config as config_module

    root = tmp_path / "recordings"
    monkeypatch.setattr(config_module.config, "DEFAULT_RECORDINGS_DIR", root)
    return root


def test_killed_writer_leaves_a_layout_recovery_refuses(recordings) -> None:
    session = _stranded_session(recordings)
    assert durable_wav_capture_layout(session.session_dir) is None


@pytest.mark.parametrize("sys_extra", [0, 3])
def test_recover_salvages_killed_writer_wavs_and_resumes(recordings, sys_extra) -> None:
    session = _stranded_session(recordings, sys_extra=sys_extra)
    owner = ScarecrowHeadlessCaptureOwner()

    assert owner.recover_postprocessing(session.session_dir.name) == "resumable"

    directory = session.session_dir
    checkpoint = json.loads((directory / ".native-pipeline.json").read_text())
    assert (checkpoint["n_segments"], checkpoint["sys_audio_enabled"]) == (1, True)
    assert durable_wav_capture_layout(directory) == (1, True)
    assert not list(directory.glob("*.incomplete"))
    for path, channels in ((session.audio_path, 1), (session.audio_sys_path, 2)):
        audio, rate = sf.read(path, dtype="int16", always_2d=True)
        assert (rate, audio.shape) == (16000, (FRAMES, channels))
        assert (audio == 7).all()
    record = json.loads((directory / RECORD_NAME).read_text())
    by_name = {item["name"]: item for item in record["files"]}
    assert by_name["audio_sys.wav"]["tail"] == ("01" * sys_extra)
    assert by_name["audio.wav"]["sentinel"] is not None


def test_salvage_refuses_and_leaves_bytes_when_data_is_not_last(recordings) -> None:
    session = _stranded_session(recordings)
    raw = bytearray(session.audio_path.read_bytes())
    data = raw.index(b"data")
    raw[data + 4 : data + 8] = (16).to_bytes(4, "little")
    session.audio_path.write_bytes(bytes(raw))
    before = _snapshot(session.session_dir)
    owner = ScarecrowHeadlessCaptureOwner()

    assert owner.recover_postprocessing(session.session_dir.name) == "protected"

    assert "manual recovery required" in (owner.recovery_warning or "")
    assert _snapshot(session.session_dir) == before


@pytest.mark.parametrize("damage", ["garbage", "partial", "record"])
def test_salvage_refuses_unknown_shapes_without_mutation(tmp_path, damage) -> None:
    session = _stranded_session(tmp_path)
    directory = session.session_dir
    if damage == "garbage":
        session.audio_path.write_bytes(b"RIFF\0\0\0\0WAVEjunk" + b"\0" * 64)
    elif damage == "partial":
        (directory / "audio_sys.wav.partial").touch()
    else:
        (directory / RECORD_NAME).write_text("{}")
    before = _snapshot(directory)

    assert salvage_interrupted_wavs(directory) is False

    assert _snapshot(directory) == before


def test_salvage_rolls_back_every_file_when_layout_still_fails(
    tmp_path, monkeypatch
) -> None:
    session = _stranded_session(tmp_path, sys_extra=3)
    directory = session.session_dir
    before = _snapshot(directory)
    monkeypatch.setattr(wav_salvage, "durable_wav_capture_layout", lambda _d: None)

    assert salvage_interrupted_wavs(directory) is False

    assert _snapshot(directory) == before


def test_live_capture_is_never_salvaged(recordings) -> None:
    session = Session(base_dir=recordings)
    _killed_wav(session.audio_path)
    before = _snapshot(session.session_dir)
    owner = ScarecrowHeadlessCaptureOwner()

    assert owner.recover_postprocessing(session.session_dir.name) == "protected"

    assert _snapshot(session.session_dir) == before
