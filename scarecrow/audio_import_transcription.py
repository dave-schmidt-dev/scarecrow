"""Transcribe a staged, canonical audio import with resumable chunk output.

The import supervisor owns staging, receipt creation, and publication.  This
module only reads ``audio_sys.wav``, records durable private chunk checkpoints,
and produces ``transcript.jsonl.incomplete`` for the supervisor to validate
and promote after this worker exits.
"""

from __future__ import annotations

import hashlib
import logging
import math
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import soundfile as sf

from scarecrow import config as _config_module
from scarecrow.atomic_io import atomic_write_bytes
from scarecrow.audio_import_audio import (
    hash_audio,
    validate_audio_config,
    validate_audio_stream,
    validate_sha256,
    validate_stage_directory,
    verify_audio_identity,
)
from scarecrow.audio_import_checkpoint import (
    CHECKPOINT_FILE,
    CHECKPOINT_SCHEMA_VERSION,
    AudioImportCheckpointError,
    CheckpointRow,
    append_checkpoint_row,
    canonical_digest,
    json_line,
    load_checkpoint,
    make_checkpoint_row,
    strict_int,
)
from scarecrow.audio_import_chunking import (
    MAX_CHUNK_FRAMES,
    MAX_CHUNK_SECONDS,
    READ_BLOCK_FRAMES,
    SAMPLE_RATE,
    AudioImportChunk,
    PauseAwareAudioChunker,
)
from scarecrow.audio_import_errors import (
    AudioImportCancelledError,
    AudioImportTranscriptionError,
)
from scarecrow.audio_import_receipt import (
    TRANSCRIPT_INCOMPLETE_FILENAME as TRANSCRIPT_INCOMPLETE_FILE,
)
from scarecrow.audio_import_speech import (
    STT_DEADLINE,
    STT_WARMUP_DEADLINE,
    ResidentSpeechTranscriber,
    TranscribeChunk,
    is_hallucination,
    split_chunk_result,
    validated_word_spans,
)
from scarecrow.batch_policy.policies import BatchGatePolicy
from scarecrow.config import Config
from scarecrow.transcript_words import normalize_words
from scarecrow.transcription_models import (
    TranscriptionModelSnapshot,
    load_session_transcription_model,
    resolve_transcription_model,
)

log = logging.getLogger(__name__)

AUDIO_FILE = "audio_sys.wav"
CHANNELS = 1
SUBTYPE = "PCM_16"
IMPORT_TRANSCRIPTION_VERSION = 1
MAX_TRANSCRIPT_BYTES = 256 * 1024 * 1024
MAX_TRANSCRIPT_LINE_BYTES = 256 * 1024
ProgressCallback = Callable[[str, int, int], None]
CancelPredicate = Callable[[], bool]


@dataclass(frozen=True, slots=True)
class AudioImportTranscriptionResult:
    """Validated hashes and counts for the staged import output.

    ``transcript_entries`` counts every JSONL line, including the one empty
    ``SPEAKERS`` note that opts the normal post-call pipeline into diarization.
    ``transcript_segments`` counts only speech transcript events.
    """

    audio_sha256: str
    audio_bytes: int
    audio_frames: int
    audio_sample_rate: int
    audio_channels: int
    audio_subtype: str
    transcript_sha256: str
    transcript_bytes: int
    transcript_entries: int
    transcript_segments: int
    chunks_completed: int
    chunk_config_digest: str
    segment_count: int = 1
    source_kind: str = "audio_file"


def transcribe_audio_import(
    stage_dir: Path | str,
    expected_audio_sha256: str,
    is_cancelled: CancelPredicate,
    progress_callback: ProgressCallback | None = None,
    *,
    transcribe_chunk: TranscribeChunk | None = None,
    cfg: Config | None = None,
    model_snapshot: TranscriptionModelSnapshot | None = None,
) -> AudioImportTranscriptionResult:
    """Transcribe a staged canonical WAV into a private incomplete transcript.

    Args:
        stage_dir: Private importer-owned stage containing ``audio_sys.wav``.
        expected_audio_sha256: Digest already pinned by the import supervisor.
        is_cancelled: Synchronous cancellation check owned by that supervisor.
        progress_callback: Receives ``(phase, completed, total)``. Hashing
            counts bytes; transcription counts audio frames.
        transcribe_chunk: Test seam for a local speech call. The default uses
            Scarecrow's resident speech daemon with bounded warm/steady limits.
        cfg: Optional production VAD/model configuration.

    Returns:
        The staged audio and transcript digests, sizes, counts, and stable
        chunk configuration digest. The supervisor owns receipt creation and
        atomic publication.

    Raises:
        AudioImportCancelledError: cancellation was observed; no final staged
            transcript is produced and any complete checkpoint rows remain
            available for a later retry.
        AudioImportTranscriptionError: staged input or checkpoint is invalid.
        Exception: resident speech daemon errors propagate without being
            converted to empty speech or silently retried.
    """
    if not callable(is_cancelled):
        raise TypeError("audio_import_cancel_predicate_required")
    expected_audio_sha256 = validate_sha256(expected_audio_sha256)
    stage = Path(stage_dir)
    validate_stage_directory(stage)
    _check_cancelled(is_cancelled)

    audio_path = stage / AUDIO_FILE
    audio_bytes, audio_sha256, file_identity = hash_audio(
        audio_path, is_cancelled, progress_callback
    )
    if audio_sha256 != expected_audio_sha256:
        raise AudioImportTranscriptionError("audio_import_audio_digest_mismatch")

    cfg = cfg or _config_module.config
    validate_audio_config(cfg)
    resolved_snapshot = model_snapshot or load_session_transcription_model(stage, cfg)
    processing_config = _processing_config(cfg, resolved_snapshot)
    config_digest = canonical_digest(processing_config)
    with sf.SoundFile(str(audio_path), mode="r") as audio:
        validate_audio_stream(audio)
        audio_frames = int(audio.frames)
        if audio_frames <= 0:
            raise AudioImportTranscriptionError("audio_import_audio_empty")
        expected_header = _checkpoint_header(
            audio_sha256, audio_bytes, audio_frames, config_digest, processing_config
        )
        checkpoint_path = stage / CHECKPOINT_FILE
        cache = load_checkpoint(
            checkpoint_path,
            expected_header,
            audio_frames,
            MAX_CHUNK_FRAMES,
            _validate_cached_event,
        )
        chunker = PauseAwareAudioChunker(cfg)
        transcriber = transcribe_chunk or ResidentSpeechTranscriber(
            cfg, resolved_snapshot
        )
        processed_frames = 0
        last_progress_frame = -SAMPLE_RATE
        chunk_index = 0

        def handle_chunk(chunk: AudioImportChunk) -> None:
            nonlocal chunk_index
            _check_cancelled(is_cancelled)
            if chunk_index in cache:
                cached = cache[chunk_index]
                if (cached.start_frame, cached.end_frame) != (
                    chunk.start_frame,
                    chunk.end_frame,
                ):
                    raise AudioImportCheckpointError(
                        "audio_import_checkpoint_boundary_mismatch"
                    )
                row = cached
            else:
                if chunk_index != len(cache):
                    raise AudioImportCheckpointError(
                        "audio_import_checkpoint_sequence_mismatch"
                    )
                row = _process_chunk(
                    chunk,
                    chunk_index,
                    cfg,
                    transcriber,
                    is_cancelled,
                    progress_callback,
                    audio_frames,
                )
                append_checkpoint_row(checkpoint_path, row)
                cache[chunk_index] = row
            chunk_index += 1

        while processed_frames < audio_frames:
            _check_cancelled(is_cancelled)
            pcm16 = audio.read(
                frames=min(READ_BLOCK_FRAMES, audio_frames - processed_frames),
                dtype="int16",
                always_2d=False,
            )
            if len(pcm16) == 0:
                break
            chunk_start = processed_frames
            processed_frames += len(pcm16)
            for chunk in chunker.append(chunk_start, pcm16):
                handle_chunk(chunk)
            if (
                progress_callback is not None
                and processed_frames - last_progress_frame >= SAMPLE_RATE
            ):
                progress_callback("transcribing", processed_frames, audio_frames)
                last_progress_frame = processed_frames

        if processed_frames != audio_frames:
            raise AudioImportTranscriptionError("audio_import_short_audio_read")
        for chunk in chunker.finish():
            handle_chunk(chunk)
        _check_cancelled(is_cancelled)

    verify_audio_identity(audio_path, file_identity)
    if chunk_index != len(cache):
        raise AudioImportCheckpointError("audio_import_checkpoint_orphaned_chunk")
    transcript_bytes, transcript_sha256, transcript_entries, transcript_segments = (
        _rebuild_incomplete_transcript(
            stage / TRANSCRIPT_INCOMPLETE_FILE,
            cache,
            is_cancelled,
        )
    )
    _check_cancelled(is_cancelled)
    if progress_callback is not None:
        progress_callback("finalizing", transcript_bytes, transcript_bytes)

    return AudioImportTranscriptionResult(
        audio_sha256=audio_sha256,
        audio_bytes=audio_bytes,
        audio_frames=audio_frames,
        audio_sample_rate=SAMPLE_RATE,
        audio_channels=CHANNELS,
        audio_subtype=SUBTYPE,
        transcript_sha256=transcript_sha256,
        transcript_bytes=transcript_bytes,
        transcript_entries=transcript_entries,
        transcript_segments=transcript_segments,
        chunks_completed=len(cache),
        chunk_config_digest=config_digest,
    )


def _process_chunk(
    chunk: AudioImportChunk,
    chunk_index: int,
    cfg: Config,
    transcribe_chunk: TranscribeChunk,
    is_cancelled: CancelPredicate,
    progress_callback: ProgressCallback | None,
    total_frames: int,
) -> CheckpointRow:
    policy = BatchGatePolicy()
    threshold = policy.system_threshold(chunk.energies, cfg)
    gate = policy.system_profile(chunk.energies, cfg, threshold=threshold, gain=1.0)
    if not gate.accepted:
        return make_checkpoint_row(
            chunk_index, chunk.start_frame, chunk.end_frame, "gate_rejected", None
        )

    _check_cancelled(is_cancelled)
    if progress_callback is not None:
        progress_callback("transcribing", chunk.start_frame, total_frames)
    audio_float = chunk.pcm.astype(np.float32) / 32768.0
    raw = transcribe_chunk(audio_float)
    # The resident daemon call cannot be interrupted; discard any late result.
    _check_cancelled(is_cancelled)
    text, words = split_chunk_result(raw)
    if not text or not text.strip() or is_hallucination(text):
        return make_checkpoint_row(
            chunk_index, chunk.start_frame, chunk.end_frame, "empty", None
        )

    valid_words = validated_word_spans(words, len(chunk.pcm), text=text)
    event: dict[str, object] = {
        "type": "transcript",
        "elapsed": chunk.start_frame / SAMPLE_RATE,
        "text": text,
        "source": "sys",
    }
    if valid_words is not None:
        event["words"] = [list(word) for word in valid_words]
        first = valid_words[0]
        last = valid_words[-1]
        start_frame = chunk.start_frame + math.floor(first.start * SAMPLE_RATE)
        end_frame = chunk.start_frame + math.ceil(last.end * SAMPLE_RATE)
        precision = "word_timed"
    else:
        start_frame, end_frame = chunk.start_frame, chunk.end_frame
        precision = "stt_chunk"
    event["import_audio_range"] = {
        "start_frame": max(chunk.start_frame, start_frame),
        "end_frame": min(chunk.end_frame, end_frame),
        "precision": precision,
    }
    return make_checkpoint_row(
        chunk_index, chunk.start_frame, chunk.end_frame, "transcript", event
    )


def _checkpoint_header(
    audio_sha256: str,
    audio_bytes: int,
    audio_frames: int,
    config_digest: str,
    processing_config: dict[str, object],
) -> dict[str, object]:
    return {
        "type": "header",
        "schema_version": CHECKPOINT_SCHEMA_VERSION,
        "audio_file": AUDIO_FILE,
        "audio_sha256": audio_sha256,
        "audio_bytes": audio_bytes,
        "audio_frames": audio_frames,
        "sample_rate": SAMPLE_RATE,
        "channels": CHANNELS,
        "subtype": SUBTYPE,
        "config_digest": config_digest,
        "processing_config": processing_config,
    }


def _validate_cached_event(
    event: dict[str, object], chunk_start: int, chunk_end: int
) -> None:
    if (
        event.get("type") != "transcript"
        or event.get("source") != "sys"
        or not isinstance(event.get("text"), str)
        or not event["text"].strip()
        or not isinstance(event.get("elapsed"), (int, float))
        or isinstance(event.get("elapsed"), bool)
        or not math.isfinite(float(event["elapsed"]))
        or abs(float(event["elapsed"]) - chunk_start / SAMPLE_RATE) > 1e-9
    ):
        raise AudioImportCheckpointError("audio_import_checkpoint_event_invalid")
    audio_range = event.get("import_audio_range")
    if not isinstance(audio_range, dict) or set(audio_range) != {
        "start_frame",
        "end_frame",
        "precision",
    }:
        raise AudioImportCheckpointError("audio_import_checkpoint_range_invalid")
    try:
        range_start = strict_int(audio_range["start_frame"], minimum=0)
        range_end = strict_int(audio_range["end_frame"], minimum=1)
    except (TypeError, ValueError) as exc:
        raise AudioImportCheckpointError(
            "audio_import_checkpoint_range_invalid"
        ) from exc
    precision = audio_range["precision"]
    if (
        not chunk_start <= range_start < range_end <= chunk_end
        or not isinstance(precision, str)
        or precision not in {"word_timed", "stt_chunk"}
    ):
        raise AudioImportCheckpointError("audio_import_checkpoint_range_invalid")
    words = normalize_words(event.get("words")) if "words" in event else None
    if precision == "stt_chunk":
        if range_start != chunk_start or range_end != chunk_end:
            raise AudioImportCheckpointError("audio_import_checkpoint_range_invalid")
    else:
        spans = validated_word_spans(words, chunk_end - chunk_start, text=event["text"])
        if spans is None:
            raise AudioImportCheckpointError("audio_import_checkpoint_words_invalid")
        expected = (
            chunk_start + math.floor(spans[0].start * SAMPLE_RATE),
            chunk_start + math.ceil(spans[-1].end * SAMPLE_RATE),
        )
        if (range_start, range_end) != expected:
            raise AudioImportCheckpointError("audio_import_checkpoint_range_invalid")


def _rebuild_incomplete_transcript(
    path: Path,
    rows: dict[int, CheckpointRow],
    is_cancelled: CancelPredicate,
) -> tuple[int, str, int, int]:
    events: list[dict[str, object]] = [{"type": "note", "tag": "SPEAKERS", "text": ""}]
    for index in sorted(rows):
        row = rows[index]
        if row.event is not None:
            events.append(row.event)

    output = bytearray()
    digest = hashlib.sha256()
    for event in events:
        _check_cancelled(is_cancelled)
        line = json_line(event)
        if len(line) > MAX_TRANSCRIPT_LINE_BYTES:
            raise AudioImportTranscriptionError(
                "audio_import_transcript_line_too_large"
            )
        if len(output) + len(line) > MAX_TRANSCRIPT_BYTES:
            raise AudioImportTranscriptionError("audio_import_transcript_too_large")
        output.extend(line)
        digest.update(line)
    _check_cancelled(is_cancelled)
    atomic_write_bytes(path, bytes(output), mode=0o600)
    transcript_segments = sum(
        1 for event in events if event.get("type") == "transcript"
    )
    return len(output), digest.hexdigest(), len(events), transcript_segments


def _processing_config(
    cfg: Config,
    model_snapshot: TranscriptionModelSnapshot | None = None,
) -> dict[str, object]:
    resolved = model_snapshot or resolve_transcription_model(None, cfg)
    config: dict[str, object] = {
        "version": IMPORT_TRANSCRIPTION_VERSION,
        "sample_rate": SAMPLE_RATE,
        "channels": CHANNELS,
        "subtype": SUBTYPE,
        "read_block_frames": READ_BLOCK_FRAMES,
        "max_chunk_seconds": MAX_CHUNK_SECONDS,
        "min_silence_ms": cfg.SYS_VAD_MIN_SILENCE_MS,
        "min_buffer_seconds": cfg.SYS_VAD_MIN_BUFFER_SECONDS,
        "silence_threshold": cfg.SYS_VAD_SILENCE_THRESHOLD,
        "max_threshold": cfg.SYS_VAD_MAX_THRESHOLD,
        "min_speech_ratio": cfg.SYS_VAD_MIN_SPEECH_RATIO,
        "max_stationary_energy": cfg.SYS_VAD_MAX_STATIONARY_ENERGY,
        "gate_absolute_silence_floor": BatchGatePolicy._SYS_ABSOLUTE_SILENCE_FLOOR,
        "gate_stationary_ratio": BatchGatePolicy._SYS_STATIONARY_RATIO,
        "gate_noise_multiplier": BatchGatePolicy._SYS_NOISE_MULTIPLIER,
        "model": resolved.model,
        "stt_warmup_timeout_seconds": STT_WARMUP_DEADLINE,
        "stt_timeout_seconds": STT_DEADLINE,
        "with_tokens": True,
        "word_range_version": 1,
        "speaker_opt_in_note": True,
    }
    # Only a pinned revision (Cohere) enters the digest, so a Parakeet import
    # checkpoint written before model selection existed stays resumable.
    if resolved.revision is not None:
        config["model_revision"] = resolved.revision
    return config


def _check_cancelled(is_cancelled: CancelPredicate) -> None:
    if is_cancelled():
        raise AudioImportCancelledError("audio_import_cancelled")
