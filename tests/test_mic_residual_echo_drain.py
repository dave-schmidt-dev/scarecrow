"""Row 0t regression: residual speaker bleed must not reach the transcriber.

Background (TASKS.md row 0t, 2026-09-05). While system audio plays, AEC3
leaves a residual in the cleaned mic that sits well above the mic silence
threshold, so the mic VAD never found a pause, hard-drained every 30 s, and
Whisper turned 30 s of echo residue into "mm" / "yeah" / "yes". The fix
(``ResidualEchoReference``) scores each chunk by the energy NOT explained
by the far end. These tests replay synthetic sessions through the REAL
``BatchCoordinator`` mic gate (``poll_drain`` -> ``_soft_drain_mic``, via the
same headless seam ``scripts/efficacy_hallucination_corpus.py`` mode (b)
uses) and count what would have been submitted for transcription.

Everything here is synthetic. The far-end programme is the TTS fixture
``scripts/fixtures/aec-corpus/synthetic-speech-neutral.wav`` with 1.5 s
gaps between repeats (a podcast pausing between sentences); the residual is
that programme delayed by the 117 ms bulk delay measured on the real
session and scaled by a seeded per-100 ms leak drawn from the measured
0.03-0.37 range, plus -56 dBFS room noise (the measured quiet-room level).
Near-end speech is the same TTS fixture at -20 dBFS. No user audio is
checked in (see the fixtures README).
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from corpus_replay import load_corpus_clip  # noqa: E402
from efficacy_hallucination_corpus import _build_gated_coordinator  # noqa: E402

from scarecrow.aec_capture import APM_SAMPLE_RATE, FRAME_MS, FRAME_SAMPLES  # noqa: E402
from scarecrow.audio_util import (  # noqa: E402
    ChunkBuffer,
    ResidualEchoReference,
    frame_rms,
)
from scarecrow.config import Config  # noqa: E402

FIXTURE = (
    PROJECT_ROOT
    / "scripts"
    / "fixtures"
    / "aec-corpus"
    / "synthetic-speech-neutral.wav"
)

TIMELINE_S = 60.0
GAP_S = 1.5  # silence between far-end sentences: long enough for a 1250 ms pause
BULK_DELAY_MS = 117  # measured on session 2026-09-04_12-51-29
LEAK_RANGE = (0.03, 0.37)  # measured residual/far ratio, p10..p90, same session
LEAK_BLOCK_MS = 100
NOISE_RMS = 10 ** (-56 / 20)  # measured quiet-room level after AEC
FAR_RMS = 0.1  # -20 dBFS programme level
SPEECH_RMS = 0.1  # -20 dBFS near-end speech
# Where the near-end speaker talks over the bleed, in seconds.
SPEECH_WINDOWS_S = ((12.0, 20.0), (38.0, 46.0))
# A drain lands after the utterance ends plus the 1250 ms pause plus poll
# granularity; anything past this is not attributable to the utterance.
DRAIN_SLACK_S = 2.5


def _tts_track() -> np.ndarray:
    audio, sr = load_corpus_clip(FIXTURE)
    assert sr == APM_SAMPLE_RATE
    audio = audio.astype(np.float64)
    return audio / np.sqrt(np.mean(audio**2))  # unit RMS


def _n_samples(seconds: float) -> int:
    return round(seconds * APM_SAMPLE_RATE)


def _far_programme() -> np.ndarray:
    """TTS sentences at FAR_RMS with GAP_S of true silence between them."""
    sentence = _tts_track() * FAR_RMS
    unit = np.concatenate([sentence, np.zeros(_n_samples(GAP_S))])
    total = _n_samples(TIMELINE_S)
    reps = int(np.ceil(total / len(unit)))
    return np.tile(unit, reps)[:total]


def _residual_of(far: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """What AEC3 leaves behind: delayed far end times a slowly varying leak,
    plus room noise."""
    delayed = np.concatenate([np.zeros(_n_samples(BULK_DELAY_MS / 1000)), far])[
        : len(far)
    ]
    block = _n_samples(LEAK_BLOCK_MS / 1000)
    n_blocks = int(np.ceil(len(far) / block))
    leak = rng.uniform(*LEAK_RANGE, size=n_blocks)
    leak_env = np.repeat(leak, block)[: len(far)]
    noise = rng.normal(0.0, NOISE_RMS, size=len(far))
    return delayed * leak_env + noise


def _near_speech(windows: tuple[tuple[float, float], ...]) -> np.ndarray:
    track = np.zeros(_n_samples(TIMELINE_S))
    sentence = _tts_track() * SPEECH_RMS
    for start_s, end_s in windows:
        start, end = _n_samples(start_s), _n_samples(end_s)
        seg = np.tile(sentence, int(np.ceil((end - start) / len(sentence))))[
            : end - start
        ]
        track[start:end] += seg
    return track


def _score(
    cleaned: np.ndarray, far: np.ndarray, cfg: Config
) -> list[tuple[np.ndarray, float]]:
    """Mirror ``EchoCancelledCapture._process_frame``: one 10 ms frame at a
    time, energy = ResidualEchoReference.near_energy(cleaned_rms, far_rms)."""
    ref = ResidualEchoReference(
        leak_ratio=cfg.AEC_RESIDUAL_LEAK_RATIO,
        tail_chunks=max(1, round(cfg.AEC_RESIDUAL_TAIL_MS / FRAME_MS)),
    )
    frames = []
    for i in range(len(cleaned) // FRAME_SAMPLES):
        sl = slice(i * FRAME_SAMPLES, (i + 1) * FRAME_SAMPLES)
        near_f = cleaned[sl].astype(np.float32)
        energy = ref.near_energy(
            frame_rms(near_f), frame_rms(far[sl].astype(np.float32))
        )
        frames.append((near_f, energy))
    return frames


class _ScoredReplayMic:
    """Mic-slot stand-in: a real ChunkBuffer fed pre-scored frames, with the
    same ``drain_to_silence`` defaults ``EchoCancelledCapture`` applies."""

    def __init__(self, frames: list[tuple[np.ndarray, float]], cfg: Config) -> None:
        self._cfg = cfg
        self._frames = frames
        self._next = 0
        self._buffer = ChunkBuffer(
            APM_SAMPLE_RATE, APM_SAMPLE_RATE, input_format="float32"
        )

    def feed_next_interval(self) -> bool:
        n = max(1, round(self._cfg.VAD_POLL_INTERVAL_MS / FRAME_MS))
        if self._next >= len(self._frames):
            return False
        for frame, energy in self._frames[self._next : self._next + n]:
            self._buffer.append(frame, energy)
        self._next += n
        return True

    def drain_to_silence(
        self,
        silence_threshold: float | None = None,
        min_silence_ms: int | None = None,
        max_buffer_seconds: float | None = None,
    ):
        cfg = self._cfg
        return self._buffer.drain_to_silence(
            cfg.VAD_SILENCE_THRESHOLD
            if silence_threshold is None
            else silence_threshold,
            cfg.VAD_MIN_SILENCE_MS if min_silence_ms is None else min_silence_ms,
            cfg.VAD_MAX_BUFFER_SECONDS
            if max_buffer_seconds is None
            else max_buffer_seconds,
        )

    def drain_buffer_with_energies(self):
        return self._buffer.drain_buffer_with_energies()

    def drain_buffer(self):
        return self._buffer.drain_buffer()


def _replay(cleaned: np.ndarray, far: np.ndarray, cfg: Config) -> list[float]:
    """Drive the session through the real gate at the live poll cadence.
    Returns the elapsed time (s) of every mic submission."""
    coordinator, submissions = _build_gated_coordinator(cfg)
    mic = _ScoredReplayMic(_score(cleaned, far, cfg), cfg)
    stamps: list[float] = []
    elapsed = 0
    while mic.feed_next_interval():
        elapsed += cfg.VAD_POLL_INTERVAL_MS
        before = len(submissions)
        coordinator.poll_drain(mic, None, elapsed)
        stamps.extend([elapsed / 1000.0] * (len(submissions) - before))
    coordinator.poll_drain(mic, None, elapsed)
    stamps.extend([elapsed / 1000.0] * (len(submissions) - len(stamps)))
    return stamps


@pytest.fixture()
def rng() -> np.random.Generator:
    return np.random.default_rng(20260905)


def test_bleed_only_session_submits_nothing_with_the_discount(rng) -> None:
    """Nobody at the mic, podcast playing: zero submissions, so Whisper is
    never handed echo residue to hallucinate on."""
    far = _far_programme()
    cleaned = _residual_of(far, rng)
    assert _replay(cleaned, far, Config()) == []


def test_bleed_only_session_reproduces_the_bug_without_the_discount(rng) -> None:
    """Teeth for the test above: the identical session with the discount
    disabled (pre-0t scoring) DOES submit, which is the row 0t defect."""
    far = _far_programme()
    cleaned = _residual_of(far, rng)
    stamps = _replay(cleaned, far, Config(AEC_RESIDUAL_LEAK_RATIO=0.0))
    assert stamps, "pre-0t scoring should have submitted echo residue"


def test_quiet_room_without_system_audio_is_unchanged(rng) -> None:
    """No far end: every stored energy is exactly the cleaned RMS, and the
    room-noise-only session still submits nothing."""
    far = np.zeros(_n_samples(TIMELINE_S))
    cleaned = rng.normal(0.0, NOISE_RMS, size=len(far))
    cfg = Config()
    for frame, energy in _score(cleaned, far, cfg):
        assert energy == frame_rms(frame)
    assert _replay(cleaned, far, cfg) == []


def test_speech_over_bleed_submits_each_utterance_and_nothing_else(rng) -> None:
    """Someone talks twice while the podcast keeps playing: each utterance
    is submitted, and no submission falls outside an utterance window."""
    far = _far_programme()
    cleaned = _residual_of(far, rng) + _near_speech(SPEECH_WINDOWS_S)
    stamps = _replay(cleaned, far, Config())
    assert stamps, "near-end speech must still be transcribed"
    for stamp in stamps:
        assert any(
            start <= stamp <= end + DRAIN_SLACK_S for start, end in SPEECH_WINDOWS_S
        ), f"submission at {stamp:.2f}s is outside every speech window"
    for start, end in SPEECH_WINDOWS_S:
        assert any(start <= stamp <= end + DRAIN_SLACK_S for stamp in stamps), (
            f"utterance {start}-{end}s was never submitted"
        )


def test_owner_calibrated_ratio_preserves_quiet_double_talk() -> None:
    """Regression for the 2026-09-06 Mac acceptance failure.

    This models the measured distribution rather than only its median: the
    playback window has 12% residual peaks and the spoken window has 20%,
    straddling the production 15% speech-ratio gate. The old 0.5 discount
    zeros both profiles; 0.25 rejects playback and admits the spoken window
    through both the ratio and absolute-energy gates. A second profile models
    the owner's normal-distance speech: only 10% of frames survive the safe
    0.25 discount, but their mean adjusted energy clears the independently
    calibrated 0.002 absolute floor and rescues the utterance.
    """

    class OneDrainMic:
        def __init__(self, result):
            self.result = result

        def drain_to_silence(self, **_kwargs):
            result, self.result = self.result, None
            return result

    def scored_profile(*, peak_count: int, ratio: float, cleaned_peak: float = 0.04):
        far = np.full(100 * FRAME_SAMPLES, 0.1, dtype=np.float64)
        cleaned = np.full_like(far, 0.0017)
        for index in range(peak_count):
            start = index * FRAME_SAMPLES
            cleaned[start : start + FRAME_SAMPLES] = cleaned_peak
        frames = _score(cleaned, far, Config(AEC_RESIDUAL_LEAK_RATIO=ratio))
        return np.concatenate([frame for frame, _ in frames]), [
            energy for _, energy in frames
        ]

    coordinator, submissions = _build_gated_coordinator(Config())
    coordinator.poll_drain(
        OneDrainMic(scored_profile(peak_count=12, ratio=0.25)), None, elapsed=10
    )
    assert submissions == []
    coordinator.poll_drain(
        OneDrainMic(scored_profile(peak_count=20, ratio=0.25)), None, elapsed=20
    )
    assert len(submissions) == 1
    coordinator.poll_drain(
        OneDrainMic(scored_profile(peak_count=10, ratio=0.25, cleaned_peak=0.055)),
        None,
        elapsed=30,
    )
    assert len(submissions) == 2

    old, old_submissions = _build_gated_coordinator(Config(AEC_RESIDUAL_LEAK_RATIO=0.5))
    old.poll_drain(
        OneDrainMic(scored_profile(peak_count=20, ratio=0.5)), None, elapsed=20
    )
    assert old_submissions == []
