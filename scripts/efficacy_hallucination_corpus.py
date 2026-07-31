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

Mode (b) (Tasks C.4/C.5): replays the same corpus through the REAL
VAD-gated batching pipeline instead of the raw drain granularity mode (a)
measures -- ``scarecrow.batching.BatchCoordinator.poll_drain`` ->
``_soft_drain_mic``, unmodified -- and counts how many mic submissions
survive BOTH the speech-ratio gate and the ``VAD_LOW_FLOOR_STREAK``
consecutive-low-floor-drain gate (see ``VAD_LOW_FLOOR_STREAK`` in
``scarecrow/config.py``). Mode (a)'s per-drained-buffer count is an upper
bound on what mode (b) can ever submit -- the gate can only ever merge or
drop drained buffers, never invent new ones -- so mode (b)'s count is
expected to be <= mode (a)'s.

Mechanism, per run (one run == one ``VAD_LOW_FLOOR_STREAK`` value ``S``):
    1. Set ``SCARECROW_VAD_LOW_FLOOR_STREAK=S`` in ``os.environ``, then
       construct a FRESH ``scarecrow.config.Config()`` and assert it
       resolved ``VAD_LOW_FLOOR_STREAK == S`` (see
       ``_resolve_fresh_config_for_streak`` -- the PM-6 "two runs actually
       resolved different values" check).
    2. Per corpus clip, build a FRESH, fully headless
       ``scarecrow.batching.BatchCoordinator`` (see
       ``_build_gated_coordinator``) -- construction mirrors
       ``tests/test_batching.py``'s ``_bindings()``/``FakeTranscriber``
       approach, simplified for this script's needs. ``coordinator.submit``
       is REPLACED (not wrapped) with a synchronous, thread-free capture
       function, so every "mic" submission's audio lands in a plain list
       instead of going through the real ``ThreadPoolExecutor``/daemon
       path -- this makes the whole replay deterministic and avoids the
       Metal single-thread constraint ``_ensure_executor`` documents. A
       fresh coordinator per clip (not reused across the corpus) is
       deliberate: corpus clips are independent recording sessions, and
       sharing one coordinator's low-floor-streak accumulator /
       batch-window-start across clip boundaries would glue unrelated
       clips' trailing/leading audio together.
    3. Drive a ``corpus_replay.CorpusReplayMic`` at the live poll cadence --
       ``feed_next_interval()`` then ``coordinator.poll_drain(mic, None,
       elapsed)``, exactly the loop ``scarecrow.app.ScarecrowApp``'s VAD
       poll timer runs -- until the clip is exhausted, then flush whatever
       never reached a silence boundary (see ``_replay_clip_through_gate``
       for why this can't just call ``BatchCoordinator.flush_final()``
       directly).
    4. Decode every captured mic submission via the SAME bounded-timeout
       daemon route mode (a) uses (``_decode_buffer``). A hallucination
       fragment = a non-empty daemon transcript on a submission from an
       ``EXPECTED_SILENCE`` clip.

``--sweep`` (or ``--streak S1 S2 ...``) runs mode (b) once per streak value
and prints a summary table -- the raw A/B data for Task C.5 and the
cross-check material for Task C.4. This script builds and reports the raw
numbers only; the human orchestrator owns the C.4 cross-check ANALYSIS
(interpreting *why* mode (b)'s count differs from mode (a)'s 66).

Usage:
    .venv/bin/python scripts/efficacy_hallucination_corpus.py
    .venv/bin/python scripts/efficacy_hallucination_corpus.py \\
        --corpus-dir .logs/aec-corpus
    .venv/bin/python scripts/efficacy_hallucination_corpus.py --verbose
    .venv/bin/python scripts/efficacy_hallucination_corpus.py --mode b
    .venv/bin/python scripts/efficacy_hallucination_corpus.py --mode b \\
        --streak 1 2 3
    .venv/bin/python scripts/efficacy_hallucination_corpus.py --mode b --sweep
"""

from __future__ import annotations

import argparse
import json
import os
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
    """Transcription outcome for a single corpus clip.

    Shared by both modes: for mode (a) ``buffers`` holds one entry per
    RAW drained buffer (no gating). For mode (b) ``buffers`` holds one
    entry per mic submission that survived
    ``BatchCoordinator.poll_drain``'s speech-ratio + ``VAD_LOW_FLOOR_STREAK``
    gate (see module docstring) -- fewer, and possibly differently-sized,
    entries than mode (a) would produce for the same clip. The field is
    named ``buffers`` in both cases to avoid two near-identical dataclasses.

    Attributes:
        filename: Corpus WAV filename (relative to the corpus dir).
        label: Ground-truth label, e.g. ``EXPECTED_SILENCE``.
        duration_seconds: Clip duration in seconds.
        buffers: Per-drained-buffer (mode a) or per-mic-submission (mode b)
            decode outcomes, in chronological order.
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


def _run_mode_a(
    corpus_dir: Path,
    resolved_labels: dict[str, str],
    cfg,
    *,
    verbose: bool,
) -> list[ClipResult]:
    """Mode (a): ungated raw-propensity baseline (Task C.1). See module docstring."""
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
                text if verbose else (text[:80] + ("..." if len(text) > 80 else ""))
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

    return results


class _FakeTranscriber:
    """Minimal stand-in for ``scarecrow.transcriber.Transcriber``.

    Structurally mirrors ``tests/test_batching.py``'s ``FakeTranscriber``
    (per the task brief's "COPY that construction approach" instruction),
    but simplified: mode (b) replaces ``BatchCoordinator.submit`` entirely
    (see ``_build_gated_coordinator``), so ``transcribe_batch`` here is
    NEVER actually called -- ``BatchCoordinator._soft_drain_mic`` only
    checks ``transcriber is not None`` as a gate on whether to drain at
    all. ``consecutive_failures`` stays 0 so the (also-never-reached)
    circuit breaker in the real ``submit()`` would stay closed if it were
    ever exercised.
    """

    consecutive_failures = 0

    def transcribe_batch(self, *_args, **_kwargs):  # pragma: no cover - unused
        raise AssertionError(
            "_FakeTranscriber.transcribe_batch should never be called in "
            "mode (b) -- coordinator.submit() is replaced, not wrapped"
        )


def _resolve_fresh_config_for_streak(streak: int):
    """Build a FRESH ``Config()`` with ``VAD_LOW_FLOOR_STREAK`` resolved to *streak*.

    Sets ``SCARECROW_VAD_LOW_FLOOR_STREAK`` in ``os.environ``, then
    constructs a brand-new ``Config()`` -- never reuses or mutates an
    existing instance, matching the C.5/PM-6 "fresh pipeline per run"
    requirement -- and asserts the resolved value actually round-trips.
    This is the runtime analog of
    ``tests/test_efficacy_vad_streak_variation.py``'s hermetic PM-6 check:
    that one proves two fresh ``Config()``s resolve differently in
    isolation; this one proves the SAME thing holds for the actual value
    each streak in a real sweep run will use.
    """
    os.environ["SCARECROW_VAD_LOW_FLOOR_STREAK"] = str(streak)
    from scarecrow.config import Config

    cfg = Config()
    if streak != cfg.VAD_LOW_FLOOR_STREAK:
        raise AssertionError(
            f"fresh Config() resolved VAD_LOW_FLOOR_STREAK="
            f"{cfg.VAD_LOW_FLOOR_STREAK}, expected {streak} -- "
            "SCARECROW_VAD_LOW_FLOOR_STREAK env override missing or broken "
            "in scarecrow/config.py"
        )
    return cfg


def _build_gated_coordinator(cfg):
    """Construct a fresh, fully headless ``BatchCoordinator`` bound to *cfg*.

    Mirrors ``tests/test_batching.py``'s ``_bindings()`` construction
    approach (per the task brief), simplified for this script:
    mute-state providers always report unmuted, ``rotation_guard`` always
    reports clear -- this replay has no notion of mute state or
    in-progress teardown.

    ``coordinator.submit`` is REPLACED (not wrapped, matching the pattern
    ``tests/test_batching.py``'s ``_track_submit_order`` uses to observe
    submit calls) with a synchronous, thread-free capture function: every
    "mic" submission's audio is copied into the returned list; "sys" is
    ignored (this replay only drives mic audio through the corpus). The
    real executor/future path inside ``BatchCoordinator.submit()`` never
    runs, which is what makes this replay fully deterministic -- no
    ``ThreadPoolExecutor``, no Metal single-thread constraint (see
    ``batching.py``'s ``_ensure_executor`` docstring), nothing to wait on.

    Returns:
        ``(coordinator, mic_submissions)`` -- ``mic_submissions`` is the
        list every intercepted mic ``submit()`` call appends
        ``np.asarray(audio).copy()`` to, in submission order.
    """
    from scarecrow.batching import BatchCoordinator, BatchCoordinatorBindings

    bindings = BatchCoordinatorBindings(
        transcriber=_FakeTranscriber(),
        on_transcript=lambda *_args, **_kwargs: None,
        on_warning=lambda _message: None,
        on_error=lambda _message: None,
        post_to_ui=lambda callback, *args: callback(*args),
        cfg=cfg,
        mic_muted=lambda: False,
        sys_muted=lambda: False,
        rotation_guard=lambda: False,
        on_status=None,
    )
    coordinator = BatchCoordinator(bindings)

    mic_submissions: list[np.ndarray] = []

    def _capture_submit(source: str, audio, elapsed: int) -> bool:
        if source == "mic":
            mic_submissions.append(np.asarray(audio).copy())
        return True

    coordinator.submit = _capture_submit  # type: ignore[method-assign]
    return coordinator, mic_submissions


def _replay_clip_through_gate(clip_path: Path, cfg, coordinator) -> None:
    """Drive one corpus clip through *coordinator* at the live poll cadence.

    ``feed_next_interval()`` then ``coordinator.poll_drain(mic, None,
    elapsed)`` per tick -- exactly the loop
    ``scarecrow.app.ScarecrowApp``'s VAD poll timer runs against
    ``BatchCoordinator.poll_drain`` in the live app -- until the clip is
    exhausted, plus one extra ``poll_drain`` after the last feed (catches a
    silence boundary that had just barely not qualified yet, mirroring
    ``CorpusReplayMic.iter_drained_buffers``'s own post-loop
    ``drain_to_silence()`` attempt).

    The end-of-session tail is flushed WITHOUT calling
    ``BatchCoordinator.flush_final()``: that method submits straight to its
    own ``ThreadPoolExecutor`` (``executor.submit(fn, audio,
    batch_elapsed)``), bypassing ``coordinator.submit()`` entirely -- our
    submit-interception (the thing that makes this whole replay
    synchronous and thread-free, see ``_build_gated_coordinator``) would
    never see that submission, and any audio "sent" via it would be
    silently missing from ``mic_submissions``. Instead: hard-drain
    whatever tail never reached a silence boundary
    (``mic.drain_buffer()``), merge in any in-progress low-floor streak via
    ``BatchCoordinator.merge_low_floor_pending()`` -- the SAME public
    method ``scarecrow.app``'s ``action_mute_mic`` uses for an analogous
    drain-and-submit-outside-the-drain-methods call site -- then route the
    merged result through ``coordinator.submit()`` so it lands in the
    capture list like every other mic submission. If nothing is pending
    and the tail is empty, ``merge_low_floor_pending`` returns ``None`` and
    nothing is submitted, matching the live shutdown path.
    """
    mic = CorpusReplayMic(clip_path, cfg=cfg)

    elapsed = 0
    while mic.feed_next_interval():
        elapsed += cfg.VAD_POLL_INTERVAL_MS
        coordinator.poll_drain(mic, None, elapsed)
    coordinator.poll_drain(mic, None, elapsed)

    tail = mic.drain_buffer()
    merged = coordinator.merge_low_floor_pending(tail)
    if merged is not None:
        audio, batch_elapsed = merged
        coordinator.submit("mic", audio, batch_elapsed)


def run_mode_b_for_streak(
    corpus_dir: Path,
    resolved_labels: dict[str, str],
    streak: int,
    *,
    verbose: bool = False,
) -> list[ClipResult]:
    """Run mode (b) for one ``VAD_LOW_FLOOR_STREAK`` value across the corpus.

    Per clip: a FRESH ``BatchCoordinator`` (and fresh ``CorpusReplayMic``)
    is built -- corpus clips are independent recording sessions, so a
    coordinator's low-floor-streak accumulator / batch-window-start state
    must never carry over from one clip to the next (see
    ``_build_gated_coordinator``'s docstring). Only the resolved ``Config``
    (built once, fresh, via ``_resolve_fresh_config_for_streak``) is shared
    across clips within one streak's run -- ``Config`` is immutable data,
    not mutable session state.
    """
    cfg = _resolve_fresh_config_for_streak(streak)

    print(
        f"\n--- mode (b): VAD_LOW_FLOOR_STREAK={streak} "
        f"(cfg.VAD_LOW_FLOOR_STREAK={cfg.VAD_LOW_FLOOR_STREAK}) ---"
    )

    results: list[ClipResult] = []
    for filename in sorted(resolved_labels):
        label = resolved_labels[filename]
        clip_path = corpus_dir / filename
        audio, sample_rate = _read_wav_float32(clip_path)
        duration_seconds = len(audio) / sample_rate if sample_rate else 0.0

        print(f"{filename}: label={label} duration={duration_seconds:.2f}s")

        coordinator, mic_submissions = _build_gated_coordinator(cfg)
        _replay_clip_through_gate(clip_path, cfg, coordinator)

        clip_result = ClipResult(
            filename=filename, label=label, duration_seconds=duration_seconds
        )
        for i, buf_audio in enumerate(mic_submissions):
            buf_duration = len(buf_audio) / cfg.SAMPLE_RATE
            text, skipped = _decode_buffer(buf_audio, cfg)
            buf_result = BufferResult(
                index=i, duration_seconds=buf_duration, text=text, skipped=skipped
            )
            clip_result.buffers.append(buf_result)

            preview = (
                text if verbose else (text[:80] + ("..." if len(text) > 80 else ""))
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
                f"  sub[{i}] dur={buf_duration:.2f}s non_empty={buf_result.non_empty} "
                f"status={status} text={preview!r}"
            )

        results.append(clip_result)
        skipped_suffix = (
            f", {clip_result.skipped_buffer_count} skipped"
            if clip_result.skipped_buffer_count
            else ""
        )
        print(
            f"  -> {clip_result.drained_buffer_count} mic submissions, "
            f"{clip_result.non_empty_buffer_count} non-empty, "
            f"{clip_result.hallucinated_buffer_count} hallucination fragments"
            f"{skipped_suffix}"
        )
        print()

    return results


def main() -> None:
    """Parse args, validate the corpus, and run the selected mode's analysis."""
    parser = argparse.ArgumentParser(
        description=(
            "AEC hallucination-propensity measurement against the harvested "
            "corpus, via the resident speech daemon. Opt-in, not part of "
            "the hermetic test gate. Mode (a) (default): ungated raw "
            "baseline at the live pipeline's VAD-drain granularity. Mode "
            "(b): replays the corpus through the REAL VAD-gated batching "
            "pipeline (BatchCoordinator.poll_drain) and measures how many "
            "hallucination fragments survive the VAD_LOW_FLOOR_STREAK gate."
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
    parser.add_argument(
        "--mode",
        choices=["a", "b"],
        default="a",
        help="a: ungated raw-propensity baseline (default). b: VAD-gated replay.",
    )
    parser.add_argument(
        "--streak",
        type=int,
        nargs="+",
        default=None,
        metavar="S",
        help=(
            "Mode (b) only: one or more VAD_LOW_FLOOR_STREAK values to run "
            "against the corpus (e.g. --streak 1 2 3). More than one value "
            "prints a summary table. Defaults to Config()'s own default "
            "when omitted and --sweep is not set."
        ),
    )
    parser.add_argument(
        "--sweep",
        action="store_true",
        help="Mode (b) convenience: equivalent to --streak 1 2 3.",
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

    if args.mode == "a":
        results = _run_mode_a(corpus_dir, resolved_labels, cfg, verbose=args.verbose)
        _print_report(
            results,
            title=(
                "Mode (a) raw-propensity report (VAD-drain granularity, daemon route)"
            ),
        )
        return

    # mode == "b"
    if args.sweep:
        streak_values = [1, 2, 3]
    elif args.streak:
        streak_values = args.streak
    else:
        streak_values = [cfg.VAD_LOW_FLOOR_STREAK]

    streak_totals: dict[int, int] = {}
    for streak in streak_values:
        results = run_mode_b_for_streak(
            corpus_dir, resolved_labels, streak, verbose=args.verbose
        )
        _print_report(
            results,
            title=f"Mode (b) VAD-gated report (VAD_LOW_FLOOR_STREAK={streak})",
        )
        streak_totals[streak] = sum(r.hallucinated_buffer_count for r in results)

    if len(streak_values) > 1:
        _print_sweep_table(streak_totals)


def _print_report(results: list[ClipResult], *, title: str) -> None:
    """Print the final summary report: totals, per-clip drain/hallucination
    counts, and sample hallucination fragments.

    Args:
        results: Per-clip transcription outcomes.
        title: Report heading (mode- and, for mode (b), streak-specific).
    """
    total_clips = len(results)
    per_label_counts: dict[str, int] = {}
    for r in results:
        per_label_counts[r.label] = per_label_counts.get(r.label, 0) + 1

    total_drained_buffers = sum(r.drained_buffer_count for r in results)
    total_skipped_buffers = sum(r.skipped_buffer_count for r in results)
    all_hallucinated = [(r, b) for r in results for b in r.hallucinated_buffers]

    print("\n" + "=" * 70)
    print(title)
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


def _print_sweep_table(streak_totals: dict[int, int]) -> None:
    """Print the mode (b) VAD_LOW_FLOOR_STREAK sweep summary table.

    Task C.5's A/B data and Task C.4's cross-check raw material -- the
    human orchestrator owns interpreting it, this just reports the numbers.

    Args:
        streak_totals: Mapping of streak value S to total hallucinated mic
            submissions across the whole corpus at that S.
    """
    print("\n" + "=" * 70)
    print("Mode (b) VAD_LOW_FLOOR_STREAK sweep — hallucinated mic submissions")
    print("=" * 70)
    print(f"{'S':>4}  {'hallucinated submissions':>26}")
    for streak in sorted(streak_totals):
        print(f"{streak:>4}  {streak_totals[streak]:>26}")


if __name__ == "__main__":
    main()
