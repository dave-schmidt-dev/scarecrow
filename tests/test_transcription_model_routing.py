"""Tests for transcription model routing in import, live batches, and gap fill."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from scarecrow import transcriber as transcriber_module
from scarecrow.audio_import_chunking import SAMPLE_RATE
from scarecrow.audio_import_errors import AudioImportCheckpointError
from scarecrow.audio_import_speech import ResidentSpeechTranscriber
from scarecrow.audio_import_transcription import (
    _processing_config,
    transcribe_audio_import,
)
from scarecrow.config import Config
from scarecrow.transcriber import Transcriber, TranscriberBindings
from scarecrow.transcription_models import (
    COHERE_ERROR_PREFIXES,
    COHERE_KEY,
    COHERE_MODEL_ID,
    COHERE_REVISION,
    PARAKEET_KEY,
    TranscriptionModelSnapshot,
    resolve_transcription_model,
    write_session_transcription_model,
)
from tests._transcription_model_helpers import speech_like_wave, write_pcm16_wav

client = transcriber_module.client


def test_import_processing_config_differs_and_rejects_cross_model_checkpoint(
    tmp_path: Path,
) -> None:
    cfg = Config()
    parakeet_snap = resolve_transcription_model(PARAKEET_KEY, cfg)
    cohere_snap = resolve_transcription_model(COHERE_KEY, cfg)
    rev_changed = TranscriptionModelSnapshot(
        key=COHERE_KEY,
        model=COHERE_MODEL_ID,
        revision="0" * 40,
    )
    assert _processing_config(cfg, parakeet_snap) != _processing_config(
        cfg, cohere_snap
    )
    assert _processing_config(cfg, cohere_snap) != _processing_config(cfg, rev_changed)

    stage = tmp_path / "import_stage"
    samples = speech_like_wave(2.4)
    write_pcm16_wav(stage / "audio_sys.wav", samples)
    audio_sha = hashlib.sha256((stage / "audio_sys.wav").read_bytes()).hexdigest()

    write_session_transcription_model(stage, parakeet_snap)
    transcribe_audio_import(
        stage,
        audio_sha,
        lambda: False,
        transcribe_chunk=lambda _a: "Parakeet chunk.",
        cfg=cfg,
    )

    # Swapping the session model invalidates the Parakeet checkpoint binding.
    write_session_transcription_model(stage, cohere_snap)
    with pytest.raises(AudioImportCheckpointError, match="binding_mismatch"):
        transcribe_audio_import(
            stage,
            audio_sha,
            lambda: False,
            transcribe_chunk=lambda _a: "Cohere chunk.",
            cfg=cfg,
        )


def test_import_returns_expected_word_spans_from_cohere_tokens(tmp_path: Path) -> None:
    cfg = Config()
    stage = tmp_path / "cohere_import"
    samples = np.concatenate(
        [np.zeros(round(0.4 * SAMPLE_RATE), dtype=np.float32), speech_like_wave(2.2)]
    )
    write_pcm16_wav(stage / "audio_sys.wav", samples)
    audio_sha = hashlib.sha256((stage / "audio_sys.wav").read_bytes()).hexdigest()

    cohere_snap = resolve_transcription_model(COHERE_KEY, cfg)
    write_session_transcription_model(stage, cohere_snap)
    calls: list[dict[str, object]] = []

    def fake_stt_pcm(_audio: np.ndarray, **kwargs: object) -> dict[str, object]:
        calls.append(kwargs)
        return {
            "text": "Quarterly budget approved.",
            "model": COHERE_MODEL_ID,
            "model_revision": COHERE_REVISION,
            "tokens": [
                {"start": 0.40, "end": 0.85, "text": " Quarterly"},
                {"start": 0.85, "end": 1.20, "text": " budget"},
                {"start": 1.25, "end": 1.80, "text": " approved."},
            ],
        }

    with patch.object(client, "stt_pcm", side_effect=fake_stt_pcm):
        speech = ResidentSpeechTranscriber(cfg, model_snapshot=cohere_snap)
        transcribe_audio_import(
            stage,
            audio_sha,
            lambda: False,
            transcribe_chunk=speech,
            cfg=cfg,
        )

    assert len(calls) == 1
    assert calls[0]["model"] == COHERE_MODEL_ID
    assert calls[0]["with_tokens"] is True

    entries = [
        json.loads(line)
        for line in (stage / "transcript.jsonl.incomplete").read_text().splitlines()
        if line.strip()
    ]
    utterances = [e for e in entries if e["type"] == "transcript"]
    assert len(utterances) == 1
    assert utterances[0]["text"] == "Quarterly budget approved."
    assert utterances[0]["words"] == [
        [0.4, 0.85, "Quarterly"],
        [0.85, 1.2, "budget"],
        [1.25, 1.8, "approved."],
    ]
    assert utterances[0]["import_audio_range"] == {
        "start_frame": round(0.4 * SAMPLE_RATE),
        "end_frame": round(1.8 * SAMPLE_RATE),
        "precision": "word_timed",
    }


@pytest.mark.parametrize(
    "bad_reply",
    [
        {
            "text": "wrong model",
            "model": Config.PARAKEET_MODEL,
            "model_revision": COHERE_REVISION,
        },
        {
            "text": "wrong revision",
            "model": COHERE_MODEL_ID,
            "model_revision": "f" * 40,
        },
        {
            "text": "missing revision",
            "model": COHERE_MODEL_ID,
        },
    ],
)
def test_response_model_or_revision_mismatch_is_rejected(
    bad_reply: dict[str, object],
) -> None:
    cohere_snap = resolve_transcription_model(COHERE_KEY)
    emitted: list[str] = []
    losses: list[str] = []
    transcriber = Transcriber(
        TranscriberBindings(
            on_batch_result=lambda text, _el: emitted.append(text),
            on_loss=lambda _src, bucket, _n: losses.append(bucket),
        ),
        cfg=Config(),
        model_snapshot=cohere_snap,
    )
    transcriber._model_manager = MagicMock()
    transcriber._ready = True

    with (
        patch.object(client, "stt_pcm", return_value=bad_reply),
        patch("scarecrow.transcriber.time.sleep"),
    ):
        result = transcriber.transcribe_batch(
            np.zeros(SAMPLE_RATE, dtype=np.float32), 10, max_retries=0
        )

    assert result is None
    assert emitted == []
    assert losses == ["worker_drops"]

    import_speech = ResidentSpeechTranscriber(Config(), model_snapshot=cohere_snap)
    with (
        patch.object(client, "stt_pcm", return_value=bad_reply),
        pytest.raises(client.WorkerError, match="mismatch"),
    ):
        import_speech(np.zeros(SAMPLE_RATE, dtype=np.float32))


@pytest.mark.parametrize("prefix", COHERE_ERROR_PREFIXES)
def test_cohere_error_codes_never_fallback_to_parakeet(prefix: str) -> None:
    cohere_snap = resolve_transcription_model(COHERE_KEY)
    losses: list[tuple[str, str, int]] = []
    emitted: list[str] = []
    transcriber = Transcriber(
        TranscriberBindings(
            on_batch_result=lambda text, _el: emitted.append(text),
            on_loss=lambda src, bucket, n: losses.append((src, bucket, n)),
        ),
        cfg=Config(),
        model_snapshot=cohere_snap,
    )
    transcriber._model_manager = MagicMock()
    transcriber._ready = True

    requested_models: list[str] = []

    def failing_cohere(_audio: np.ndarray, **kwargs: object) -> dict[str, object]:
        requested_models.append(str(kwargs["model"]))
        raise client.WorkerError(f"{prefix} cohere unavailable")

    with (
        patch.object(client, "stt_pcm", side_effect=failing_cohere),
        patch("scarecrow.transcriber.time.sleep"),
    ):
        out = transcriber.transcribe_batch(
            np.zeros(SAMPLE_RATE, dtype=np.float32),
            batch_elapsed=15,
            source="mic",
        )

    assert out is None
    assert emitted == []
    assert requested_models and all(m == COHERE_MODEL_ID for m in requested_models)
    assert Config.PARAKEET_MODEL not in requested_models
    assert losses == [("mic", "worker_drops", SAMPLE_RATE)]


def test_parakeet_import_config_is_unchanged_so_old_checkpoints_still_resume() -> None:
    cfg = Config()
    legacy = _processing_config(cfg)
    assert legacy == _processing_config(
        cfg, resolve_transcription_model(PARAKEET_KEY, cfg)
    )
    assert "model_revision" not in legacy
    assert legacy["model"] == cfg.PARAKEET_MODEL
