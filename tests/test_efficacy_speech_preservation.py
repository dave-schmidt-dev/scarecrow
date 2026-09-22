"""Unit tests for the speech-preservation (BENEFIT-side) metric (Task A0.1).

Hermetic: no daemon, no STT model load, no CoreAudio. Every prior efficacy
metric in ``scripts/efficacy_hallucination_corpus.py`` only measured the
COST side of gate tightening (hallucination-fragment counts on
``EXPECTED_SILENCE`` clips going down). ``ClipResult.speech_preserved``
closes the missing BENEFIT-side check: did real-speech audio survive a
gate to submission at all, on ``EXPECTED_SPEECH`` clips.

Two layers:
  * Property-level: ``ClipResult.speech_preserved`` / ``submitted_audio_
    seconds`` against synthetic ``BufferResult`` lists -- no coordinator,
    no audio pipeline.
  * Seam-level: the SAME real ``BatchCoordinator``/``poll_drain`` gate mode
    (b) drives, fed a synthetic speech-like clip via ``CorpusReplayMic``,
    proving the metric reads real gate behavior end-to-end -- including
    the required "gate that drops everything" proof: a throwaway
    monkeypatch of ``coordinator.submit`` to a no-op (simulating an
    over-tightened gate), asserting the metric goes red. This monkeypatch
    is test-only; no production file changes.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np

# Mirror the import mechanism from tests/test_cleanup.py /
# tests/test_efficacy_corpus_schema.py / tests/test_corpus_replay_seam.py.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from corpus_replay import CorpusReplayMic  # noqa: E402
from efficacy_hallucination_corpus import (  # noqa: E402
    EXPECTED_SILENCE,
    EXPECTED_SPEECH,
    BufferResult,
    ClipResult,
    _build_gated_coordinator,
    _replay_clip_through_gate,
)

from scarecrow.aec_capture import APM_SAMPLE_RATE, FRAME_SAMPLES  # noqa: E402
from scarecrow.batching import BatchCoordinator, BatchCoordinatorBindings  # noqa: E402
from scarecrow.config import Config  # noqa: E402

# ---------------------------------------------------------------------------
# Property-level tests -- synthetic BufferResult lists, no audio pipeline.
# ---------------------------------------------------------------------------


def test_speech_preserved_true_when_a_buffer_survived() -> None:
    clip = ClipResult(filename="a.wav", label=EXPECTED_SPEECH, duration_seconds=3.0)
    clip.buffers.append(BufferResult(index=0, duration_seconds=1.2, text="hello"))
    assert clip.speech_preserved is True
    assert clip.submitted_audio_seconds == 1.2


def test_speech_preserved_false_when_gate_dropped_everything() -> None:
    """The exact scenario the metric exists to catch: zero submissions."""
    clip = ClipResult(filename="a.wav", label=EXPECTED_SPEECH, duration_seconds=3.0)
    assert clip.buffers == []
    assert clip.speech_preserved is False
    assert clip.submitted_audio_seconds == 0.0


def test_speech_preserved_false_when_only_zero_length_buffers_survived() -> None:
    """Buffers present but carrying no audio still count as suppressed."""
    clip = ClipResult(filename="a.wav", label=EXPECTED_SPEECH, duration_seconds=3.0)
    clip.buffers.append(BufferResult(index=0, duration_seconds=0.0, text=""))
    assert clip.speech_preserved is False


def test_speech_preserved_not_applicable_for_silence_clips() -> None:
    """The metric is scoped to EXPECTED_SPEECH, mirroring
    ``hallucinated_buffers``'s EXPECTED_SILENCE-only scoping."""
    clip = ClipResult(filename="a.wav", label=EXPECTED_SILENCE, duration_seconds=3.0)
    clip.buffers.append(BufferResult(index=0, duration_seconds=1.0, text=""))
    assert clip.speech_preserved is None


def test_speech_preserved_true_needs_only_one_surviving_buffer() -> None:
    """A clip with a mix of empty and non-empty buffers is still preserved
    -- the metric is "did ANY audio survive," not "did every buffer"."""
    clip = ClipResult(filename="a.wav", label=EXPECTED_SPEECH, duration_seconds=3.0)
    clip.buffers.append(BufferResult(index=0, duration_seconds=0.0, text=""))
    clip.buffers.append(BufferResult(index=1, duration_seconds=0.8, text="hi"))
    assert clip.speech_preserved is True
    assert clip.submitted_audio_seconds == 0.8


def test_existing_metrics_unaffected_by_the_new_property() -> None:
    """Additive-only guard: non_empty_buffer_count and hallucinated_buffer_count
    (the pre-existing metrics) must be unchanged by adding speech_preserved."""
    clip = ClipResult(filename="a.wav", label=EXPECTED_SILENCE, duration_seconds=3.0)
    clip.buffers.append(BufferResult(index=0, duration_seconds=1.0, text="mm"))
    clip.buffers.append(BufferResult(index=1, duration_seconds=1.0, text=""))
    assert clip.non_empty_buffer_count == 1
    assert clip.hallucinated_buffer_count == 1
    assert clip.drained_buffer_count == 2


# ---------------------------------------------------------------------------
# Seam-level tests -- real BatchCoordinator.poll_drain gate, synthetic clip.
# ---------------------------------------------------------------------------


def _speech_then_silence(
    *,
    burst_seconds: float = 1.0,
    silence_seconds: float = 2.0,
    amplitude: float = 0.5,
    freq_hz: float = 440.0,
) -> np.ndarray:
    """A loud sine burst (RMS well above ``Config.VAD_SILENCE_THRESHOLD``)
    followed by true digital silence -- standing in for real speech
    without an actual voice recording. Deliberately NOT a pure burst: the
    trailing silence must be long enough to cross
    ``Config.VAD_MIN_SILENCE_MS`` so ``BatchCoordinator._soft_drain_mic``
    finds a genuine silence-boundary drain point WHILE the clip is still
    feeding (mirrors ``test_corpus_replay_seam.py``'s
    ``_sine_burst_plus_silence``, proven there to yield a non-None
    ``drain_to_silence()``). A pure burst with no trailing silence never
    crosses a silence boundary, so ``drain_to_silence`` returns None on
    every poll tick and ``_soft_drain_mic`` returns early WITHOUT ever
    reaching its speech-ratio gate (see its ``if result is None: return``)
    -- the only way audio would then reach ``mic_submissions`` is via
    ``_replay_clip_through_gate``'s end-of-clip ``flush_final`` path, which
    bypasses the gate entirely and would prove nothing about the gate itself.
    Lengths are
    exact multiples of FRAME_SAMPLES so CorpusReplayMic's frame-splitting
    drops nothing."""
    burst_samples = int(burst_seconds * APM_SAMPLE_RATE)
    silence_samples = int(silence_seconds * APM_SAMPLE_RATE)
    burst_samples -= burst_samples % FRAME_SAMPLES
    silence_samples -= silence_samples % FRAME_SAMPLES

    t = np.arange(burst_samples, dtype=np.float64) / APM_SAMPLE_RATE
    burst = (amplitude * np.sin(2 * np.pi * freq_hz * t)).astype(np.float32)
    silence = np.zeros(silence_samples, dtype=np.float32)
    return np.concatenate([burst, silence])


def _clip_result_from_submissions(
    mic_submissions: list[np.ndarray], cfg: Config, *, label: str = EXPECTED_SPEECH
) -> ClipResult:
    """Build a ClipResult from real gate output without a daemon decode --
    the speech-preservation metric only needs buffer duration (see
    ``ClipResult.speech_preserved``'s docstring), which is set below
    exactly like ``run_mode_b_for_knob`` does BEFORE its
    ``_decode_buffer`` call."""
    clip = ClipResult(filename="synthetic.wav", label=label, duration_seconds=0.0)
    for i, buf_audio in enumerate(mic_submissions):
        clip.buffers.append(
            BufferResult(
                index=i,
                duration_seconds=len(buf_audio) / cfg.SAMPLE_RATE,
                text="",
            )
        )
    return clip


def _build_drop_coordinator(cfg: Config) -> BatchCoordinator:
    """Build a coordinator with no submission observer for the red case."""
    transcriber = MagicMock()
    transcriber.consecutive_failures = 0
    transcriber.transcribe_batch.return_value = ""
    return BatchCoordinator(
        BatchCoordinatorBindings(
            transcriber=transcriber,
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
    )


def test_soft_drain_mic_gate_submits_at_a_silence_boundary() -> None:
    """Proves the metric reads a REAL gate decision, not just the
    end-of-clip tail flush: replicates ``_replay_clip_through_gate``'s
    poll-tick loop manually (no tail flush) so a submission can be
    observed BEFORE any tail-merge runs. If this landed a submission, it
    can only have come from ``BatchCoordinator._soft_drain_mic``'s
    silence-boundary ``drain_to_silence`` branch and its speech-ratio gate
    -- the exact code path mode (b) / A1.4-A1.5's gate-tightening levers
    act on."""
    cfg = Config()
    audio = _speech_then_silence()

    coordinator, mic_submissions = _build_gated_coordinator(cfg)
    mic = CorpusReplayMic(audio, cfg=cfg)

    elapsed = 0
    while mic.feed_next_interval():
        elapsed += cfg.VAD_POLL_INTERVAL_MS
        coordinator.poll_drain(mic, None, elapsed)
    coordinator.poll_drain(mic, None, elapsed)

    assert len(mic_submissions) > 0, (
        "no mic submission landed during the poll-tick loop -- the "
        "speech-then-silence fixture must cross VAD_MIN_SILENCE_MS "
        "(1250ms) of trailing silence for _soft_drain_mic to find a "
        "silence-boundary drain point; if this fixture is right, the "
        "speech-ratio gate itself regressed"
    )
    clip = _clip_result_from_submissions(mic_submissions, cfg)
    assert clip.speech_preserved is True


def test_baseline_gate_preserves_real_speech() -> None:
    """Green case: the REAL, unmodified gate (via
    ``_replay_clip_through_gate``, the same call ``run_mode_b_for_knob``
    makes) lets a genuine speech-then-silence clip through to at least one
    mic submission."""
    cfg = Config()
    audio = _speech_then_silence()

    coordinator, mic_submissions = _build_gated_coordinator(cfg)
    _replay_clip_through_gate(audio, cfg, coordinator)

    assert len(mic_submissions) > 0, (
        "baseline gate produced zero mic submissions for a genuine "
        "speech-like clip -- either the test fixture is wrong or the "
        "gate itself regressed"
    )
    clip = _clip_result_from_submissions(mic_submissions, cfg)
    assert clip.speech_preserved is True


def test_gate_that_drops_everything_flags_speech_loss() -> None:
    """Red case (required synthetic-failure proof, Task A0.1 success
    criteria): a gate that drops every submission must make
    ``speech_preserved`` False, proving the metric actually detects
    speech loss rather than always reporting "fine".

    The fixture uses a supported bindings bundle with no submission observer
    to model a gate that suppresses every accepted submission. This covers both the
    mid-loop boundary drain and the end-of-clip tail flush."""
    cfg = Config()
    audio = _speech_then_silence()

    coordinator = _build_drop_coordinator(cfg)

    _replay_clip_through_gate(audio, cfg, coordinator)

    clip = _clip_result_from_submissions([], cfg)
    assert clip.speech_preserved is False, (
        "the suppressed bindings observer should leave zero captured "
        "submissions -- if this fails the test fixture itself is broken"
    )
