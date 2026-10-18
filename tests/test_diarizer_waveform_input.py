"""diarize_session feeds pyannote preloaded waveforms, never file paths.

Regression for DIARIZATION-TORCHCODEC: pyannote 4 decodes paths with
torchcodec, which fails to load against an incompatible system FFmpeg and
surfaces as ``NameError: name 'AudioDecoder' is not defined``. The fake
pipeline below runs pyannote's real ``Audio`` IO on whatever it receives, with
the torchcodec decoder forced to fail, so a path input fails this test on any
host. No model and no network are involved.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

import scarecrow.diarizer
from scarecrow.diarizer import diarize_session

_SAMPLE_RATE = 48_000
_MIC_SPEAKERS_EVENTS = [{"type": "note", "tag": "SPEAKERS", "text": "mic:Dave"}]


class _AudioIOPipeline:
    """Stand-in pipeline that decodes its input through pyannote's ``Audio``."""

    def __init__(self) -> None:
        self.inputs: list[object] = []

    def __call__(self, file, **kwargs):
        from pyannote.audio.core.io import Audio
        from pyannote.core import Annotation, Segment

        self.inputs.append(file)
        audio = Audio(sample_rate=16_000, mono="downmix")
        duration = Audio().get_duration(file)
        waveform, sample_rate = audio(file)
        excerpt, _ = audio.crop(file, Segment(0.0, 0.5))
        assert sample_rate == 16_000
        assert waveform.shape == (1, 16_000)
        assert excerpt.shape == (1, 8_000)

        annotation = Annotation()
        annotation[Segment(0.0, duration)] = "SPEAKER_00"

        class _Output:
            speaker_diarization = annotation
            speaker_embeddings = np.ones((1, 256), dtype=np.float32)

        return _Output()


def _broken_audio_decoder(*_args, **_kwargs):
    raise NameError("name 'AudioDecoder' is not defined")


def test_diarize_session_runs_without_torchcodec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pyannote.audio.core.io as pyannote_io

    monkeypatch.setattr(
        pyannote_io, "AudioDecoder", _broken_audio_decoder, raising=False
    )
    pipeline = _AudioIOPipeline()
    monkeypatch.setattr(
        scarecrow.diarizer, "_load_pipeline", lambda *_a, **_k: (pipeline, "cpu")
    )
    t = np.arange(_SAMPLE_RATE, dtype=np.float32) / _SAMPLE_RATE
    tone = 0.1 * np.sin(2 * np.pi * 220.0 * t)
    sf.write(tmp_path / "audio.flac", np.stack([tone, tone], axis=1), _SAMPLE_RATE)
    messages: list[str] = []

    result = diarize_session(
        tmp_path,
        n_segments=1,
        events=_MIC_SPEAKERS_EVENTS,
        sys_audio_enabled=False,
        progress_callback=messages.append,
    )

    assert result is True, messages
    (received,) = pipeline.inputs
    assert "audio" not in received  # pyannote adds "uri" in place
    assert received["sample_rate"] == _SAMPLE_RATE
    assert tuple(received["waveform"].shape) == (1, _SAMPLE_RATE)
    sidecar = json.loads((tmp_path / "diarization_mic.json").read_text())
    assert sidecar["segments"] == [{"start": 0.0, "end": 1.0, "speaker": "SPEAKER_00"}]
    embeddings = json.loads((tmp_path / "embeddings_mic.json").read_text())
    assert embeddings["labels"] == ["SPEAKER_00"]
