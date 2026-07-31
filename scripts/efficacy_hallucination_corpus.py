#!/usr/bin/env python3
"""Measure raw AEC hallucination propensity against the harvested corpus.

Mode (a): decodes the AEC hallucination-efficacy corpus (see
``.logs/aec-corpus/``, gitignored) at the LIVE pipeline's VAD-drain
granularity, not whole-clip. An earlier version of this script transcribed
each ~60s clip in one ``transcribe_pcm`` call and measured 0 hallucinations
-- that 0 was an artifact of averaging away the effect: Parakeet only
hallucinates filler tokens ("mm"/"mmhmm"/"mhm") on SHORT near-silence
windows, and a single 60s decode washes them out. Proven empirically:
decoding the far-only EXPECTED_SILENCE run in 1s windows yielded 53/62
non-empty windows full of filler tokens, while the whole-clip decode of the
same run yielded 0.

Each labeled clip is replayed through ``scripts/corpus_replay.py``'s
``CorpusReplayMic`` (Task C.3) -- a real ``scarecrow.audio_util.ChunkBuffer``
fed the clip's audio in the same 160-sample/10ms frames the live AEC capture
path appends -- so the buffers decoded here are drained at EXACTLY the
granularity ``scarecrow.batching.poll_drain``/``_soft_drain_mic`` would
produce, with no low-floor-streak gating (this measures the RAW,
UNGATED hallucination propensity, not what the gate lets through).

Every drained buffer is decoded via the resident speech daemon
(``speech_stack.client.stt_pcm``) -- the SAME STT route the live pipeline's
``BatchCoordinator``/mode-(b) uses (``scarecrow/transcriber.py``'s
``_transcribe_parakeet``), not the in-process
``speech_stack.stt.transcribe_pcm`` an earlier version of this script used.
A hallucination fragment = a non-empty daemon transcript on a drained
buffer of an EXPECTED_SILENCE clip.

This is an **opt-in, real-daemon-call script**, not part of the hermetic
test gate -- it mirrors the pattern in ``benchmarks/bench_librispeech.py``:
run it manually, on demand, against an approved corpus, with the speech
daemon already running. Importing this module does NOT touch the daemon or
the corpus; only ``main()`` does that, so Task C.2's schema-check unit test
can import the module hermetically.

Usage:
    .venv/bin/python scripts/efficacy_hallucination_corpus.py
    .venv/bin/python scripts/efficacy_hallucination_corpus.py \\
        --corpus-dir .logs/aec-corpus
    .venv/bin/python scripts/efficacy_hallucination_corpus.py --verbose
"""

from __future__ import annotations

import argparse
import json
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from corpus_replay import CorpusReplayMic

DEFAULT_CORPUS_DIR = Path(".logs/aec-corpus")
LABELS_FILENAME = "labels.json"

EXPECTED_SILENCE = "EXPECTED_SILENCE"
EXPECTED_SPEECH = "EXPECTED_SPEECH"

# Busy is non-retryable-but-transient backpressure (speech_stack.daemon.errors'
# docstring): retry a handful of times with a short delay before giving up on
# a single buffer, rather than failing the whole run over one busy tick.
_BUSY_MAX_RETRIES = 5
_BUSY_RETRY_DELAY_SECONDS = 0.5

# Bounded per-call decode timeout. A near-silence buffer normally decodes in
# ~0.4s; the daemon's default is 600s. Capping well below that ensures a
# genuinely wedged GPU worker aborts this run in seconds instead of hanging
# the shared daemon for ten minutes (observed 2026-07-31: a client
# disconnecting mid-inference wedged the worker to the 600s ceiling).
_STT_TIMEOUT_SECONDS = 60.0


class CorpusSchemaError(ValueError):
    """Raised when the corpus is too degenerate to produce a meaningful count."""


@dataclass
class BufferResult:
    """Decode outcome for a single drained buffer within a clip.

    Attributes:
        index: 0-based position of this buffer within the clip's drain
            sequence.
        duration_seconds: Buffer duration in seconds.
        text: Daemon transcript (may be empty).
        skipped: True if decoding this buffer was abandoned (daemon stayed
            Busy through every retry) -- ``text`` is empty and must NOT be
            counted as evidence of "no hallucination" for this buffer.
    """

    index: int
    duration_seconds: float
    text: str
    skipped: bool = False

    @property
    def non_empty(self) -> bool:
        return not self.skipped and len(self.text.strip()) > 0


@dataclass
class ClipResult:
    """Transcription outcome for a single corpus clip, at drain granularity.

    Attributes:
        filename: Corpus WAV filename (relative to the corpus dir).
        label: Ground-truth label, e.g. ``EXPECTED_SILENCE``.
        duration_seconds: Clip duration in seconds.
        buffers: Per-drained-buffer decode outcomes, in chronological order.
    """

    filename: str
    label: str
    duration_seconds: float
    buffers: list[BufferResult] = field(default_factory=list)

    @property
    def drained_buffer_count(self) -> int:
        return len(self.buffers)

    @property
    def skipped_buffer_count(self) -> int:
        return sum(1 for b in self.buffers if b.skipped)

    @property
    def non_empty_buffer_count(self) -> int:
        """Non-empty transcripts, regardless of label (informational)."""
        return sum(1 for b in self.buffers if b.non_empty)

    @property
    def hallucinated_buffers(self) -> list[BufferResult]:
        """Buffers counting as hallucination fragments.

        Only meaningful for EXPECTED_SILENCE clips -- a non-empty transcript
        on an EXPECTED_SPEECH clip is (presumably) real speech, not a
        hallucination.
        """
        if self.label != EXPECTED_SILENCE:
            return []
        return [b for b in self.buffers if b.non_empty]

    @property
    def hallucinated_buffer_count(self) -> int:
        return len(self.hallucinated_buffers)


def check_corpus_schema(labels: dict[str, str]) -> None:
    """Refuse to proceed against a degenerate corpus.

    Runs before any transcription. Operates on the already-resolved label
    mapping (i.e. after skipping files missing from ``labels.json`` or
    unreadable/zero-frame clips), since a corpus that degenerates only after
    those skips is just as unusable as one that started that way.

    Args:
        labels: Mapping of clip filename to ground-truth label
            (``EXPECTED_SILENCE`` or ``EXPECTED_SPEECH``) for clips that will
            actually be analyzed.

    Raises:
        CorpusSchemaError: If there are zero clips, or if every clip shares
            a single label (missing coverage of the other label).
    """
    if len(labels) == 0:
        raise CorpusSchemaError(
            "Corpus schema check failed: no labeled clips to analyze. "
            "Harvest a corpus (see Task A.5) before running the efficacy script."
        )

    distinct_labels = set(labels.values())
    if len(distinct_labels) < 2:
        (only_label,) = distinct_labels
        raise CorpusSchemaError(
            "Corpus schema check failed: all "
            f"{len(labels)} clip(s) share the single label {only_label!r}. "
            f"A meaningful hallucination count needs both {EXPECTED_SILENCE!r} "
            f"and {EXPECTED_SPEECH!r} clips represented."
        )


def _read_wav_float32(path: Path) -> tuple[np.ndarray, int]:
    """Read a 16-bit PCM WAV file as float32 samples in [-1, 1].

    Args:
        path: Path to a mono, 16-bit PCM WAV file.

    Returns:
        Tuple of (audio, sample_rate). ``audio`` is empty if the file has
        zero frames.
    """
    with wave.open(str(path), "rb") as wf:
        sample_rate = wf.getframerate()
        n_frames = wf.getnframes()
        raw = wf.readframes(n_frames)
    audio = np.frombuffer(raw, "<i2").astype(np.float32) / 32768.0
    return audio, sample_rate


def load_labeled_clips(corpus_dir: Path) -> dict[str, str]:
    """Resolve the corpus's label mapping to clips that are actually usable.

    Skips filenames present in ``labels.json`` but missing from disk, and
    clips that are unreadable or contain zero frames.

    Args:
        corpus_dir: Directory containing corpus WAV files and
            ``labels.json``.

    Returns:
        Mapping of usable clip filename to its ground-truth label.
    """
    labels_path = corpus_dir / LABELS_FILENAME
    with open(labels_path) as f:
        raw = json.load(f)
    all_labels: dict[str, str] = raw["labels"]

    resolved: dict[str, str] = {}
    for filename, label in all_labels.items():
        clip_path = corpus_dir / filename
        if not clip_path.exists():
            continue
        try:
            audio, _ = _read_wav_float32(clip_path)
        except Exception:
            continue
        if audio.size == 0:
            continue
        resolved[filename] = label
    return resolved


def _check_daemon_ready(cfg) -> None:
    """Fail fast with a clear message if the speech daemon is unreachable.

    A real (tiny) inference through ``stt_pcm``, mirroring
    ``scarecrow.transcriber.Transcriber.preload_batch_model`` -- a bare
    liveness probe would miss a broker that answers but has a broken model.

    Raises:
        SystemExit: the daemon is unreachable (``DaemonUnavailable``).
    """
    from speech_stack import client

    try:
        client.stt_pcm(
            np.zeros(cfg.SAMPLE_RATE, dtype=np.float32),
            sample_rate=cfg.SAMPLE_RATE,
            model=cfg.PARAKEET_MODEL,
        )
    except client.DaemonUnavailable as exc:
        print(
            f"ERROR: speech daemon is not available ({exc}). Mode (a) requires "
            "the resident daemon (see speech-stack's README / "
            "`make install-daemon`) -- it uses the exact same STT route the "
            "live pipeline uses, not an in-process model load."
        )
        raise SystemExit(1) from None


def _decode_buffer(audio: np.ndarray, cfg) -> tuple[str, bool]:
    """Decode one drained buffer via the daemon.

    Retries a handful of times on ``Busy`` (transient backpressure, not a
    transcription failure) before giving up on this one buffer. Any other
    daemon exception (``DaemonUnavailable`` mid-run, ``Timeout``,
    ``ConnectionLost``, ``WorkerError``, ``GpuAborted``/``GpuSegfault``,
    ``ProtocolMismatch``) aborts the whole run loudly -- a silently skipped
    buffer would understate the hallucination count mode (a) exists to
    measure.

    Returns:
        ``(text, skipped)`` -- ``skipped`` is True iff every Busy retry was
        exhausted; ``text`` is ``""`` in that case.
    """
    from speech_stack import client

    for attempt in range(_BUSY_MAX_RETRIES + 1):
        try:
            output = client.stt_pcm(
                audio,
                sample_rate=cfg.SAMPLE_RATE,
                model=cfg.PARAKEET_MODEL,
                timeout=_STT_TIMEOUT_SECONDS,
            )
            return (
                output.get("text", "") if isinstance(output, dict) else str(output)
            ), False
        except client.Busy:
            if attempt == _BUSY_MAX_RETRIES:
                print(
                    f"    WARNING: daemon busy after {_BUSY_MAX_RETRIES} "
                    "retries -- skipping this buffer"
                )
                return "", True
            time.sleep(_BUSY_RETRY_DELAY_SECONDS)
        except client.DaemonUnavailable as exc:
            print(f"ERROR: speech daemon became unavailable mid-run: {exc}")
            raise SystemExit(1) from None
        except Exception as exc:
            print(f"ERROR: daemon decode failed ({type(exc).__name__}: {exc})")
            raise SystemExit(1) from None
    # Unreachable -- the loop above always returns or raises.
    raise AssertionError("unreachable")


def main() -> None:
    """Parse args, validate the corpus, and run mode (a) raw-propensity analysis."""
    parser = argparse.ArgumentParser(
        description=(
            "Mode (a): raw AEC hallucination-propensity baseline against the "
            "harvested corpus, decoded at the live pipeline's VAD-drain "
            "granularity via the resident speech daemon. Opt-in, not part "
            "of the hermetic test gate."
        )
    )
    parser.add_argument(
        "--corpus-dir",
        type=Path,
        default=DEFAULT_CORPUS_DIR,
        help=f"Corpus directory (default: {DEFAULT_CORPUS_DIR})",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Print full (untruncated) transcript text per drained buffer",
    )
    args = parser.parse_args()

    corpus_dir: Path = args.corpus_dir
    labels_path = corpus_dir / LABELS_FILENAME
    if not labels_path.exists():
        print(f"ERROR: {labels_path} not found.")
        raise SystemExit(1)

    resolved_labels = load_labeled_clips(corpus_dir)

    try:
        check_corpus_schema(resolved_labels)
    except CorpusSchemaError as exc:
        print(f"ERROR: {exc}")
        raise SystemExit(1) from None

    from scarecrow.config import Config

    cfg = Config()

    print(f"Checking speech daemon readiness (model: {cfg.PARAKEET_MODEL})...")
    _check_daemon_ready(cfg)
    print("Daemon ready.\n")

    results: list[ClipResult] = []
    for filename in sorted(resolved_labels):
        label = resolved_labels[filename]
        clip_path = corpus_dir / filename
        audio, sample_rate = _read_wav_float32(clip_path)
        duration_seconds = len(audio) / sample_rate if sample_rate else 0.0

        print(f"{filename}: label={label} duration={duration_seconds:.2f}s")

        mic = CorpusReplayMic(clip_path, cfg=cfg)
        clip_result = ClipResult(
            filename=filename, label=label, duration_seconds=duration_seconds
        )
        for i, (buf_audio, _chunk_energies) in enumerate(mic.iter_drained_buffers()):
            buf_duration = len(buf_audio) / cfg.SAMPLE_RATE
            text, skipped = _decode_buffer(buf_audio, cfg)
            buf_result = BufferResult(
                index=i, duration_seconds=buf_duration, text=text, skipped=skipped
            )
            clip_result.buffers.append(buf_result)

            preview = (
                text
                if args.verbose
                else (text[:80] + ("..." if len(text) > 80 else ""))
            )
            status = (
                "SKIPPED"
                if skipped
                else (
                    "HALLUCINATION"
                    if buf_result.non_empty and label == EXPECTED_SILENCE
                    else "ok"
                )
            )
            print(
                f"  buf[{i}] dur={buf_duration:.2f}s non_empty={buf_result.non_empty} "
                f"status={status} text={preview!r}"
            )

        results.append(clip_result)
        skipped_suffix = (
            f", {clip_result.skipped_buffer_count} skipped"
            if clip_result.skipped_buffer_count
            else ""
        )
        print(
            f"  -> {clip_result.drained_buffer_count} drained buffers, "
            f"{clip_result.non_empty_buffer_count} non-empty, "
            f"{clip_result.hallucinated_buffer_count} hallucination fragments"
            f"{skipped_suffix}"
        )
        print()

    _print_report(results)


def _print_report(results: list[ClipResult]) -> None:
    """Print the final summary report: totals, per-clip drain/hallucination
    counts, and sample hallucination fragments.

    Args:
        results: Per-clip transcription outcomes.
    """
    total_clips = len(results)
    per_label_counts: dict[str, int] = {}
    for r in results:
        per_label_counts[r.label] = per_label_counts.get(r.label, 0) + 1

    total_drained_buffers = sum(r.drained_buffer_count for r in results)
    total_skipped_buffers = sum(r.skipped_buffer_count for r in results)
    all_hallucinated = [(r, b) for r in results for b in r.hallucinated_buffers]

    print("\n" + "=" * 70)
    print("Mode (a) raw-propensity report (VAD-drain granularity, daemon route)")
    print("=" * 70)
    print(f"Total clips analyzed: {total_clips}")
    for label in sorted(per_label_counts):
        print(f"  {label}: {per_label_counts[label]}")
    print(f"\nTotal drained buffers analyzed: {total_drained_buffers}")
    if total_skipped_buffers:
        print(f"Total buffers skipped (daemon busy): {total_skipped_buffers}")

    print("\nPer-clip breakdown:")
    for r in results:
        frac = (
            f"{r.hallucinated_buffer_count}/{r.drained_buffer_count}"
            if r.drained_buffer_count
            else "0/0"
        )
        print(
            f"  {r.filename} ({r.label}): {r.drained_buffer_count} drained buffers, "
            f"{r.non_empty_buffer_count} non-empty, "
            f"{frac} hallucination fragments"
        )

    print(f"\nHallucination-fragment count: {len(all_hallucinated)}")
    if all_hallucinated:
        print("Sample hallucination fragments:")
        for r, b in all_hallucinated[:20]:
            text_preview = b.text[:80]
            print(
                f"  - {r.filename} buf[{b.index}] "
                f"({b.duration_seconds:.2f}s): {text_preview!r}"
            )
    else:
        print(
            "(no EXPECTED_SILENCE clip produced a non-empty drained-buffer transcript)"
        )


if __name__ == "__main__":
    main()
