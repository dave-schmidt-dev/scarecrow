"""Resident speech-daemon adapter and import word-range validation."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping

import numpy as np

from scarecrow.audio_import_errors import AudioImportTranscriptionError
from scarecrow.config import Config
from scarecrow.transcriber import (
    STT_DEADLINE,
    STT_WARMUP_DEADLINE,
    Transcriber,
    client,
)
from scarecrow.transcript_words import (
    WordSpan,
    aggregate_words,
    normalize_words,
    split_transcription,
)
from scarecrow.transcription_models import (
    TranscriptionModelSnapshot,
    note_cohere_failure,
    resolve_transcription_model,
    validate_stt_response,
)

SAMPLE_RATE = 16_000
TranscribeChunk = Callable[[np.ndarray], object]


class ResidentSpeechTranscriber:
    """Call the local daemon directly, without capture retry or loss policy."""

    def __init__(
        self,
        cfg: Config,
        model_snapshot: TranscriptionModelSnapshot | None = None,
    ) -> None:
        self._cfg = cfg
        self._snapshot = model_snapshot or resolve_transcription_model(None, cfg)
        self._warmed = False

    def __call__(self, audio: np.ndarray) -> object:
        timeout = STT_DEADLINE if self._warmed else STT_WARMUP_DEADLINE
        try:
            response = client.stt_pcm(
                audio,
                sample_rate=SAMPLE_RATE,
                model=self._snapshot.model,
                timeout=timeout,
                with_tokens=True,
            )
        except client.WorkerError as exc:
            note_cohere_failure(exc)
            raise
        self._warmed = True
        if not isinstance(response, Mapping):
            raise AudioImportTranscriptionError("audio_import_invalid_daemon_response")
        validate_stt_response(
            response, self._snapshot, audio_seconds=len(audio) / SAMPLE_RATE
        )
        text = response.get("text")
        if not isinstance(text, str):
            raise AudioImportTranscriptionError("audio_import_invalid_daemon_text")
        if "tokens" not in response:
            return text
        words = normalize_words(aggregate_words(text, response.get("tokens")))
        return text, words


def split_chunk_result(
    result: object,
) -> tuple[str | None, tuple[WordSpan, ...] | None]:
    """Accept the worker's narrow test seam and existing result shapes."""
    return split_transcription(result)


def validated_word_spans(
    words: tuple[WordSpan, ...] | None,
    chunk_frames: int,
    *,
    text: str | None = None,
) -> tuple[WordSpan, ...] | None:
    """Keep reliable chunk-local words, rejecting invalid/out-of-chunk spans."""
    if not words:
        return None
    duration = chunk_frames / SAMPLE_RATE
    previous_start = -1.0
    for word in words:
        if (
            not math.isfinite(word.start)
            or not math.isfinite(word.end)
            or not word.text
            or word.start < 0.0
            or word.end <= word.start
            or word.end > duration
            or word.start < previous_start
        ):
            return None
        previous_start = word.start
    start = math.floor(words[0].start * SAMPLE_RATE)
    end = math.ceil(words[-1].end * SAMPLE_RATE)
    if start < 0 or end > chunk_frames or end <= start:
        return None
    if text is not None and " ".join(word.text for word in words) != " ".join(
        text.split()
    ):
        return None
    return words


def is_hallucination(text: str) -> bool:
    """Reuse Scarecrow's live repeated-token and low-signal text filter."""
    return Transcriber._is_hallucination(text)
