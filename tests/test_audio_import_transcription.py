"""Bounded, resumable transcription for imported audio files."""

from __future__ import annotations

import hashlib
import json

import numpy as np
import pytest
import soundfile as sf

from scarecrow.audio_import_chunking import MAX_CHUNK_FRAMES, SAMPLE_RATE
from scarecrow.audio_import_errors import (
    AudioImportCancelledError,
    AudioImportCheckpointError,
)
from scarecrow.audio_import_transcription import (
    CHECKPOINT_FILE,
    TRANSCRIPT_INCOMPLETE_FILE,
    transcribe_audio_import,
)
from scarecrow.config import Config


def _write_audio(stage, samples: np.ndarray) -> tuple[str, int]:
    stage.mkdir(parents=True, exist_ok=True)
    path = stage / "audio_sys.wav"
    sf.write(path, samples, SAMPLE_RATE, subtype="PCM_16", format="WAV")
    return hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_size


def _tone(seconds: float, amplitude: float = 0.08) -> np.ndarray:
    frames = round(seconds * SAMPLE_RATE)
    time = np.arange(frames, dtype=np.float64) / SAMPLE_RATE
    # Vary block energy so the production stationary-noise filter accepts it.
    envelope = np.choose(
        (np.arange(frames) // (SAMPLE_RATE // 10)) % 3, [0.45, 0.8, 1.0]
    )
    return (np.sin(2 * np.pi * 220 * time) * amplitude * envelope).astype(np.float32)


def _silence(seconds: float) -> np.ndarray:
    return np.zeros(round(seconds * SAMPLE_RATE), dtype=np.float32)


def _read_transcript(stage) -> list[dict[str, object]]:
    return [
        json.loads(line)
        for line in (stage / TRANSCRIPT_INCOMPLETE_FILE).read_text().splitlines()
    ]


def test_silence_writes_speaker_opt_in_without_inventing_speech(tmp_path):
    stage = tmp_path / "stage"
    audio_sha, audio_bytes = _write_audio(stage, _silence(4.0))
    calls = []

    def transcribe(_audio):
        calls.append(True)
        raise AssertionError("silence must not reach STT")

    result = transcribe_audio_import(
        stage, audio_sha, lambda: False, transcribe_chunk=transcribe, cfg=Config()
    )

    events = _read_transcript(stage)
    assert calls == []
    assert events == [{"type": "note", "tag": "SPEAKERS", "text": ""}]
    assert result.audio_bytes == audio_bytes
    assert result.transcript_entries == 1
    assert result.transcript_segments == 0
    assert result.segment_count == 1
    assert result.source_kind == "audio_file"


def test_pause_chunks_keep_file_offsets_and_word_ranges_chunk_relative(tmp_path):
    stage = tmp_path / "stage"
    samples = np.concatenate([_silence(0.4), _tone(2.4), _silence(1.3), _tone(2.4)])
    audio_sha, _ = _write_audio(stage, samples)
    chunk_lengths = []
    responses = iter(
        [
            (
                "Hello there.",
                [[0.4, 0.7, "Hello"], [0.8, 1.1, "there."]],
            ),
            (
                "Good morning.",
                [[1.55, 1.8, "Good"], [1.85, 2.2, "morning."]],
            ),
        ]
    )

    def transcribe(audio):
        chunk_lengths.append(len(audio))
        return next(responses)

    result = transcribe_audio_import(
        stage, audio_sha, lambda: False, transcribe_chunk=transcribe, cfg=Config()
    )
    events = _read_transcript(stage)
    utterances = [event for event in events if event["type"] == "transcript"]

    assert len(utterances) == 2
    assert chunk_lengths == [round(2.8 * SAMPLE_RATE), round(3.7 * SAMPLE_RATE)]
    assert utterances[0]["elapsed"] == 0.0
    assert utterances[1]["elapsed"] == pytest.approx(2.8)
    assert utterances[0]["words"] == [[0.4, 0.7, "Hello"], [0.8, 1.1, "there."]]
    assert utterances[1]["words"] == [
        [1.55, 1.8, "Good"],
        [1.85, 2.2, "morning."],
    ]
    assert utterances[0]["import_audio_range"] == {
        "start_frame": round(0.4 * SAMPLE_RATE),
        "end_frame": round(1.1 * SAMPLE_RATE),
        "precision": "word_timed",
    }
    assert utterances[1]["import_audio_range"] == {
        "start_frame": round(2.8 * SAMPLE_RATE) + round(1.55 * SAMPLE_RATE),
        "end_frame": round(2.8 * SAMPLE_RATE) + round(2.2 * SAMPLE_RATE),
        "precision": "word_timed",
    }
    assert result.transcript_segments == 2


def test_continuous_speech_uses_thirty_second_hard_bound(tmp_path):
    stage = tmp_path / "stage"
    audio_sha, _ = _write_audio(stage, _tone(31.2))
    chunk_lengths = []

    def transcribe(audio):
        chunk_lengths.append(len(audio))
        return "Continuous speech."

    transcribe_audio_import(
        stage, audio_sha, lambda: False, transcribe_chunk=transcribe, cfg=Config()
    )

    assert chunk_lengths == [MAX_CHUNK_FRAMES, round(1.2 * SAMPLE_RATE)]
    events = [
        event for event in _read_transcript(stage) if event["type"] == "transcript"
    ]
    assert [event["import_audio_range"]["precision"] for event in events] == [
        "stt_chunk",
        "stt_chunk",
    ]
    assert events[0]["import_audio_range"] == {
        "start_frame": 0,
        "end_frame": MAX_CHUNK_FRAMES,
        "precision": "stt_chunk",
    }


def test_checkpoint_reuses_durable_chunk_without_duplicate_transcription(tmp_path):
    stage = tmp_path / "stage"
    samples = np.concatenate([_tone(2.8), _silence(1.3)])
    audio_sha, _ = _write_audio(stage, samples)
    cancelled = False
    calls = []

    def cancel_after_chunk(phase, completed, _total):
        nonlocal cancelled
        if phase == "transcribing" and completed >= round(3.75 * SAMPLE_RATE):
            cancelled = True

    def transcribe(_audio):
        calls.append(True)
        return "A durable phrase."

    with pytest.raises(AudioImportCancelledError):
        transcribe_audio_import(
            stage,
            audio_sha,
            lambda: cancelled,
            cancel_after_chunk,
            transcribe_chunk=transcribe,
            cfg=Config(),
        )
    checkpoint = stage / CHECKPOINT_FILE
    assert len(checkpoint.read_text().splitlines()) == 2
    assert not (stage / TRANSCRIPT_INCOMPLETE_FILE).exists()

    def forbidden(_audio):
        raise AssertionError("durable chunk must be reused")

    result = transcribe_audio_import(
        stage, audio_sha, lambda: False, transcribe_chunk=forbidden, cfg=Config()
    )
    assert calls == [True]
    assert result.chunks_completed == 2
    assert result.transcript_segments == 1
    assert (
        len(
            [
                event
                for event in _read_transcript(stage)
                if event["type"] == "transcript"
            ]
        )
        == 1
    )


def test_checkpoint_rejects_changed_processing_configuration(tmp_path):
    stage = tmp_path / "stage"
    audio_sha, _ = _write_audio(stage, _tone(2.4))
    transcribe_audio_import(
        stage,
        audio_sha,
        lambda: False,
        transcribe_chunk=lambda _audio: "A phrase.",
        cfg=Config(),
    )
    changed = Config()
    changed.SYS_VAD_MIN_SILENCE_MS += 100

    with pytest.raises(AudioImportCheckpointError, match="binding_mismatch"):
        transcribe_audio_import(
            stage,
            audio_sha,
            lambda: False,
            transcribe_chunk=lambda _audio: "A phrase.",
            cfg=changed,
        )


def test_daemon_error_propagates_and_cancel_after_rpc_discards_result(tmp_path):
    stage = tmp_path / "stage-error"
    audio_sha, _ = _write_audio(stage, _tone(2.4))

    def broken(_audio):
        raise RuntimeError("resident daemon unavailable")

    with pytest.raises(RuntimeError, match="resident daemon unavailable"):
        transcribe_audio_import(
            stage, audio_sha, lambda: False, transcribe_chunk=broken, cfg=Config()
        )
    assert not (stage / TRANSCRIPT_INCOMPLETE_FILE).exists()
    assert len((stage / CHECKPOINT_FILE).read_text().splitlines()) == 1

    second_stage = tmp_path / "stage-cancel"
    second_sha, _ = _write_audio(second_stage, _tone(2.4))
    was_cancelled = False

    def finishes_after_cancel(_audio):
        nonlocal was_cancelled
        was_cancelled = True
        return "Too late."

    with pytest.raises(AudioImportCancelledError):
        transcribe_audio_import(
            second_stage,
            second_sha,
            lambda: was_cancelled,
            transcribe_chunk=finishes_after_cancel,
            cfg=Config(),
        )
    assert len((second_stage / CHECKPOINT_FILE).read_text().splitlines()) == 1
    assert not (second_stage / TRANSCRIPT_INCOMPLETE_FILE).exists()
