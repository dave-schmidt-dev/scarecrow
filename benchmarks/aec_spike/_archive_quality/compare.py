"""
Pristine-vs-processed quality comparison: WER, transcription, diarization-embedding
cosine similarity, and the `compare` subcommand.
"""

from __future__ import annotations

import argparse
import math
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
from measure import (
    _build_transcriber,
    _load_mono_16k,
)

from .constants import _WORD_RE, LOG

if TYPE_CHECKING:
    from scarecrow.transcriber import Transcriber


# ---------------------------------------------------------------------------
# `compare` subcommand -- WER (inline Levenshtein, no dependency)
# ---------------------------------------------------------------------------
def _normalize_words(text: str) -> list[str]:
    """Lowercase + strip punctuation for WER comparison."""
    return _WORD_RE.findall(text.lower())


def _word_error_rate(reference: str, hypothesis: str) -> float:
    """Levenshtein (edit-distance) word error rate: edits / len(reference words).

    Standard WER definition (substitutions + deletions + insertions, divided
    by reference word count). Inlined rather than adding a dependency (spec:
    do NOT add a dependency). Case- and punctuation-insensitive (both sides
    run through _normalize_words). Lower is better; 0.0 = perfect match.
    """
    ref = _normalize_words(reference)
    hyp = _normalize_words(hypothesis)
    if not ref:
        # Degenerate reference: undefined WER. 0.0 if hyp is also empty
        # (nothing to compare, trivially "no errors"); otherwise every
        # hypothesis word is an insertion against zero reference words.
        return 0.0 if not hyp else float("inf")

    # Wagner-Fischer edit distance, single-row rolling DP.
    prev_row = list(range(len(hyp) + 1))
    for i in range(1, len(ref) + 1):
        cur_row = [i] + [0] * len(hyp)
        for j in range(1, len(hyp) + 1):
            cost = 0 if ref[i - 1] == hyp[j - 1] else 1
            cur_row[j] = min(
                prev_row[j] + 1,  # deletion
                cur_row[j - 1] + 1,  # insertion
                prev_row[j - 1] + cost,  # match/substitution
            )
        prev_row = cur_row
    return prev_row[len(hyp)] / len(ref)


# ---------------------------------------------------------------------------
# `compare` subcommand -- STT (reused plumbing; text stays in-memory only)
# ---------------------------------------------------------------------------
def _transcribe_wav(
    transcriber: Transcriber, wav_path: Path, chunk_seconds: float
) -> tuple[str, int, int, int]:
    """Load *wav_path* mono@16k and chunk-transcribe it.

    Returns (full_text, nonempty_chunks, total_chunks, error_count).

    CR-1: full_text is for IN-MEMORY WER/word-count math ONLY -- the caller
    must never print or log it. Same chunking shape as measure.py's
    _count_bleed_lines (reused: _load_mono_16k, transcriber.transcribe_batch,
    the chunk-window loop), extended to also keep the joined text because WER
    needs actual words, not just a non-empty-line count.
    """
    audio_16k, sr = _load_mono_16k(wav_path, channel=None)
    chunk_frames = max(1, int(chunk_seconds * sr))
    texts: list[str] = []
    nonempty = 0
    errors = 0
    total = 0
    for start in range(0, len(audio_16k), chunk_frames):
        chunk = audio_16k[start : start + chunk_frames]
        if len(chunk) == 0:
            continue
        total += 1
        elapsed = int(start / sr)
        text = transcriber.transcribe_batch(
            chunk, elapsed, source="mic", emit_callback=False
        )
        if text is None:
            errors += 1
            LOG.warning(
                "chunk @%ds: transcription failed after retries (daemon error)",
                elapsed,
            )
        elif text.strip():
            nonempty += 1
            texts.append(text.strip())
    return " ".join(texts), nonempty, total, errors


# ---------------------------------------------------------------------------
# `compare` subcommand -- speaker embedding (diarization-impact metric)
# ---------------------------------------------------------------------------
def _load_diarization_pipeline():
    """Load pyannote's diarization pipeline via scarecrow's own loader.

    Reuses scarecrow.diarizer._load_pipeline verbatim -- same model id,
    MPS-with-CPU-fallback device selection, and HF-token/offline handling
    scarecrow's production diarization path already uses (and has cached on
    this machine). Returns (pipeline, device_used).
    """
    from scarecrow.config import config as _cfg
    from scarecrow.diarizer import _load_pipeline

    return _load_pipeline(_cfg.DIARIZATION_MODEL, _cfg.DIARIZATION_DEVICE)


def _embed_wav(pipeline, wav_path: Path, tmp_dir: Path) -> np.ndarray | None:
    """Return a single 256-dim speaker-embedding vector for *wav_path*.

    There is no standalone "audio -> embedding" API in scarecrow (embeddings
    are a byproduct of diarization, consumed downstream by
    speaker_bootstrap.py's _get_centroid_embedding via on-disk sidecars).
    The cleanest reuse of the existing, tested path is scarecrow.diarizer's
    own _run_diarization with num_speakers=1 forced: that tells pyannote to
    treat the whole clip as one speaker and return exactly one centroid
    embedding -- precisely the "voice character of this clip" vector this
    tool needs. _prepare_mono_audio is reused defensively (our own `capture`
    output is always mono already, but this keeps `compare` safe against an
    arbitrary stereo WAV passed in by hand).

    Returns None if pyannote produced no embeddings for the clip (e.g. no
    speech detected at all -- expected/degenerate on a few seconds of
    near-silence).
    """
    from scarecrow.diarizer import _prepare_mono_audio, _run_diarization

    mono_path = _prepare_mono_audio(wav_path, tmp_dir)
    _segments, _labels, embeddings = _run_diarization(
        pipeline, mono_path, num_speakers=1
    )
    if embeddings is None or embeddings.shape[0] == 0:
        return None
    return embeddings[0]


def _cosine(a: np.ndarray, b: np.ndarray) -> float | None:
    """Cosine similarity between two raw (not pre-normalized) vectors.

    Returns None if either vector is zero-norm or non-finite (degenerate
    embedding) rather than raising or dividing by zero.
    """
    na = float(np.linalg.norm(a))
    nb = float(np.linalg.norm(b))
    if not math.isfinite(na) or not math.isfinite(nb) or na <= 0.0 or nb <= 0.0:
        return None
    return float(np.dot(a, b) / (na * nb))


def _run_compare(
    pristine: Path, processed: Path, reference_text: str | None, chunk_seconds: float
) -> int:
    """Shared compare body -- transcribe, WER-or-counts, embed, cosine, verdict.

    Used by both `cmd_compare` (reference_text from an optional --reference-text
    file, or None) and `cmd_session` (reference_text is always RAINBOW_PASSAGE,
    read from memory, never a file). Single pass, no early returns, so a
    verdict-hint line can always be printed at the end covering whichever of
    WER/cosine actually became available (spec: don't copy-paste between
    compare and session).
    """
    if not pristine.exists():
        LOG.error("pristine capture not found: %s", pristine)
        return 2
    if not processed.exists():
        LOG.error("processed capture not found: %s", processed)
        return 2

    LOG.info("=== archive-quality compare ===")
    LOG.info("pristine=%s", pristine)
    LOG.info("processed=%s", processed)

    # --- Transcription (CR-1: transcript text stays in-memory only) ---
    transcriber = _build_transcriber()

    pristine_text, pristine_nonempty, pristine_total, pristine_errors = _transcribe_wav(
        transcriber, pristine, chunk_seconds
    )
    processed_text, processed_nonempty, processed_total, processed_errors = (
        _transcribe_wav(transcriber, processed, chunk_seconds)
    )

    LOG.info("=== transcription ===")
    pristine_wer: float | None = None
    processed_wer: float | None = None
    if reference_text is not None:
        pristine_wer = _word_error_rate(reference_text, pristine_text)
        processed_wer = _word_error_rate(reference_text, processed_text)
        LOG.info(
            "pristine:  WER=%.4f nonempty_chunks=%d/%d errors=%d",
            pristine_wer,
            pristine_nonempty,
            pristine_total,
            pristine_errors,
        )
        LOG.info(
            "processed: WER=%.4f nonempty_chunks=%d/%d errors=%d",
            processed_wer,
            processed_nonempty,
            processed_total,
            processed_errors,
        )
    else:
        LOG.info(
            "pristine:  word_count=%d nonempty_chunks=%d/%d errors=%d",
            len(pristine_text.split()),
            pristine_nonempty,
            pristine_total,
            pristine_errors,
        )
        LOG.info(
            "processed: word_count=%d nonempty_chunks=%d/%d errors=%d",
            len(processed_text.split()),
            processed_nonempty,
            processed_total,
            processed_errors,
        )

    # --- Speaker embedding (diarization-impact metric) ---
    LOG.info("=== speaker embedding (diarization impact) ===")
    cosine: float | None = None
    unavailable_reason: str | None = None
    pipeline = None
    device_used: str | None = None
    try:
        pipeline, device_used = _load_diarization_pipeline()
    except Exception as exc:
        unavailable_reason = f"pipeline load failed ({type(exc).__name__}: {exc})"

    pristine_emb: np.ndarray | None = None
    processed_emb: np.ndarray | None = None
    if pipeline is not None:
        try:
            with tempfile.TemporaryDirectory(prefix="archqual_embed_") as tmp:
                tmp_path = Path(tmp)
                pristine_emb = _embed_wav(pipeline, pristine, tmp_path)
                processed_emb = _embed_wav(pipeline, processed, tmp_path)
        except Exception as exc:
            unavailable_reason = (
                f"embedding extraction failed ({type(exc).__name__}: {exc})"
            )
        finally:
            # Free the pipeline promptly (mirrors diarizer.diarize_session's
            # own teardown) -- only touch torch.mps if MPS was actually used;
            # importing torch.mps unconditionally can segfault on CPU-only.
            del pipeline
            if device_used == "mps":
                try:
                    import torch

                    if hasattr(torch.mps, "empty_cache"):
                        torch.mps.empty_cache()
                except Exception:
                    pass

        if unavailable_reason is None:
            if pristine_emb is None or processed_emb is None:
                which = [
                    tag
                    for tag, emb in (
                        ("pristine", pristine_emb),
                        ("processed", processed_emb),
                    )
                    if emb is None
                ]
                unavailable_reason = (
                    f"no speech detected in {' and '.join(which)} (pyannote "
                    "produced no embeddings for num_speakers=1)"
                )
            else:
                cosine = _cosine(pristine_emb, processed_emb)
                if cosine is None:
                    unavailable_reason = "zero-norm embedding (degenerate audio)"

    if unavailable_reason is not None:
        LOG.info("EMBEDDING_UNAVAILABLE: %s", unavailable_reason)
    else:
        LOG.info("pristine_vs_processed_cosine=%.4f", cosine)

        # --- Optional: compare against a stored voiceprint library ---
        try:
            from scarecrow.speaker_library import SpeakerLibrary

            lib_path = SpeakerLibrary.default_path()
            if lib_path.exists():
                library = SpeakerLibrary.load(lib_path)
                for tag, emb in (
                    ("pristine", pristine_emb),
                    ("processed", processed_emb),
                ):
                    matches = library.match(emb)
                    if matches:
                        # CR-1: score only -- never the matched speaker's name.
                        LOG.info(
                            "%s_library_best_match_cosine=%.4f", tag, matches[0].score
                        )
                    else:
                        LOG.info("%s_library_best_match_cosine=none (no matches)", tag)
            else:
                LOG.info(
                    "speaker library not found at %s -- skipping library match",
                    lib_path,
                )
        except Exception as exc:
            LOG.info("library match unavailable (%s: %s)", type(exc).__name__, exc)

    # --- Verdict hint: only meaningful once we have a reference WER and/or
    # a cosine number; skipped entirely (no line) if neither is available. ---
    verdict_parts = []
    if pristine_wer is not None and processed_wer is not None:
        delta_pp = (processed_wer - pristine_wer) * 100.0
        verdict_parts.append(
            f"processed WER {delta_pp:+.1f}pp vs baseline "
            f"(pristine={pristine_wer:.4f} processed={processed_wer:.4f})"
        )
    if cosine is not None:
        verdict_parts.append(f"embedding cosine {cosine:.4f}")
    if verdict_parts:
        LOG.info("verdict hint: %s", "; ".join(verdict_parts))

    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    reference_text: str | None = None
    if args.reference_text is not None:
        if not args.reference_text.exists():
            LOG.error("--reference-text not found: %s", args.reference_text)
            return 2
        reference_text = args.reference_text.read_text(encoding="utf-8")

    return _run_compare(
        args.pristine, args.processed, reference_text, args.chunk_seconds
    )
