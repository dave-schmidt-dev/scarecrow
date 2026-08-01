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

Mechanism, per run (one run == one Config field/value pair, e.g.
``VAD_LOW_FLOOR_STREAK=S``):
    1. Set ``SCARECROW_<FIELD>=value`` in ``os.environ``, then construct a
       FRESH ``scarecrow.config.Config()`` and assert it resolved
       ``<FIELD> == value`` (see ``_resolve_fresh_config_for_field`` -- the
       PM-6 "two runs actually resolved different values" check,
       generalized (Task A0.2) from a ``VAD_LOW_FLOOR_STREAK``-only check
       to any scalar (``bool``/``int``/``float``/``str``) ``Config``
       field, coerced to that field's annotated type via
       ``dataclasses.fields`` introspection).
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

``--knob FIELD=v1,v2,...`` (Task A0.2) runs mode (b) once per value of any
scalar ``scarecrow.config.Config`` field and prints a summary table -- the
raw A/B data for Task C.5 and the cross-check material for Task C.4. This
script builds and reports the raw numbers only; the human orchestrator owns
the C.4 cross-check ANALYSIS (interpreting *why* mode (b)'s count differs
from mode (a)'s 66). ``--streak S1 S2 ...`` and ``--sweep`` are
backward-compatible aliases that desugar to
``--knob VAD_LOW_FLOOR_STREAK=S1,S2,...`` / ``--knob
VAD_LOW_FLOOR_STREAK=1,2,3`` respectively -- the original, streak-only
surface this generalizes.

Speech-preservation metric (Task A0.1): every mode above only ever measured
the COST side of gate tightening (hallucination fragments going down). It
never measured the BENEFIT-side risk -- a gate tightened too far could
silently eat real speech too. ``ClipResult.speech_preserved`` (see its
docstring) adds that missing check on ``EXPECTED_SPEECH`` clips: did any
audio survive the gate to a mic submission at all, or was the whole clip
suppressed. It is additive -- reported as an extra section in
``_print_report``'s output, computed from data both modes already collect,
with no change to any existing count.

Pinned reproducibility fixture (Task A0.3, B3/CR-3/CV-7): ``.logs/aec-corpus``
is gitignored/ephemeral, so every historical count in this docstring and in
the Cluster 2 plan doc was only ever reproducible by whoever happened to
still have that local harvest. ``FIXTURE_CORPUS_DIR``
(``scripts/fixtures/aec-corpus/``) is a checked-in, byte-identical copy of
that harvest's 3 usable clips (2 ``EXPECTED_SILENCE`` + 1
``EXPECTED_SPEECH``; the 44-byte empty near-only run is omitted, matching
``load_labeled_clips``'s zero-frame skip) -- run
``--corpus-dir scripts/fixtures/aec-corpus`` against it instead of the
gitignored dir to get a baseline anyone can reproduce from a fresh clone.
See ``scripts/fixtures/aec-corpus/README.md`` for the validity rule (a run
is valid iff every ``ClipResult.skipped_buffer_count`` is 0 -- see
``BufferResult.skipped``'s docstring for what a skip means) and the actual
recorded mode (a)/(b) numbers against this fixture, with provenance for
each.

Usage:
    .venv/bin/python scripts/efficacy_hallucination_corpus.py
    .venv/bin/python scripts/efficacy_hallucination_corpus.py \\
        --corpus-dir .logs/aec-corpus
    .venv/bin/python scripts/efficacy_hallucination_corpus.py \\
        --corpus-dir scripts/fixtures/aec-corpus   # pinned baseline (A0.3)
    .venv/bin/python scripts/efficacy_hallucination_corpus.py --verbose
    .venv/bin/python scripts/efficacy_hallucination_corpus.py --mode b
    .venv/bin/python scripts/efficacy_hallucination_corpus.py --mode b \\
        --knob VAD_LOW_FLOOR_STREAK=1,2,3
    .venv/bin/python scripts/efficacy_hallucination_corpus.py --mode b \\
        --knob PDF_RENDER_TIMEOUT_SECONDS=0.001,1.0
    .venv/bin/python scripts/efficacy_hallucination_corpus.py --mode b \\
        --streak 1 2 3            # deprecated alias, see --knob
    .venv/bin/python scripts/efficacy_hallucination_corpus.py --mode b --sweep
"""

from __future__ import annotations

import argparse
import json
import os
import time
import wave
from collections.abc import Callable
from dataclasses import dataclass, field, fields
from pathlib import Path

import numpy as np
from corpus_replay import CorpusReplayMic

DEFAULT_CORPUS_DIR = Path(".logs/aec-corpus")
LABELS_FILENAME = "labels.json"

# Task A0.3 (B3/CR-3/CV-7): checked-in reproducibility fixture -- a
# byte-identical copy of 3 clips from the gitignored/ephemeral
# DEFAULT_CORPUS_DIR harvest (verified via `shasum -a 256` at commit time;
# see scripts/fixtures/aec-corpus/README.md for the validity rule and the
# recorded baseline numbers). Not the default -- opt in via
# `--corpus-dir scripts/fixtures/aec-corpus` -- so DEFAULT_CORPUS_DIR keeps
# pointing at whatever the operator has actually harvested locally.
FIXTURE_CORPUS_DIR = Path("scripts/fixtures/aec-corpus")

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

    @property
    def submitted_audio_seconds(self) -> float:
        """Total audio duration across every buffer/submission for this clip."""
        return sum(b.duration_seconds for b in self.buffers)

    @property
    def speech_preserved(self) -> bool | None:
        """Speech-preservation (BENEFIT-side) metric -- Task A0.1.

        Everything else in this module measures the COST side of gate
        tightening: hallucination-fragment counts on ``EXPECTED_SILENCE``
        clips going down. It never measured the risk on the other side --
        a gate tuned too aggressively could silently eat real speech on
        ``EXPECTED_SPEECH`` clips, and nothing here would notice. This is
        the baseline retention check for that: non-empty-buffer retention,
        i.e. did ANY audio survive to a mic submission for this clip, or
        did the gate suppress the whole clip to nothing.

        Deliberately AUDIO-presence-based, not transcript-content-based:
        it only needs ``BufferResult.duration_seconds`` (set before any
        daemon call -- see ``_run_mode_a``/``run_mode_b_for_knob``), not
        a decoded transcript. A WER/match proxy against a reference
        transcript would be a stronger signal, but this corpus's
        ``labels.json`` (see ``.logs/aec-corpus/labels.json``) carries only
        ``EXPECTED_SILENCE``/``EXPECTED_SPEECH`` labels, no per-clip
        reference text -- there is no cheap transcript oracle to build the
        proxy against, so building one is out of scope here (see this
        module's ``--mode b`` docstring; a future task can add reference
        sidecars the way ``tests/test_functional_transcription.py``'s
        ``test_real_stt_accuracy`` already does for its own fixture).

        Only meaningful for ``EXPECTED_SPEECH`` clips -- mirrors
        ``hallucinated_buffers``' EXPECTED_SILENCE-only scoping.

        Returns:
            ``True`` if at least one buffer/submission carries non-zero-
            length audio, ``False`` if the clip was fully suppressed (zero
            submissions, or only zero-length ones -- the "gate dropped
            everything" case), ``None`` if this clip isn't labeled
            ``EXPECTED_SPEECH`` (metric not applicable).
        """
        if self.label != EXPECTED_SPEECH:
            return None
        return any(b.duration_seconds > 0 for b in self.buffers)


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
    NEVER actually called for any of the four ``self.submit()``-routed
    drain sites (``poll_drain``/``pause_drain``/``boundary_drain``'s two
    variants) -- ``BatchCoordinator._soft_drain_mic``/``_soft_drain_sys``
    only check ``transcriber is not None`` as a gate on whether to drain
    at all. Task A0.6's ``flush_final`` interception (see
    ``_install_flush_final_capture``) ALSO never reaches this class:
    ``flush_final`` bypasses ``self.submit()`` and calls
    ``executor.submit(fn, audio, elapsed).result(...)`` directly, so A0.6
    patches ``_ensure_executor()`` itself to capture ``(fn, audio,
    elapsed)`` without ever invoking ``fn`` (which is a
    ``functools.partial`` wrapping this class's ``transcribe_batch``) --
    ``transcribe_batch`` therefore stays unreachable through EITHER
    interception path. ``consecutive_failures`` stays 0 so the
    (also-never-reached) circuit breaker in the real ``submit()`` would
    stay closed if it were ever exercised.
    """

    consecutive_failures = 0

    def transcribe_batch(self, *_args, **_kwargs):  # pragma: no cover - unused
        raise AssertionError(
            "_FakeTranscriber.transcribe_batch should never be called in "
            "mode (b) -- coordinator.submit() is replaced, not wrapped"
        )


_SUPPORTED_KNOB_TYPES = (bool, int, float, str)


def _coerce_knob_value(field_name: str, raw_value: str):
    """Coerce a ``--knob`` CLI string to Config field *field_name*'s declared type.

    Generalizes the sweep (Task A0.2, PM-4) from a hardcoded
    ``VAD_LOW_FLOOR_STREAK``-only int coercion to ANY scalar
    ``scarecrow.config.Config`` field, via ``dataclasses.fields``
    introspection of the field's annotated type rather than a
    field-specific parser duplicated here.

    Deliberately restricted to ``bool``/``int``/``float``/``str`` --
    ``Config`` also has ``Path``/``Path | None``/``float | None`` fields
    (e.g. ``DEFAULT_RECORDINGS_DIR``, ``OBSIDIAN_VAULT_DIR``,
    ``SUMMARIZER_MLX_KV_BITS``) that aren't meaningful sweep knobs for this
    harness; rejecting them here, by declared type, keeps the error at
    argument-resolution time instead of a confusing failure deeper in the
    replay loop.

    Every failure path raises ``ValueError`` with an actionable message --
    never a bare ``TypeError`` -- and always BEFORE any
    corpus/replay/decode work runs (the gate's "no TypeError at gated
    drain" requirement: invalid ``--knob`` input must be rejected here, at
    resolution, not deep inside ``_soft_drain_mic``/``_boundary_drain_*``).

    Args:
        field_name: A ``scarecrow.config.Config`` dataclass field name,
            e.g. ``"VAD_LOW_FLOOR_STREAK"``.
        raw_value: The CLI string to coerce, e.g. ``"0.001"``.

    Returns:
        The coerced value, typed per the field's annotation (e.g. ``0.001``
        as ``float``, not the string ``"0.001"``).

    Raises:
        ValueError: *field_name* isn't a ``Config`` field, the field's
            declared type isn't one of ``bool``/``int``/``float``/``str``,
            or *raw_value* can't be parsed as that type.
    """
    from scarecrow.config import Config

    fields_by_name = {f.name: f for f in fields(Config)}
    matched = fields_by_name.get(field_name)
    if matched is None:
        valid = ", ".join(sorted(fields_by_name))
        raise ValueError(
            f"--knob: {field_name!r} is not a scarecrow.config.Config "
            f"field. Valid fields: {valid}"
        )

    field_type = matched.type
    if field_type not in _SUPPORTED_KNOB_TYPES:
        raise ValueError(
            f"--knob: {field_name!r} is typed {field_type!r}, which --knob "
            "doesn't support -- only bool/int/float/str Config fields can "
            "be swept"
        )

    if field_type is bool:
        normalized = raw_value.strip().lower()
        if normalized in ("1", "true", "yes", "on"):
            return True
        if normalized in ("0", "false", "no", "off"):
            return False
        raise ValueError(
            f"--knob {field_name}={raw_value!r}: not a valid boolean "
            "(use true/false, 1/0, yes/no, or on/off)"
        )
    if field_type is int:
        try:
            return int(raw_value)
        except ValueError:
            raise ValueError(
                f"--knob {field_name}={raw_value!r}: not a valid integer"
            ) from None
    if field_type is float:
        try:
            return float(raw_value)
        except ValueError:
            raise ValueError(
                f"--knob {field_name}={raw_value!r}: not a valid float"
            ) from None
    return raw_value  # field_type is str


def _resolve_fresh_config_for_field(field_name: str, raw_value: str):
    """Build a FRESH ``Config()`` with *field_name* resolved to *raw_value*.

    Generalizes ``_resolve_fresh_config_for_streak`` (Task A0.2, PM-4) from
    a hardcoded ``SCARECROW_VAD_LOW_FLOOR_STREAK``-only override to any
    scalar ``Config`` field: sets ``f"SCARECROW_{field_name}"`` in
    ``os.environ``, then constructs a brand-new ``Config()`` -- never
    reuses or mutates an existing instance, matching the C.5/PM-6 "fresh
    pipeline per run" requirement -- and asserts the resolved value
    actually round-trips. This is the runtime analog of
    ``tests/test_efficacy_vad_streak_variation.py``'s hermetic PM-6 check:
    that one proves two fresh ``Config()``s resolve differently in
    isolation; this one proves the SAME thing holds for the actual value
    each knob value in a real sweep run will use.

    *raw_value* is coerced (via ``_coerce_knob_value``) BEFORE the env var
    is even set, so a malformed value fails loudly here -- not silently as
    a stale default a broken/unsupported env override left in place (e.g.
    a field whose ``SCARECROW_<FIELD>`` name doesn't actually match its
    real env var, such as ``AEC_ENABLED``'s ``SCARECROW_AEC``): the
    round-trip assert below still catches that case, just as it always did
    for the streak-only version.

    Returns:
        ``(cfg, coerced_value)`` -- *coerced_value* is the typed value
        (e.g. ``0.001`` as ``float``), useful for sweep-table keys.
    """
    coerced_value = _coerce_knob_value(field_name, raw_value)

    env_name = f"SCARECROW_{field_name}"
    os.environ[env_name] = raw_value
    from scarecrow.config import Config

    cfg = Config()
    actual = getattr(cfg, field_name)
    if actual != coerced_value:
        raise AssertionError(
            f"fresh Config() resolved {field_name}={actual!r}, expected "
            f"{coerced_value!r} -- {env_name} env override missing or "
            "broken in scarecrow/config.py"
        )
    return cfg, coerced_value


def _build_bindings(cfg):
    """Build the ``BatchCoordinatorBindings`` shared by every coordinator
    constructor in this module.

    Mirrors ``tests/test_batching.py``'s ``_bindings()`` construction
    approach (per the task brief), simplified for this script:
    mute-state providers always report unmuted, ``rotation_guard`` always
    reports clear -- this replay has no notion of mute state or
    in-progress teardown. Factored out of ``_build_gated_coordinator``
    (Task A0.6) so ``_build_full_gated_coordinator`` (below) doesn't
    duplicate it.
    """
    from scarecrow.batching import BatchCoordinatorBindings

    return BatchCoordinatorBindings(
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


def _install_submit_capture(coordinator) -> dict[str, list[np.ndarray]]:
    """Replace *coordinator*'s ``submit`` with a synchronous, thread-free
    capture function, per source.

    ``coordinator.submit`` is REPLACED (not wrapped, matching the pattern
    ``tests/test_batching.py``'s ``_track_submit_order`` uses to observe
    submit calls) so every submission's audio is copied into a per-source
    list instead of going through the real ``ThreadPoolExecutor``/daemon
    path. This is what makes ``poll_drain``/``pause_drain``/
    ``boundary_drain`` replays fully deterministic -- no
    ``ThreadPoolExecutor``, no Metal single-thread constraint (see
    ``batching.py``'s ``_ensure_executor`` docstring), nothing to wait on.
    This covers FOUR of the five drain/flush call sites Task A0.6 exists
    to exercise (``poll_drain``, ``pause_drain``,
    ``_boundary_drain_unconditional``, ``_boundary_drain_checked`` --
    all of them route through ``self.submit()``). ``flush_final`` is the
    one exception (see ``_install_flush_final_capture``): it bypasses
    ``self.submit()`` entirely, so it needs a second, separate patch.

    Returns:
        A per-source ``{"mic": [...], "sys": [...]}``-shaped dict (keys
        created lazily on first submission of that source) that every
        intercepted ``submit()`` call appends ``np.asarray(audio).copy()``
        to, in submission order.
    """
    submissions: dict[str, list[np.ndarray]] = {}

    def _capture_submit(source: str, audio, elapsed: int) -> bool:
        submissions.setdefault(source, []).append(np.asarray(audio).copy())
        return True

    coordinator.submit = _capture_submit  # type: ignore[method-assign]
    return submissions


class _ResolvedFlushFuture:
    """Already-resolved ``Future``-like stand-in for ``flush_final``'s
    ``executor.submit(fn, audio, elapsed).result(timeout=...)`` call.

    ``result()`` always returns ``""`` (falsy): ``flush_final`` only calls
    ``self._bindings.on_transcript(...)`` when the returned text is
    truthy, so an empty string keeps that branch inert without needing a
    real (or fake-raising, see ``_FakeTranscriber``) transcriber call --
    ``fn`` (a ``functools.partial`` wrapping ``transcribe_batch``) is
    never actually invoked by ``_CaptureExecutor.submit`` below.
    """

    def result(self, timeout: float | None = None):
        del timeout
        return ""


class _CaptureExecutor:
    """Fake ``ThreadPoolExecutor`` stand-in installed via
    ``coordinator._ensure_executor`` (Task A0.6).

    ``BatchCoordinator.flush_final`` is the ONE call site (of the five
    this task exists to cover) that bypasses ``self.submit()`` entirely --
    it calls ``self._ensure_executor().submit(fn, audio, batch_elapsed)``
    directly (``batching.py:1045``/``1087``), where ``fn`` is a
    ``functools.partial(transcriber.transcribe_batch, ...)``. The
    ``_install_submit_capture`` interception above therefore CANNOT
    observe it -- this class intercepts one level deeper, at the executor
    itself, so the same per-source ``submissions`` dict ends up holding
    flush_final's audio too, without ever calling ``fn`` (and thus never
    reaching ``_FakeTranscriber.transcribe_batch``, which deliberately
    raises if invoked).

    ``fn.keywords`` (``functools.partial`` exposes its bound kwargs) is
    inspected to route the captured audio to the right source: the mic
    flush's ``fn`` omits ``source`` (defaults to ``"mic"`` inside
    ``transcribe_batch``), the sys flush's ``fn`` binds
    ``source="sys"`` explicitly (``batching.py:1083``).
    """

    def __init__(self, submissions: dict[str, list[np.ndarray]]) -> None:
        self._submissions = submissions

    def submit(self, fn, *args) -> _ResolvedFlushFuture:
        audio = args[0] if args else None
        keywords = getattr(fn, "keywords", None) or {}
        source = keywords.get("source", "mic")
        if audio is not None and len(audio) > 0:
            self._submissions.setdefault(source, []).append(np.asarray(audio).copy())
        return _ResolvedFlushFuture()


def _install_flush_final_capture(
    coordinator, submissions: dict[str, list[np.ndarray]]
) -> None:
    """Patch *coordinator* so ``flush_final``'s executor.submit path lands
    in *submissions* too (Task A0.6).

    Replaces ``coordinator._ensure_executor`` (a bound method) with a
    plain callable returning a shared ``_CaptureExecutor`` -- same
    instance-attribute-shadows-class-method trick
    ``_install_submit_capture`` uses for ``submit``. *submissions* should
    be the SAME dict ``_install_submit_capture`` returned, so a
    ``flush_final`` submission and a ``poll_drain``/``pause_drain``/
    ``boundary_drain`` submission for the same source land in one list,
    in whatever order the replay actually called them.
    """
    executor = _CaptureExecutor(submissions)
    coordinator._ensure_executor = lambda: executor  # type: ignore[method-assign]


def _build_gated_coordinator(cfg):
    """Construct a fresh, fully headless ``BatchCoordinator`` bound to *cfg*,
    with ONLY the ``self.submit()``-routed capture installed (the original,
    poll-drain-only entry point mode (b) and
    ``tests/test_efficacy_speech_preservation.py`` use).

    See ``_build_full_gated_coordinator`` for the Task A0.6 superset that
    also covers ``flush_final``.

    Returns:
        ``(coordinator, mic_submissions)`` -- ``mic_submissions`` is the
        list every intercepted mic ``submit()`` call appends
        ``np.asarray(audio).copy()`` to, in submission order.
    """
    from scarecrow.batching import BatchCoordinator

    coordinator = BatchCoordinator(_build_bindings(cfg))
    submissions = _install_submit_capture(coordinator)
    return coordinator, submissions.setdefault("mic", [])


def _build_full_gated_coordinator(cfg):
    """Construct a fresh, fully headless ``BatchCoordinator`` bound to *cfg*,
    with ALL FIVE drain/flush call sites' submissions captured (Task
    A0.6): ``poll_drain``, ``pause_drain``, ``_boundary_drain_unconditional``,
    ``_boundary_drain_checked`` (via ``_install_submit_capture``) AND
    ``flush_final`` (via ``_install_flush_final_capture``, which needs the
    SAME ``submissions`` dict so a mixed replay -- e.g. a mid-clip
    ``pause_drain`` followed by an end-of-session ``flush_final`` -- lands
    every submission in one place, per source).

    This is the wider entry point ``_replay_clip_with_injected_drain``
    (below) and B3.1's future sys harness (per the task brief, reusing
    "the 0.6 event driver") are meant to build on -- ``_build_gated_coordinator``
    stays the narrower, poll-only one for backward compatibility with its
    existing callers.

    Returns:
        ``(coordinator, submissions)`` -- ``submissions`` is a per-source
        ``{"mic": [...], "sys": [...]}``-shaped dict (keys created lazily),
        shared by both interception layers.
    """
    from scarecrow.batching import BatchCoordinator

    coordinator = BatchCoordinator(_build_bindings(cfg))
    submissions = _install_submit_capture(coordinator)
    _install_flush_final_capture(coordinator, submissions)
    return coordinator, submissions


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


# Task A0.6: dispatch table for the four NON-poll drain/flush call sites the
# harness previously never exercised, plus "poll" itself (so
# ``_replay_clip_with_injected_drain`` can treat every tick uniformly). Each
# entry is ``(coordinator, mic, sys_cap, elapsed) -> None``, calling only
# PUBLIC ``BatchCoordinator`` methods -- ``boundary_drain(..., check_busy=...)``
# is the real dispatcher ``scarecrow.app`` call sites use for both
# ``_boundary_drain_unconditional``/``_boundary_drain_checked``, so this table
# goes through it rather than the private methods directly.
_DRAIN_DISPATCH: dict[str, Callable[..., None]] = {
    "poll": lambda coordinator, mic, sys_cap, elapsed: coordinator.poll_drain(
        mic, sys_cap, elapsed
    ),
    "pause": lambda coordinator, mic, sys_cap, elapsed: coordinator.pause_drain(
        mic, sys_cap, elapsed
    ),
    "boundary_unconditional": (
        lambda coordinator, mic, sys_cap, elapsed: coordinator.boundary_drain(
            mic, sys_cap, elapsed, check_busy=False
        )
    ),
    "boundary_checked": (
        lambda coordinator, mic, sys_cap, elapsed: coordinator.boundary_drain(
            mic, sys_cap, elapsed, check_busy=True
        )
    ),
    "flush_final": (
        lambda coordinator, mic, sys_cap, elapsed: coordinator.flush_final(
            mic, sys_cap, include_ui=False
        )
    ),
}


def _replay_clip_with_injected_drain(
    clip: str | Path | np.ndarray,
    cfg,
    coordinator,
    *,
    inject_kind: str,
    inject_after_ticks: int,
    sys_cap=None,
) -> CorpusReplayMic:
    """Drive one clip through *coordinator* at the live poll cadence, like
    ``_replay_clip_through_gate``, but inject a call to one of the four
    previously-unexercised drain/flush call sites mid-clip (Task A0.6).

    Every poll tick calls ``coordinator.poll_drain(mic, sys_cap, elapsed)``
    as usual EXCEPT tick number *inject_after_ticks*, which instead calls
    *inject_kind* (one of ``_DRAIN_DISPATCH``'s keys:
    ``"pause"``/``"boundary_unconditional"``/``"boundary_checked"``/
    ``"flush_final"``) -- proving that a real tail surviving to one of
    THOSE call sites (not just ``poll_drain``) actually gets captured by
    the harness's interception (``_install_submit_capture`` for the first
    three, ``_install_flush_final_capture`` for ``flush_final`` -- see
    ``_build_full_gated_coordinator``, which callers should use to build
    *coordinator* so both interception layers are installed).

    If *inject_after_ticks* is at or beyond the clip's total tick count,
    the injected call fires once, after the feed loop ends, in place of
    the loop's own post-loop catch-up ``poll_drain`` (mirroring
    ``_replay_clip_through_gate``'s own "one extra poll_drain after the
    last feed" tail catch).

    A final ``mic.drain_buffer()`` + ``merge_low_floor_pending()`` +
    ``coordinator.submit("mic", ...)`` catch-all always runs at the very
    end (identical to ``_replay_clip_through_gate``'s own tail handling):
    the four injected call sites all hard-drain + merge any pending
    low-floor streak themselves, so this is a no-op when the injection
    was the last thing that touched the mic buffer (e.g. ``flush_final``
    at the true end of the clip), but it still catches audio that
    accumulated via ordinary ``poll_drain`` ticks AFTER an earlier
    mid-clip injection.

    Source-agnostic (per the task brief -- this driver mechanism must be
    reusable for a future sys harness, not just mic): *mic*/*sys_cap* are
    whatever duck-typed recorder-like objects the caller passes
    (``CorpusReplayMic`` today for mic; a future sys-side replay object
    for *sys_cap*, per B3.1) -- this function only ever calls methods
    ``BatchCoordinator`` itself calls on them, never inspects their type.

    Args:
        clip: Path to a corpus WAV, or an already-decoded float32 array
            (same accepted shapes as ``CorpusReplayMic``).
        cfg: The ``Config`` driving poll cadence / VAD thresholds.
        coordinator: A ``BatchCoordinator`` with capture installed --
            build via ``_build_full_gated_coordinator(cfg)``.
        inject_kind: Which non-poll call site to inject; must be a key of
            ``_DRAIN_DISPATCH`` other than ``"poll"``.
        inject_after_ticks: 1-based poll-tick count after which the
            injected call replaces that tick's ``poll_drain``.
        sys_cap: Optional duck-typed sys-slot object; ``None`` (default)
            keeps this a mic-only replay, matching every non-poll drain
            method's own ``if sys_cap is not None`` guards.

    Returns:
        The ``CorpusReplayMic`` that drove mic audio, for callers that
        want to inspect post-replay state (e.g. remaining
        ``buffer_seconds``).

    Raises:
        ValueError: *inject_kind* isn't a recognized, non-``"poll"``
            ``_DRAIN_DISPATCH`` key.
    """
    if inject_kind not in _DRAIN_DISPATCH or inject_kind == "poll":
        valid = sorted(k for k in _DRAIN_DISPATCH if k != "poll")
        raise ValueError(
            f"inject_kind {inject_kind!r} must be one of {valid} "
            "(not 'poll' -- that's the default, uninjected tick)"
        )

    mic = CorpusReplayMic(clip, cfg=cfg)

    elapsed = 0
    tick = 0
    injected = False
    while mic.feed_next_interval():
        elapsed += cfg.VAD_POLL_INTERVAL_MS
        tick += 1
        if tick == inject_after_ticks:
            _DRAIN_DISPATCH[inject_kind](coordinator, mic, sys_cap, elapsed)
            injected = True
        else:
            _DRAIN_DISPATCH["poll"](coordinator, mic, sys_cap, elapsed)
    if injected:
        _DRAIN_DISPATCH["poll"](coordinator, mic, sys_cap, elapsed)
    else:
        _DRAIN_DISPATCH[inject_kind](coordinator, mic, sys_cap, elapsed)

    tail = mic.drain_buffer()
    merged = coordinator.merge_low_floor_pending(tail)
    if merged is not None:
        audio, batch_elapsed = merged
        coordinator.submit("mic", audio, batch_elapsed)

    return mic


def run_mode_b_for_knob(
    corpus_dir: Path,
    resolved_labels: dict[str, str],
    field_name: str,
    raw_value: str,
    *,
    verbose: bool = False,
) -> list[ClipResult]:
    """Run mode (b) for one ``Config`` field/value pair across the corpus.

    Generalizes what was ``run_mode_b_for_streak`` (Task A0.2, PM-4):
    *field_name*/*raw_value* replace the hardcoded
    ``VAD_LOW_FLOOR_STREAK``/streak pair, so ANY scalar ``Config`` field
    can be swept, not just the low-floor-streak knob.

    Per clip: a FRESH ``BatchCoordinator`` (and fresh ``CorpusReplayMic``)
    is built -- corpus clips are independent recording sessions, so a
    coordinator's low-floor-streak accumulator / batch-window-start state
    must never carry over from one clip to the next (see
    ``_build_gated_coordinator``'s docstring). Only the resolved ``Config``
    (built once, fresh, via ``_resolve_fresh_config_for_field``) is shared
    across clips within one knob value's run -- ``Config`` is immutable
    data, not mutable session state.
    """
    cfg, coerced_value = _resolve_fresh_config_for_field(field_name, raw_value)

    print(
        f"\n--- mode (b): {field_name}={raw_value} "
        f"(cfg.{field_name}={getattr(cfg, field_name)!r}, "
        f"coerced={coerced_value!r}) ---"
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


def _parse_knob_arg(raw: str) -> tuple[str, list[str]]:
    """Parse a ``--knob FIELD=v1,v2,...`` CLI argument.

    Args:
        raw: e.g. ``"VAD_LOW_FLOOR_STREAK=1,2,3"`` or
            ``"PDF_RENDER_TIMEOUT_SECONDS=0.001"``.

    Returns:
        ``(field_name, [value_strings])`` -- values are left as raw
        strings; type coercion happens later, per-value, in
        ``_coerce_knob_value`` (single source of truth for the
        field-name-to-type lookup).

    Raises:
        argparse.ArgumentTypeError: malformed ``FIELD=v1,v2`` syntax
            (missing ``=``, empty field name, or empty value list) --
            rejected at argument-PARSING time, before any Config/replay
            work runs.
    """
    if "=" not in raw:
        raise argparse.ArgumentTypeError(
            f"--knob {raw!r}: expected FIELD=v1,v2,... (e.g. "
            "VAD_LOW_FLOOR_STREAK=1,2,3)"
        )
    field_name, _, values_part = raw.partition("=")
    field_name = field_name.strip()
    values = [v.strip() for v in values_part.split(",") if v.strip()]
    if not field_name or not values:
        raise argparse.ArgumentTypeError(
            f"--knob {raw!r}: expected FIELD=v1,v2,... with a non-empty "
            "field name and at least one value"
        )
    return field_name, values


def _resolve_knob_selection(
    *,
    knob: tuple[str, list[str]] | None,
    streak: list[int] | None,
    sweep: bool,
    default_streak: int,
) -> tuple[str, list[str]]:
    """Resolve ``--knob`` / the deprecated ``--streak``/``--sweep`` aliases
    to a single ``(field_name, [raw value strings])`` pair.

    Thin, side-effect-free precedence resolution -- factored out of
    ``main()`` so it's unit-testable without constructing an
    ``argparse.Namespace`` or running the full CLI.

    Precedence: ``sweep`` > ``streak`` > ``knob`` > the
    ``VAD_LOW_FLOOR_STREAK`` default. argparse's mutually-exclusive group
    (see ``main()``) already guarantees at most one of ``knob``/``streak``/
    ``sweep`` is set on a real CLI invocation, so this ordering only
    matters for a caller (e.g. a test) that violates that invariant.
    """
    if sweep:
        return "VAD_LOW_FLOOR_STREAK", ["1", "2", "3"]
    if streak:
        return "VAD_LOW_FLOOR_STREAK", [str(s) for s in streak]
    if knob:
        return knob
    return "VAD_LOW_FLOOR_STREAK", [str(default_streak)]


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
            "hallucination fragments survive the gate for one or more "
            "values of a swept Config field (--knob)."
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
    knob_group = parser.add_mutually_exclusive_group()
    knob_group.add_argument(
        "--knob",
        type=_parse_knob_arg,
        default=None,
        metavar="FIELD=v1,v2,...",
        help=(
            "Mode (b) only: sweep any scalar scarecrow.config.Config field "
            "over one or more values (e.g. --knob "
            "VAD_LOW_FLOOR_STREAK=1,2,3 or --knob "
            "PDF_RENDER_TIMEOUT_SECONDS=0.001,1.0). Each value is coerced "
            "to the field's declared type (bool/int/float/str). More than "
            "one value prints a summary table. Defaults to "
            "VAD_LOW_FLOOR_STREAK at Config()'s own default when omitted "
            "and --streak/--sweep are not set."
        ),
    )
    knob_group.add_argument(
        "--streak",
        type=int,
        nargs="+",
        default=None,
        metavar="S",
        help=(
            "Deprecated alias for --knob VAD_LOW_FLOOR_STREAK=S1,S2,... -- "
            "one or more VAD_LOW_FLOOR_STREAK values to run against the "
            "corpus (e.g. --streak 1 2 3)."
        ),
    )
    knob_group.add_argument(
        "--sweep",
        action="store_true",
        help=(
            "Deprecated alias for --knob VAD_LOW_FLOOR_STREAK=1,2,3 "
            "(mode (b) convenience)."
        ),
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

    # mode == "b" -- resolve --knob, or the deprecated --streak/--sweep
    # aliases, down to a single (field_name, [raw value strings]) pair.
    field_name, raw_values = _resolve_knob_selection(
        knob=args.knob,
        streak=args.streak,
        sweep=args.sweep,
        default_streak=cfg.VAD_LOW_FLOOR_STREAK,
    )

    # Coerce (and thereby validate) every value UP FRONT, before any
    # corpus/replay/daemon work runs -- a typo in the Nth value of a sweep
    # must not waste an entire run on the first N-1 before failing.
    try:
        coerced_values = [_coerce_knob_value(field_name, v) for v in raw_values]
    except ValueError as exc:
        print(f"ERROR: {exc}")
        raise SystemExit(1) from None

    knob_totals: dict[object, int] = {}
    for raw_value, coerced_value in zip(raw_values, coerced_values, strict=True):
        # Type-validity was checked above; this catches RANGE-invalid values
        # that are type-valid but rejected by Config's own semantic
        # validators (e.g. VAD_LOW_FLOOR_STREAK=0 -- "must be a positive
        # integer") or by a broken/missing SCARECROW_<FIELD> env override
        # (_resolve_fresh_config_for_field's own round-trip assertion) --
        # same clean-ERROR-and-exit contract as the type-coercion loop
        # above, instead of an uncaught traceback mid-sweep.
        try:
            results = run_mode_b_for_knob(
                corpus_dir,
                resolved_labels,
                field_name,
                raw_value,
                verbose=args.verbose,
            )
        except (ValueError, AssertionError) as exc:
            print(f"ERROR: --knob {field_name}={raw_value!r}: {exc}")
            raise SystemExit(1) from None
        _print_report(
            results,
            title=f"Mode (b) VAD-gated report ({field_name}={raw_value})",
        )
        knob_totals[coerced_value] = sum(r.hallucinated_buffer_count for r in results)

    if len(raw_values) > 1:
        _print_sweep_table(field_name, knob_totals)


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

    speech_clips = [r for r in results if r.label == EXPECTED_SPEECH]
    if speech_clips:
        preserved = [r for r in speech_clips if r.speech_preserved]
        suppressed = [r for r in speech_clips if not r.speech_preserved]
        print(
            f"\nSpeech preservation (EXPECTED_SPEECH retention): "
            f"{len(preserved)}/{len(speech_clips)} clips had audio survive "
            "to submission"
        )
        # Retained-seconds / fraction per clip: the pass/fail boolean above
        # only trips on TOTAL suppression (see speech_preserved's
        # docstring) -- it can't see a lever that eats, say, half a
        # multi-utterance clip's audio while still submitting the rest.
        # These numbers are what A1.4/A1.5 need to threshold PARTIAL
        # speech loss, not just total loss. Plain arithmetic on data both
        # modes already collect (BufferResult.duration_seconds, set before
        # any daemon call) -- no WER pipeline required.
        print("  Per-clip retained audio:")
        for r in speech_clips:
            retained = r.submitted_audio_seconds
            frac = (retained / r.duration_seconds) if r.duration_seconds > 0 else 0.0
            print(
                f"    {r.filename}: {retained:.2f}s / {r.duration_seconds:.2f}s "
                f"retained ({frac:.0%})"
            )
        if suppressed:
            print(
                "  SUPPRESSED -- gate let ZERO audio through for these clips "
                "(possible real-speech loss):"
            )
            for r in suppressed:
                print(f"    - {r.filename}")


def _print_sweep_table(field_name: str, knob_totals: dict[object, int]) -> None:
    """Print the mode (b) knob-sweep summary table.

    Generalizes the original ``VAD_LOW_FLOOR_STREAK``-only table (Task
    A0.2, PM-4): the swept field's name becomes the column label, so the
    table reads correctly for any knob, not just the streak. Task C.5's
    A/B data and Task C.4's cross-check raw material -- the human
    orchestrator owns interpreting it, this just reports the numbers.

    Args:
        field_name: The swept ``Config`` field's name, used as the column
            label.
        knob_totals: Mapping of coerced knob value (e.g. ``2`` int or
            ``0.001`` float) to total hallucinated mic submissions across
            the whole corpus at that value.
    """
    print("\n" + "=" * 70)
    print(f"Mode (b) {field_name} sweep — hallucinated mic submissions")
    print("=" * 70)
    width = max(len(field_name), 10)
    print(f"{field_name:>{width}}  {'hallucinated submissions':>26}")
    for value in sorted(knob_totals):
        print(f"{value!s:>{width}}  {knob_totals[value]:>26}")


if __name__ == "__main__":
    main()
