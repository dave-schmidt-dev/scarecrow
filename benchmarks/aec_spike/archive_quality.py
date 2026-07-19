#!/usr/bin/env python3
"""Archive-quality comparison tool -- VPIO AEC spike.

THROWAWAY SPIKE. Not part of the scarecrow production package: does not
modify `scarecrow/`, `pyproject.toml`, `uv.lock`, or `scripts/run_test_suite.sh`.
Full context: TASKS.md's active-plan pointer ->
~/Documents/Projects/.plans/scarecrow/signal-level-aec-2026-07-19-tasks.md
and the companion plan doc (signal-level-aec-2026-07-19.md).

Question this tool exists to answer, and ONLY this question: does enabling
VPIO (voice processing) degrade the near-end mic voice for **transcription**
and **speaker-diarization embeddings**, compared to an unprocessed capture?

Three subcommands:

  capture  -- record a short clip via the plain raw path (--vpio off, mirrors
              scarecrow/recorder.py's AudioRecorder exactly) or via the VPIO
              tap, channel 0 only (--vpio on). One capture per process run,
              fixed --duration.
  compare  -- transcribe both captures via scarecrow's real STT path and
              compute pyannote speaker embeddings for each, then print
              WER-or-counts and cosine similarity. CR-1: numbers only, NEVER
              transcript text.
  session  -- guided interactive A/B for a human reader: two ENTER-controlled
              rounds (VPIO off, then on) reading the same built-in passage
              (the Rainbow Passage -- no --reference-text file needed), then
              auto-runs `compare` against the two captures. Built on the same
              _capture_raw/_capture_vpio/_run_compare internals as `capture`/
              `compare` -- see _run_guided_round and _wait_for_enter_with_ticker.

Run contract:
    uv run --with pyobjc-framework-AVFoundation \\
        benchmarks/aec_spike/archive_quality.py <capture|compare|session> [args]

`--help` (top-level and per-subcommand) completes before any hardware/model
access -- see the deferred imports throughout this module. Building blocks
are reused -- not copy-pasted -- from vpio_capture_spike.py (Task 1.1) and
measure.py (Tasks 1.2/1.3), which are already verified on this machine; this
mirrors the "reuse, not clone" discipline both of those scripts already
follow (see measure.py's module docstring).

Footguns worth knowing before reading the code below:

  * VPIO-on and VPIO-off captures MUST be separate process runs, NEVER
    concurrent. Enabling VPIO processes the shared mic globally -- running
    both at once would make the "off" capture ALSO processed, destroying the
    whole point of the on/off comparison. `capture` only ever drives one
    path per invocation; there is no combined mode. `session` is the one
    exception, and it stays safe by construction: it runs the two rounds
    SEQUENTIALLY in one process (round 1 fully tears down -- including an
    explicit setVoiceProcessingEnabled_error_(False, ...), not just
    engine.stop() -- before round 2 ever calls _setup_vpio), never
    concurrently.
  * `session`'s stop signal is a bare ENTER keypress on the main thread while
    the audio callback/tap keeps running in the background -- pressing ENTER
    before any audio arrives yields a zero-frame WAV. _capture_raw/
    _capture_vpio detect this (EmptyCaptureError) and _run_guided_round
    deletes the empty file and re-prompts rather than handing compare a
    broken capture.
  * VPIO's post-enable tap format is 48kHz / 5-or-9 channels (machine- and
    session-dependent, see vpio_capture_spike.py's A-5 note) / non-
    interleaved float32. Channel 0 is used for the archive-quality capture
    (PM-9: "extra channels are duplicates" is a research assumption, not
    verified) -- the raw multi-channel tap data is sliced down to channel 0
    on a background thread, never inside the CoreAudio real-time callback.
  * CR-1 (hard safety rule): audio evidence is NEVER committed -- WAVs are
    written only under the gitignored evidence/ subdirectory (benchmarks/
    aec_spike/.gitignore covers `*.wav`, `*.flac`, `evidence/`). `compare`'s
    stdout is METRICS ONLY: WER, cosine similarity, and counts -- never
    transcribed text, never the --reference-text contents. If the pyannote
    embedding model cannot be loaded, that failure is caught and reported as
    `EMBEDDING_UNAVAILABLE: <reason>` rather than crashing the transcription
    half of the comparison.
"""

from __future__ import annotations

import argparse
import logging
import math
import queue
import re
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

# Reused harness building blocks (Task 1.1/1.2/1.3, verified on this
# machine). Importing -- not copy-pasting -- keeps capture config, VPIO
# setup, WAV-writing, and STT plumbing identical across all three scripts.
# Same directory, so this works whether run via `uv run .../archive_quality.py`
# or `python -m` from within aec_spike/ (mirrors measure.py's own note).
from measure import (
    DEFAULT_BLEED_CHUNK_S,
    _build_transcriber,
    _load_mono_16k,
    _WindowRms,
)
from vpio_capture_spike import (
    DEFAULT_EVIDENCE_DIR,
    RAW_CHANNELS,
    RAW_DTYPE,
    RAW_SAMPLE_RATE,
    RAW_SUBTYPE,
    VPIO_TAP_BUFFER_SIZE,
    WRITE_QUEUE_MAXSIZE,
    WRITER_JOIN_TIMEOUT_S,
    RmsAccumulator,
    StreamHealth,
    _make_raw_callback,
    _make_vpio_tap,
    _setup_vpio,
    _suppress,
    _wav_writer_thread,
)

if TYPE_CHECKING:
    import sounddevice as sd  # noqa: F401
    import soundfile as sf  # noqa: F401

    from scarecrow.transcriber import Transcriber

LOG = logging.getLogger("aec_archive_quality")

DEFAULT_CAPTURE_DURATION_S = 45.0

# Word-tokenizer for WER: lowercase, strip punctuation, keep internal
# apostrophes (e.g. "don't"). No external dependency (spec: inline WER only).
_WORD_RE = re.compile(r"[a-z0-9']+")

# The Rainbow Passage -- public domain (Fairbanks, 1960), NOT the owner's own
# speech/PHI. Used verbatim as the built-in WER reference for `session` so it
# never needs a --reference-text file; printed on screen for the owner to
# read aloud, which is fine under CR-1 (CR-1 only forbids printing the
# TRANSCRIBED result, never this fixed reference text).
RAINBOW_PASSAGE = (
    "When the sunlight strikes raindrops in the air, they act as a prism "
    "and form a rainbow. The rainbow is a division of white light into "
    "many beautiful colors. These take the shape of a long round arch, "
    "with its path high above, and its two ends apparently beyond the "
    "horizon. There is, according to legend, a boiling pot of gold at one "
    "end. People look, but no one ever finds it. When a man looks for "
    "something beyond his reach, his friends say he is looking for the "
    "pot of gold at the end of the rainbow."
)


class EmptyCaptureError(RuntimeError):
    """Raised when a capture produced zero audio frames.

    The interactive `session` subcommand's stop signal is a bare ENTER
    keypress -- pressing it before/instantly after starting yields nothing
    to write. Callers catch this and re-prompt rather than leaving a
    zero-frame WAV sitting in evidence/.
    """


def _validate_label(label: str) -> str | None:
    """Return an error message if *label* is unusable as a filename component, else None."""
    if not label or "/" in label or "\\" in label:
        return (
            f"--label must be a non-empty string with no path separators, got {label!r}"
        )
    return None


def _raw_format_str() -> str:
    return f"{RAW_SAMPLE_RATE}Hz/{RAW_CHANNELS}ch/{RAW_DTYPE}"


def _vpio_format_str(vpio_sr: int, vpio_ch: int) -> str:
    return f"{vpio_sr}Hz/1ch/FLOAT (from {vpio_ch}ch VPIO tap, channel 0 only)"


# ---------------------------------------------------------------------------
# RMS helper
# ---------------------------------------------------------------------------
def _rms_to_dbfs(rms: float) -> float:
    """Convert a linear (full-scale = 1.0) RMS value to dBFS.

    Returns -inf for a literal zero RMS (digital silence) rather than
    raising on log(0) -- printed as-is, still a valid number for the caller.
    """
    if rms <= 0.0:
        return float("-inf")
    return 20.0 * math.log10(rms)


# ---------------------------------------------------------------------------
# `capture` subcommand
# ---------------------------------------------------------------------------
def _capture_raw(
    wait_for_stop: Callable[[], None], out_path: Path
) -> tuple[float, float]:
    """Capture --vpio off: plain sounddevice.InputStream, 48k/1ch/int16.

    Mirrors vpio_capture_spike.py's raw stream config exactly (same as
    scarecrow/recorder.py's AudioRecorder) -- this IS the unprocessed
    reference capture the compare subcommand measures VPIO's processed
    capture against. Builds the InputStream inline (not via
    vpio_capture_spike._setup_raw_stream) the same way measure.py's
    cmd_ducking does, so a per-run resettable RMS accumulator (_WindowRms)
    can hook the same callback that already writes to disk.

    *wait_for_stop* decides how long to record: `cmd_capture` passes a fixed
    `time.sleep(duration)`; `cmd_session` passes an interactive "block until
    ENTER" helper. This is the shared capture body both subcommands call --
    only the stop signal differs (spec: factor the capture body into a
    helper both call, don't copy-paste).

    Returns (actual_elapsed_seconds, rms_dbfs).

    Raises:
        EmptyCaptureError: if zero frames were captured (e.g. an interactive
            stop fired before any audio arrived). The (empty) WAV is removed
            before raising so a retry doesn't leave stale evidence behind.
    """
    import sounddevice as sd

    write_queue: queue.Queue = queue.Queue(maxsize=WRITE_QUEUE_MAXSIZE)
    health = StreamHealth(name="raw")
    rms_acc = _WindowRms()

    base_cb = _make_raw_callback(write_queue, health)

    def cb(indata, frames, time_info, status) -> None:
        base_cb(indata, frames, time_info, status)
        rms_acc.accumulate(indata.reshape(-1))

    writer = threading.Thread(
        target=_wav_writer_thread,
        args=(write_queue, out_path, RAW_SAMPLE_RATE, RAW_CHANNELS, RAW_SUBTYPE, "raw"),
        name="archqual-raw-writer",
        daemon=True,
    )
    writer.start()

    stream = sd.InputStream(
        samplerate=RAW_SAMPLE_RATE,
        channels=RAW_CHANNELS,
        dtype=RAW_DTYPE,
        callback=cb,
    )
    LOG.info("raw capture started -> %s", out_path)
    t0 = time.monotonic()
    stream.start()
    try:
        wait_for_stop()
    finally:
        elapsed = time.monotonic() - t0
        with _suppress():
            stream.stop()
            stream.close()
        write_queue.put(None)
        writer.join(timeout=WRITER_JOIN_TIMEOUT_S)
        if writer.is_alive():
            LOG.error(
                "raw writer thread did not exit within %.1fs", WRITER_JOIN_TIMEOUT_S
            )

    rms = rms_acc.rms()
    if rms is None:
        out_path.unlink(missing_ok=True)
        raise EmptyCaptureError("raw capture produced zero audio frames")
    return elapsed, _rms_to_dbfs(rms)


def _capture_vpio(
    wait_for_stop: Callable[[], None], out_path: Path
) -> tuple[float, float, int, int]:
    """Capture --vpio on: _setup_vpio + tap, mono-ized to channel 0.

    Reuses _make_vpio_tap VERBATIM -- its CoreAudio floatChannelData pointer
    extraction (see that function's own footgun note about as_buffer(n)
    taking an element count, not a byte count) is already solved and
    verified there; this function does not touch that code path at all. A
    background drain thread (off the real-time CoreAudio tap thread) slices
    each (frames, n_channels) block down to channel 0 before handing it to
    the WAV writer -- see module docstring's channel-0 footgun.

    *wait_for_stop* -- see _capture_raw's docstring; same shared-body design.

    Returns (actual_elapsed_seconds, channel0_rms_dbfs, vpio_channel_count,
    vpio_sample_rate).

    Raises:
        EmptyCaptureError: if zero frames were captured on channel 0. The
            (empty) WAV is removed before raising.
    """
    engine, input_node, vpio_fmt, vpio_sr, vpio_ch = _setup_vpio(agc="on")

    tap_queue: queue.Queue = queue.Queue(maxsize=WRITE_QUEUE_MAXSIZE)
    mono_queue: queue.Queue = queue.Queue(maxsize=WRITE_QUEUE_MAXSIZE)
    health = StreamHealth(name="vpio")
    rms_acc = RmsAccumulator()

    tap = _make_vpio_tap(tap_queue, health, rms_acc)
    input_node.installTapOnBus_bufferSize_format_block_(
        0, VPIO_TAP_BUFFER_SIZE, vpio_fmt, tap
    )

    def _drain_channel0() -> None:
        """Slice each buffer to channel 0 only; forward to the WAV writer.

        Terminates on the None sentinel put into tap_queue during teardown
        below -- never guesses at "done" via a timeout, so no risk of
        dropping trailing audio during shutdown.
        """
        while True:
            item = tap_queue.get()
            if item is None:
                break
            mono_queue.put(np.ascontiguousarray(item[:, 0]))
        mono_queue.put(None)

    drain_thread = threading.Thread(
        target=_drain_channel0, name="archqual-vpio-drain", daemon=True
    )
    drain_thread.start()

    writer = threading.Thread(
        target=_wav_writer_thread,
        args=(mono_queue, out_path, vpio_sr, 1, "FLOAT", "vpio_mono"),
        name="archqual-vpio-writer",
        daemon=True,
    )
    writer.start()

    engine.prepare()
    ok, err = engine.startAndReturnError_(None)
    if not ok:
        with _suppress():
            input_node.removeTapOnBus_(0)
        tap_queue.put(None)
        drain_thread.join(timeout=WRITER_JOIN_TIMEOUT_S)
        writer.join(timeout=WRITER_JOIN_TIMEOUT_S)
        raise RuntimeError(f"engine.startAndReturnError_ failed: {err}")

    LOG.info(
        "VPIO capture started, tap format %dHz/%dch -> channel 0 only -> %s",
        vpio_sr,
        vpio_ch,
        out_path,
    )
    t0 = time.monotonic()
    try:
        wait_for_stop()
    finally:
        elapsed = time.monotonic() - t0
        with _suppress():
            input_node.removeTapOnBus_(0)
        with _suppress():
            engine.stop()
        # Explicit disable (not just engine.stop()) -- belt-and-suspenders:
        # `session` runs two rounds in ONE process, so leaving VPIO enabled
        # on the input node after round 2 would be a lingering global mic
        # side effect for anything else sharing the process/mic afterward.
        with _suppress():
            input_node.setVoiceProcessingEnabled_error_(False, None)
        tap_queue.put(None)  # unblocks _drain_channel0's get(); signals EOF
        drain_thread.join(timeout=WRITER_JOIN_TIMEOUT_S)
        writer.join(timeout=WRITER_JOIN_TIMEOUT_S)
        if writer.is_alive():
            LOG.error(
                "VPIO writer thread did not exit within %.1fs", WRITER_JOIN_TIMEOUT_S
            )

    rms_per_ch = rms_acc.rms_per_channel()
    if not rms_per_ch:
        out_path.unlink(missing_ok=True)
        raise EmptyCaptureError("VPIO capture produced zero audio frames")
    return elapsed, _rms_to_dbfs(rms_per_ch[0]), vpio_ch, vpio_sr


def cmd_capture(args: argparse.Namespace) -> int:
    label_err = _validate_label(args.label)
    if label_err:
        LOG.error(label_err)
        return 2

    args.evidence_dir.mkdir(parents=True, exist_ok=True)
    out_path = args.evidence_dir / f"archqual_{args.label}_{args.vpio}.wav"

    LOG.info("=== archive-quality capture ===")
    LOG.info(
        "vpio=%s duration=%.0fs label=%s evidence_dir=%s (gitignored -- CR-1)",
        args.vpio,
        args.duration,
        args.label,
        args.evidence_dir,
    )
    LOG.warning(
        "FOOTGUN reminder: this run captures ONLY vpio=%s. VPIO processes "
        "the shared mic globally -- run the other side as a SEPARATE "
        "process, never concurrently with this one.",
        args.vpio,
    )

    def wait_for_stop() -> None:
        time.sleep(args.duration)

    try:
        if args.vpio == "off":
            elapsed, rms_dbfs = _capture_raw(wait_for_stop, out_path)
            fmt = _raw_format_str()
        else:
            elapsed, rms_dbfs, vpio_ch, vpio_sr = _capture_vpio(wait_for_stop, out_path)
            fmt = _vpio_format_str(vpio_sr, vpio_ch)
    except EmptyCaptureError as exc:
        LOG.error("%s -- no evidence written", exc)
        return 1

    LOG.info("=== capture complete ===")
    LOG.info("duration=%.2fs format=%s rms_dbfs=%.2f", elapsed, fmt, rms_dbfs)
    LOG.info("evidence written: %s", out_path)
    return 0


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


# ---------------------------------------------------------------------------
# `session` subcommand -- guided interactive A/B, owner-driven start/stop
# ---------------------------------------------------------------------------
def _wait_for_enter_with_ticker() -> None:
    """Block until ENTER is pressed, printing a once-a-second elapsed ticker.

    This is `session`'s interactive stop signal, passed as the wait_for_stop
    callable to _capture_raw/_capture_vpio -- the audio capture is already
    running in its own callback/thread by the time this is called; this
    function only decides WHEN the capture functions should stop it. Any
    text typed before ENTER is discarded (input()'s return value is ignored)
    -- only the keypress itself matters.
    """
    stop_ticker = threading.Event()

    def _tick() -> None:
        n = 0
        while not stop_ticker.wait(timeout=1.0):
            n += 1
            print(f"  … {n}s", flush=True)

    ticker = threading.Thread(target=_tick, name="archqual-session-ticker", daemon=True)
    ticker.start()
    try:
        input()
    finally:
        stop_ticker.set()
        ticker.join(timeout=2.0)


def _run_guided_round(
    round_label: str,
    start_prompt: str,
    capture_fn: Callable[[Callable[[], None], Path], tuple],
    out_path: Path,
    fmt_fn: Callable[..., str],
) -> tuple:
    """Run one guided capture round: prompt -> record -> report, with retry on empty.

    *capture_fn* is `_capture_raw` or `_capture_vpio` (bound to nothing else --
    called as `capture_fn(_wait_for_enter_with_ticker, out_path)`); *fmt_fn*
    formats that capture_fn's trailing return values into a format string.
    Shared by both rounds so `session` doesn't duplicate the prompt/retry loop
    (spec: reuse the same capture + compare internals, don't copy-paste).

    Returns capture_fn's full return tuple (elapsed, rms_dbfs, ...) for the
    caller to log/inspect further if needed.
    """
    print(f"--- {round_label} ---")
    while True:
        input(start_prompt)
        print()
        print(">>> RECORDING -- READ THE PASSAGE NOW <<<")
        print("Press ENTER the moment you finish.")
        print()
        try:
            result = capture_fn(_wait_for_enter_with_ticker, out_path)
        except EmptyCaptureError:
            print(
                "No audio captured (ENTER pressed instantly?) -- let's try that again."
            )
            print()
            continue
        break

    elapsed, rms_dbfs, *rest = result
    print(f"Saved: {out_path}")
    print(f"duration={elapsed:.2f}s format={fmt_fn(*rest)} rms_dbfs={rms_dbfs:.2f}")
    print()
    return result


def cmd_session(args: argparse.Namespace) -> int:
    label_err = _validate_label(args.label)
    if label_err:
        LOG.error(label_err)
        return 2

    args.evidence_dir.mkdir(parents=True, exist_ok=True)
    off_path = args.evidence_dir / f"archqual_{args.label}_off.wav"
    on_path = args.evidence_dir / f"archqual_{args.label}_on.wav"

    print("=== Archive-quality guided session ===")
    print("Two rounds, SAME passage both times -- you control start/stop with ENTER.")
    print("Round 1: unprocessed baseline. Round 2: VPIO voice processing enabled.")
    print()
    print("Passage to read aloud (both rounds):")
    print()
    print(f"  {RAINBOW_PASSAGE}")
    print()

    _run_guided_round(
        "ROUND 1 of 2 -- VPIO OFF (baseline)",
        "Press ENTER when you're ready to read: ",
        _capture_raw,
        off_path,
        lambda: _raw_format_str(),
    )

    _run_guided_round(
        "ROUND 2 of 2 -- VPIO ON (processed)",
        "Press ENTER when ready -- this enables voice processing on the mic: ",
        _capture_vpio,
        on_path,
        lambda vpio_ch, vpio_sr: _vpio_format_str(vpio_sr, vpio_ch),
    )

    print("=== Running compare (embedded Rainbow Passage as reference) ===")
    return _run_compare(off_path, on_path, RAINBOW_PASSAGE, args.chunk_seconds)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Archive-quality comparison (VPIO AEC spike). Answers ONE "
            "question: does enabling VPIO degrade the near-end mic voice "
            "for transcription and speaker-diarization embeddings, vs an "
            "unprocessed capture? Throwaway spike tool -- see module "
            "docstring for footguns (esp. on/off must be separate runs)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true", help="DEBUG-level logging"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    capture = sub.add_parser(
        "capture",
        help=(
            "Record one clip: plain raw stream (--vpio off) or the "
            "VPIO-processed tap, channel 0 only (--vpio on)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    capture.add_argument(
        "--vpio",
        choices=("on", "off"),
        required=True,
        help=(
            "capture path: plain raw stream (off) or VPIO-processed tap, "
            "channel 0 (on). NEVER run on/off concurrently -- VPIO "
            "processes the shared mic globally; capture each side as a "
            "separate process run."
        ),
    )
    capture.add_argument(
        "--duration",
        type=float,
        default=DEFAULT_CAPTURE_DURATION_S,
        help=f"capture duration in seconds (default: {DEFAULT_CAPTURE_DURATION_S:g})",
    )
    capture.add_argument(
        "--label",
        required=True,
        help=(
            "evidence filename label -- written to evidence/archqual_<label>_<vpio>.wav"
        ),
    )
    capture.add_argument(
        "--evidence-dir",
        type=Path,
        default=DEFAULT_EVIDENCE_DIR,
        help=f"directory for captured WAVs (default: {DEFAULT_EVIDENCE_DIR}); "
        "gitignored -- never commit its contents (CR-1)",
    )
    capture.set_defaults(func=cmd_capture)

    compare = sub.add_parser(
        "compare",
        help=(
            "Transcribe + embed both captures; print WER-or-counts and "
            "cosine similarity (CR-1: numbers only, never transcript text)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    compare.add_argument(
        "--pristine",
        type=Path,
        required=True,
        help="unprocessed (--vpio off) capture WAV",
    )
    compare.add_argument(
        "--processed",
        type=Path,
        required=True,
        help="VPIO-processed (--vpio on) capture WAV",
    )
    compare.add_argument(
        "--reference-text",
        type=Path,
        default=None,
        help=(
            "ground-truth transcript file; enables per-capture Word Error "
            "Rate instead of word/line counts. Contents are never printed "
            "(CR-1) -- used only for in-memory WER math."
        ),
    )
    compare.add_argument(
        "--chunk-seconds",
        type=float,
        default=DEFAULT_BLEED_CHUNK_S,
        help="STT chunk width in seconds "
        f"(default: {DEFAULT_BLEED_CHUNK_S:g}, matches measure.py's bleed default)",
    )
    compare.set_defaults(func=cmd_compare)

    session = sub.add_parser(
        "session",
        help=(
            "Guided interactive A/B: two ENTER-controlled rounds (VPIO off "
            "then on) reading the same built-in passage, then auto-compare."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    session.add_argument(
        "--label",
        required=True,
        help=(
            "evidence filename label -- written to "
            "evidence/archqual_<label>_{off,on}.wav"
        ),
    )
    session.add_argument(
        "--evidence-dir",
        type=Path,
        default=DEFAULT_EVIDENCE_DIR,
        help=f"directory for captured WAVs (default: {DEFAULT_EVIDENCE_DIR}); "
        "gitignored -- never commit its contents (CR-1)",
    )
    session.add_argument(
        "--chunk-seconds",
        type=float,
        default=DEFAULT_BLEED_CHUNK_S,
        help="STT chunk width in seconds for the auto-compare step "
        f"(default: {DEFAULT_BLEED_CHUNK_S:g}, matches measure.py's bleed default)",
    )
    session.set_defaults(func=cmd_session)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    # --help exits inside parse_args(), before any hardware/model/daemon touch.
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )

    if getattr(args, "evidence_dir", None) is not None:
        args.evidence_dir = args.evidence_dir.expanduser()
    if getattr(args, "pristine", None) is not None:
        args.pristine = args.pristine.expanduser()
    if getattr(args, "processed", None) is not None:
        args.processed = args.processed.expanduser()
    if getattr(args, "reference_text", None) is not None:
        args.reference_text = args.reference_text.expanduser()

    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
