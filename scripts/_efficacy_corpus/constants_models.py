"""
Corpus path/label constants, retry/timeout tuning, and the per-buffer/per-clip result
dataclasses shared by both replay modes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_CORPUS_DIR = Path(".logs/aec-corpus")
LABELS_FILENAME = "labels.json"

# Checked-in synthetic plumbing fixture. The default remains the operator's
# local corpus path; use the fixture path explicitly for hermetic replay.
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
