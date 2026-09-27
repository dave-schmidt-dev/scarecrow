"""
Optional Parakeet Transcriber import, WAV loading, the segment-result builder, the core
chunk-feed/VAD-poll replay loop, and fixed-window reference-transcript generation.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import numpy as np

from scarecrow.config import Config

from .audio_mocks import _real_soundfile
from .recorder_factories import _make_mic_recorder, _make_sys_capture
from .segment_types import CHUNK_SIZE, SegmentResult, format_duration, format_offset

# Optional Parakeet transcription
_transcriber_available = False
try:
    from scarecrow.transcriber import Transcriber

    _transcriber_available = True
except Exception:
    pass


# ---------------------------------------------------------------------------
# WAV loading
# ---------------------------------------------------------------------------


def load_wav(wav_path: Path, target_rate: int = 48000) -> tuple[np.ndarray, int]:
    """Load a WAV file as int16 mono, resampling to target_rate if needed.

    Returns (samples_int16, sample_rate).  Uses the real soundfile module
    reference captured at import time (before the mock was installed).
    """
    if _real_soundfile is None:
        sys.exit("soundfile is not installed. Run: uv sync")

    sf = _real_soundfile
    data, sr = sf.read(str(wav_path), dtype="float32", always_2d=True)

    # Downmix to mono
    mono = data.mean(axis=1) if data.shape[1] > 1 else data[:, 0]

    # Resample if needed
    if sr != target_rate:
        duration = len(mono) / sr
        new_length = int(duration * target_rate)
        old_times = np.linspace(0, duration, num=len(mono), endpoint=False)
        new_times = np.linspace(0, duration, num=new_length, endpoint=False)
        mono = np.interp(new_times, old_times, mono).astype(np.float32)
        sr = target_rate

    # Convert to int16 (matching real PortAudio output)
    samples_int16 = (mono * 32768.0).clip(-32768, 32767).astype(np.int16)
    return samples_int16, sr


# ---------------------------------------------------------------------------
# Core replay loop
# ---------------------------------------------------------------------------


def _build_segment(
    audio: np.ndarray,
    end_pos_s: float,
    cfg: Config,
    source: str,
    vad_only: bool,
    transcriber: Transcriber | None,
    segments: list[SegmentResult],
) -> None:
    """Build a SegmentResult from drained audio, print it, and append to segments.

    Shared by the in-loop VAD drain and the final trailing-audio drain —
    ``end_pos_s`` is the playback position (in the original file timeline)
    at which the drain occurred; the segment's offset is derived from it.
    """
    seg_duration_s = len(audio) / cfg.SAMPLE_RATE
    offset_s = end_pos_s - seg_duration_s

    text = ""
    if not vad_only and transcriber is not None:
        text = (
            transcriber.transcribe_batch(
                audio,
                batch_elapsed=int(offset_s),
                source=source,
                emit_callback=False,
            )
            or ""
        )

    word_count = len(text.split()) if text.strip() else 0

    seg: SegmentResult = {
        "offset_s": round(offset_s, 2),
        "duration_s": round(seg_duration_s, 2),
        "text": text,
        "words": word_count,
    }
    segments.append(seg)

    seg_idx = len(segments)
    offset_fmt = format_offset(offset_s)
    if vad_only:
        print(
            f"Segment {seg_idx} @ {offset_fmt} "
            f"({seg_duration_s:.1f}s audio): [VAD drain — no transcription]"
        )
    else:
        preview = text if text else "(empty)"
        print(
            f"Segment {seg_idx} @ {offset_fmt} "
            f'({seg_duration_s:.1f}s audio): "{preview}"'
        )


def replay(
    wav_path: Path,
    source: str,
    cfg: Config,
    vad_only: bool,
    min_buffer_override: float | None = None,
) -> list[SegmentResult]:
    """Feed WAV through the pipeline chunk by chunk.

    Returns a list of SegmentResult dicts, one per VAD drain.
    """
    # Determine VAD thresholds based on source
    if source == "sys":
        silence_threshold = cfg.SYS_VAD_SILENCE_THRESHOLD
        min_silence_ms = cfg.SYS_VAD_MIN_SILENCE_MS
        min_speech_ratio = cfg.SYS_VAD_MIN_SPEECH_RATIO
        min_buffer_seconds = cfg.SYS_VAD_MIN_BUFFER_SECONDS
    else:
        silence_threshold = cfg.VAD_SILENCE_THRESHOLD
        min_silence_ms = cfg.VAD_MIN_SILENCE_MS
        min_speech_ratio = cfg.VAD_MIN_SPEECH_RATIO
        min_buffer_seconds = 0.5
    if min_buffer_override is not None:
        min_buffer_seconds = min_buffer_override

    target_rate = cfg.RECORDING_SAMPLE_RATE
    samples, sr = load_wav(wav_path, target_rate=target_rate)
    total_seconds = len(samples) / sr

    print(f"Replay: {wav_path} ({format_duration(total_seconds)}, {sr}Hz, {'mono'})")
    print(
        f"Source: {source} | Threshold: {silence_threshold:.3f} | "
        f"Min silence: {min_silence_ms}ms"
    )
    print()

    # Build recorder / capture
    if source == "sys":
        # Detect channel count from the raw file (before downmix)
        try:
            info = _real_soundfile.info(str(wav_path))
            raw_channels = info.channels
        except Exception:
            raw_channels = 2
        recorder_obj = _make_sys_capture(cfg, sr, channels=raw_channels)
        drain_kwargs = dict(
            silence_threshold=silence_threshold,
            min_silence_ms=min_silence_ms,
            max_buffer_seconds=float(cfg.SYS_VAD_MAX_BUFFER_SECONDS),
            min_buffer_seconds=min_buffer_seconds,
        )
    else:
        recorder_obj = _make_mic_recorder(cfg)
        drain_kwargs = dict(
            silence_threshold=silence_threshold,
            min_silence_ms=min_silence_ms,
            max_buffer_seconds=float(cfg.VAD_MAX_BUFFER_SECONDS),
        )

    # Optional transcriber
    transcriber = None
    if not vad_only and _transcriber_available:
        print("Loading Parakeet model...", end=" ", flush=True)
        t0 = time.perf_counter()
        transcriber = Transcriber(cfg=cfg)
        transcriber.prepare()
        transcriber.preload_batch_model()
        print(f"ready ({time.perf_counter() - t0:.1f}s)\n")
    elif not vad_only and not _transcriber_available:
        print("Note: Parakeet not available — running VAD-only mode.\n")
        vad_only = True

    segments: list[SegmentResult] = []
    chunk_samples = CHUNK_SIZE

    # Replay loop — feed chunks, poll VAD after each
    sample_pos = 0
    feed_count = 0
    wall_start = time.monotonic()

    while sample_pos < len(samples):
        chunk = samples[sample_pos : sample_pos + chunk_samples]
        if len(chunk) == 0:
            break

        # Pad last chunk to expected size (PortAudio always delivers full frames)
        if len(chunk) < chunk_samples:
            chunk = np.pad(chunk, (0, chunk_samples - len(chunk)))

        # Reshape to (frames, channels) as PortAudio delivers
        indata = chunk.reshape(-1, 1)

        # Inject into the callback
        if source == "sys":
            recorder_obj._callback_inner(indata, None)
        else:
            recorder_obj._callback_inner(indata, chunk_samples, None, None)

        sample_pos += chunk_samples
        feed_count += 1

        # Current playback position in the virtual timeline
        playback_pos_s = sample_pos / sr

        # Poll VAD
        result = recorder_obj.drain_to_silence(**drain_kwargs)
        if result is not None:
            audio, chunk_energies = result
            if len(audio) == 0:
                continue

            # Speech-ratio gate (mic source only; sys has ratio=0.0 by default)
            if min_speech_ratio > 0.0 and chunk_energies:
                energy_floor = silence_threshold * 0.5
                speech_chunks = sum(1 for e in chunk_energies if e >= energy_floor)
                speech_ratio = speech_chunks / len(chunk_energies)
                if speech_ratio < min_speech_ratio:
                    continue

            _build_segment(
                audio, playback_pos_s, cfg, source, vad_only, transcriber, segments
            )

    # Final drain — pick up any trailing audio
    if source == "sys":
        final = recorder_obj.drain_buffer()
    else:
        final = recorder_obj.drain_buffer()

    if final is not None and len(final) > 0:
        _build_segment(
            final, total_seconds, cfg, source, vad_only, transcriber, segments
        )

    wall_elapsed = time.monotonic() - wall_start
    total_words = sum(s["words"] for s in segments)
    n = len(segments)
    avg_seg = sum(s["duration_s"] for s in segments) / n if n else 0.0

    print()
    print("Summary:")
    print(f"  Segments:     {n}")
    if not vad_only:
        print(f"  Total words:  {total_words}")
    print(f"  VAD drains:   {n}")
    print(f"  Avg segment:  {avg_seg:.1f}s")
    print(f"  Wall time:    {wall_elapsed:.1f}s")
    if not vad_only and total_seconds > 0:
        rtf = wall_elapsed / total_seconds
        print(f"  RTF:          {rtf:.3f}x")

    return segments


# ---------------------------------------------------------------------------
# Reference transcript generation / comparison
# ---------------------------------------------------------------------------

# 2-minute windows — safe under Parakeet's ~3.3 min pos_emb limit
REFERENCE_WINDOW_SECONDS = 120


def _reference_path(wav_path: Path) -> Path:
    return wav_path.with_suffix(".reference")


def generate_reference(wav_path: Path) -> None:
    """Transcribe an audio file in fixed 2-minute windows (no VAD).

    Produces a ground-truth transcript independent of VAD settings.
    The result is saved as {wav_path}.reference for later comparison.
    """
    if not _transcriber_available:
        sys.exit("Parakeet is required for --save-reference.")

    cfg = Config()
    # Load at 16kHz directly — Parakeet's native sample rate
    samples, sr = load_wav(wav_path, target_rate=cfg.SAMPLE_RATE)
    total_seconds = len(samples) / sr
    window_samples = int(REFERENCE_WINDOW_SECONDS * sr)

    print(f"Reference: {wav_path.name} ({format_duration(total_seconds)})")
    print(f"Window: {REFERENCE_WINDOW_SECONDS}s fixed slices (no VAD)")

    print("\nLoading Parakeet model...", end=" ", flush=True)
    t0 = time.perf_counter()
    transcriber = Transcriber(cfg=cfg)
    transcriber.prepare()
    transcriber.preload_batch_model()
    print(f"ready ({time.perf_counter() - t0:.1f}s)\n")

    segments: list[SegmentResult] = []
    sample_pos = 0
    wall_start = time.monotonic()

    while sample_pos < len(samples):
        chunk = samples[sample_pos : sample_pos + window_samples]
        if len(chunk) == 0:
            break

        offset_s = sample_pos / sr
        seg_duration_s = len(chunk) / sr

        # int16 → float32 normalized (matching recorder output format)
        audio_f32 = chunk.astype(np.float32) / 32768.0

        text = (
            transcriber.transcribe_batch(
                audio_f32,
                batch_elapsed=int(offset_s),
                source="sys",
                emit_callback=False,
            )
            or ""
        )

        word_count = len(text.split()) if text.strip() else 0
        seg: SegmentResult = {
            "offset_s": round(offset_s, 2),
            "duration_s": round(seg_duration_s, 2),
            "text": text,
            "words": word_count,
        }
        segments.append(seg)

        idx = len(segments)
        preview = text[:70] + "..." if len(text) > 70 else text
        print(
            f"  Window {idx} @ {format_offset(offset_s)}"
            f" ({seg_duration_s:.0f}s): {word_count}w"
            f"  {preview!r}"
        )

        sample_pos += window_samples

    wall_elapsed = time.monotonic() - wall_start
    total_words = sum(s["words"] for s in segments)
    full_text = " ".join(s["text"] for s in segments if s["text"])

    print(f"\n  Windows:     {len(segments)}")
    print(f"  Total words: {total_words}")
    print(f"  Wall time:   {wall_elapsed:.1f}s")
    if total_seconds > 0:
        print(f"  RTF:         {wall_elapsed / total_seconds:.3f}x")

    ref = {
        "wav_file": wav_path.name,
        "window_seconds": REFERENCE_WINDOW_SECONDS,
        "total_words": total_words,
        "full_text": full_text,
        "segments": segments,
    }
    out = _reference_path(wav_path)
    out.write_text(json.dumps(ref, indent=2))
    print(f"\n  Saved: {out}")
