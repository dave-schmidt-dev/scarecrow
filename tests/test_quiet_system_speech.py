"""Contract tests for quiet system speech admission and stage counters (Task 1.1).

Verifies noise-relative admission through the existing system drain/gate/submit
path on fixed synthetic fixtures:
- >=90% labeled quiet speech spans reach the submit boundary
- Zero silence-only fixture submissions
- Normal-speech submitted coverage matches the existing fixtures
- Raw audio bytes and archival WAV remain bit-identical (no gain modification)
- Malformed energies and gain never admit speech
- Fixed stationary-noise fixtures are rejected
- PM-8 device-refresh teardown policy is preserved (no forced residual recovery)
- Explicit stop, pause, rotation, and refresh lifecycle coverage
- A separate native harness test proves callback routing with a fixed fake RPC
- Content-free stage counters and rejection reasons are recorded
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from corpus_replay import CorpusReplaySysCapture, load_corpus_clip  # noqa: E402

import scarecrow.batch_policy.sys_and_gates as sys_gates  # noqa: E402
from scarecrow.batch_policy import BatchGatePolicy  # noqa: E402
from scarecrow.batching import BatchCoordinator, BatchCoordinatorBindings  # noqa: E402
from scarecrow.config import Config  # noqa: E402
from scarecrow.sys_audio import SystemAudioCapture  # noqa: E402

FIXTURES_DIR = PROJECT_ROOT / "scripts" / "fixtures"
AEC_DIR = FIXTURES_DIR / "aec-corpus"
ENRICHMENT_DIR = FIXTURES_DIR / "aec-corpus-enrichment"


def _make_coordinator(
    cfg: Config,
    submissions: list[tuple[str, np.ndarray, int]],
) -> BatchCoordinator:
    transcriber = MagicMock()
    transcriber.consecutive_failures = 0
    transcriber.transcribe_batch.return_value = "synthetic marker"

    bindings = BatchCoordinatorBindings(
        transcriber=transcriber,
        on_transcript=MagicMock(),
        on_warning=MagicMock(),
        on_error=MagicMock(),
        post_to_ui=lambda cb, *args, **kwargs: cb(*args, **kwargs),
        cfg=cfg,
        mic_muted=lambda: True,
        sys_muted=lambda: False,
        rotation_guard=lambda: False,
        on_status=MagicMock(),
        on_submit=lambda source, audio, elapsed: submissions.append(
            (source, audio, elapsed)
        ),
    )
    return BatchCoordinator(bindings)


def test_labeled_quiet_speech_spans_reach_submit() -> None:
    """At least 90% of labeled quiet synthetic spans reach the submit boundary."""
    cfg = Config()
    quiet_clips = [
        ENRICHMENT_DIR / "synthetic-enrichment-speech-quiet.wav",
        ENRICHMENT_DIR / "synthetic-enrichment-speech-quieter.wav",
    ]

    for clip_path in quiet_clips:
        audio, sample_rate = load_corpus_clip(clip_path)
        total_duration = len(audio) / sample_rate

        submissions: list[tuple[str, np.ndarray, int]] = []
        coordinator = _make_coordinator(cfg, submissions)

        cap = CorpusReplaySysCapture(clip_path, cfg=cfg, preload=False)
        for _ in range(len(cap._frames)):
            cap.feed_next_interval()
            coordinator.poll_drain(None, cap, 100)
        coordinator.flush_final(None, cap)

        submitted_samples = sum(len(a) for _, a, _ in submissions)
        submitted_duration = submitted_samples / sample_rate

        # Coverage requirement: >=90% labeled quiet-speech spans are submitted.
        ratio = submitted_duration / total_duration
        assert ratio >= 0.90, (
            f"{clip_path.name}: expected >= 90% submitted audio, got {ratio:.1%} "
            f"({submitted_duration:.2f}s / {total_duration:.2f}s)"
        )


def test_silence_only_fixtures_submit_zero_jobs() -> None:
    """Silence-only fixtures produce exactly zero submissions."""
    cfg = Config()
    silence_clips = [
        AEC_DIR / "synthetic-silence-steady.wav",
        AEC_DIR / "synthetic-silence-pulsed.wav",
        ENRICHMENT_DIR / "synthetic-enrichment-silence-steady-gain.wav",
        ENRICHMENT_DIR / "synthetic-enrichment-silence-pulsed-segment.wav",
    ]

    for clip_path in silence_clips:
        submissions: list[tuple[str, np.ndarray, int]] = []
        coordinator = _make_coordinator(cfg, submissions)

        cap = CorpusReplaySysCapture(clip_path, cfg=cfg, preload=False)
        for _ in range(len(cap._frames)):
            cap.feed_next_interval()
            coordinator.poll_drain(None, cap, 100)
        coordinator.flush_final(None, cap)

        assert len(submissions) == 0, (
            f"{clip_path.name} submitted {len(submissions)} jobs, expected 0"
        )


def _legacy_normal_submissions(clip_path: Path, cfg: Config) -> list[np.ndarray]:
    """Replay the pre-change 0.010 poll drain and unfiltered final tail."""
    cap = CorpusReplaySysCapture(clip_path, cfg=cfg, preload=False)
    submitted: list[np.ndarray] = []
    for _ in cap._frames:
        cap.feed_next_interval()
        result = cap.drain_to_silence(
            silence_threshold=0.010,
            min_silence_ms=cfg.SYS_VAD_MIN_SILENCE_MS,
            max_buffer_seconds=cfg.SYS_VAD_MAX_BUFFER_SECONDS,
            min_buffer_seconds=cfg.SYS_VAD_MIN_BUFFER_SECONDS,
        )
        if result is not None:
            audio, energies = result
            profile = BatchGatePolicy.profile(
                energies,
                threshold=0.010,
                minimum_ratio=cfg.SYS_VAD_MIN_SPEECH_RATIO,
            )
            if profile is None or profile.accepted:
                submitted.append(audio)
    final_audio = cap.drain_buffer()
    if final_audio is not None and len(final_audio) > 0:
        submitted.append(final_audio)
    return submitted


def test_normal_speech_submissions_match_baseline() -> None:
    """Normal fixtures retain the pre-change batch boundaries and PCM."""
    cfg = Config()
    normal_clips = [
        AEC_DIR / "synthetic-speech-neutral.wav",
        ENRICHMENT_DIR / "synthetic-enrichment-speech-segment.wav",
    ]

    for clip_path in normal_clips:
        audio, sample_rate = load_corpus_clip(clip_path)
        total_duration = len(audio) / sample_rate

        submissions: list[tuple[str, np.ndarray, int]] = []
        coordinator = _make_coordinator(cfg, submissions)
        expected_submissions = _legacy_normal_submissions(clip_path, cfg)

        cap = CorpusReplaySysCapture(clip_path, cfg=cfg, preload=False)
        for _ in range(len(cap._frames)):
            cap.feed_next_interval()
            coordinator.poll_drain(None, cap, 100)
        coordinator.flush_final(None, cap)

        submitted_samples = sum(len(a) for _, a, _ in submissions)
        submitted_duration = submitted_samples / sample_rate
        assert submitted_duration / total_duration >= 0.90
        actual_submissions = [audio for _, audio, _ in submissions]
        assert len(actual_submissions) == len(expected_submissions)
        for actual, expected in zip(
            actual_submissions, expected_submissions, strict=True
        ):
            np.testing.assert_array_equal(actual, expected)
        coordinator.shutdown(wait=True)


def test_raw_audio_bytes_unchanged(tmp_path: Path) -> None:
    """Archival WAV and buffer maintain raw byte fidelity without gain mutation."""
    from unittest.mock import patch

    out_path = tmp_path / "audio_sys.wav"
    mock_file = MagicMock()
    with patch("soundfile.SoundFile", return_value=mock_file):
        capture = SystemAudioCapture(out_path, sample_rate=48000)
        capture._gain = 3.5  # Non-unity display gain
        raw_int16 = np.array([1000, -2000, 3000, -4000], dtype=np.int16)
        raw_float = raw_int16.astype(np.float32) / 32768.0

        capture.start()
        capture.ingest_frames(raw_float)
        capture.stop()

        assert mock_file.write.call_count >= 1
        written = mock_file.write.call_args[0][0]
        # Written archival audio must match raw_int16 exactly, NOT multiplied by 3.5
        assert np.array_equal(written[: len(raw_int16)], raw_int16)


def test_malformed_energies_and_gain_never_admit_speech() -> None:
    """Malformed energies (empty, NaN, Inf, negative, all zero) and gain never admit."""
    cfg = Config()
    coordinator = BatchCoordinator(
        BatchCoordinatorBindings(
            transcriber=MagicMock(),
            on_transcript=MagicMock(),
            on_warning=MagicMock(),
            on_error=MagicMock(),
            post_to_ui=MagicMock(),
            cfg=cfg,
            mic_muted=lambda: True,
            sys_muted=lambda: False,
            rotation_guard=lambda: False,
        )
    )
    impl = coordinator._impl
    policy = impl._gate_policy

    # Empty
    assert policy.system_accepts([], cfg) is False
    assert policy.system_profile([], cfg).rejection_reason == "malformed_empty"

    # NaN / Inf / Negative
    for bad in [[float("nan"), 0.005], [float("inf"), 0.005], [-0.002, 0.005]]:
        assert policy.system_accepts(bad, cfg) is False
        assert (
            policy.system_profile(bad, cfg).rejection_reason
            == "malformed_non_finite_or_negative"
        )

    # All-zero
    assert policy.system_accepts([0.0, 0.0, 0.0], cfg) is False
    assert policy.system_profile([0.0, 0.0, 0.0], cfg).rejection_reason == "all_zero"

    # Invalid gain
    for bad_gain in [-1.0, 0.0, float("nan"), float("inf")]:
        eval_g = policy.system_profile([0.005] * 10, cfg, gain=bad_gain)
        assert eval_g.accepted is False
        assert eval_g.rejection_reason == "invalid_gain"

    # Exercise the production force-flush helper: empty metadata and malformed
    # configured gain must fail closed at dispatch, not only in the pure policy.
    audio = np.ones(32000, dtype=np.float32)
    assert impl._sys_gate_helper(audio, [], elapsed=10) is None
    assert impl.sys_rejection_reasons["malformed_empty"] == 1
    cfg.SYS_GAIN = float("nan")
    assert impl._sys_gate_helper(audio, [0.005] * 10, elapsed=20) is None
    assert impl.sys_rejection_reasons["invalid_gain"] == 1


def test_signal_gate_status_is_rate_limited_and_silence_stays_quiet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only signal-like rejections warn, at most once per minute."""
    cfg = Config()
    submissions: list[tuple[str, np.ndarray, int]] = []
    coordinator = _make_coordinator(cfg, submissions)
    impl = coordinator._impl
    status = impl._bindings.on_status
    ticks = iter((100.0, 101.0, 161.0))
    monkeypatch.setattr(
        sys_gates,
        "time",
        SimpleNamespace(monotonic=lambda: next(ticks)),
    )

    class FixedEnergyCapture:
        buffer_seconds = 0.0

        def __init__(self, energies: list[float]) -> None:
            self.energies = energies

        def drain_to_silence(self, **_kwargs):
            return np.ones(32000, dtype=np.float32), self.energies

    coordinator.poll_drain(None, FixedEnergyCapture([0.0] * 20), elapsed=100)
    assert status.call_count == 0

    coordinator.poll_drain(None, FixedEnergyCapture([0.004] * 20), elapsed=200)
    coordinator.poll_drain(
        None,
        FixedEnergyCapture([0.02, *([0.0] * 99)]),
        elapsed=300,
    )
    assert status.call_count == 1
    assert "1 signal window" in status.call_args.args[0]

    coordinator.poll_drain(None, FixedEnergyCapture([0.004] * 20), elapsed=400)
    assert status.call_count == 2
    assert "3 signal windows" in status.call_args.args[0]
    coordinator.shutdown(wait=True)


def test_missing_energy_snapshot_seam_logs_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Capture wrappers without the energy seam use one quiet debug notice."""
    cfg = Config()
    submissions: list[tuple[str, np.ndarray, int]] = []
    coordinator = _make_coordinator(cfg, submissions)
    impl = coordinator._impl

    class WrappedCapture:
        buffer_seconds = 0.0

        def __init__(self) -> None:
            self.thresholds: list[float] = []

        def drain_to_silence(self, **_kwargs):
            self.thresholds.append(_kwargs["silence_threshold"])
            return np.ones(32000, dtype=np.float32), [0.0] * 20

    capture = WrappedCapture()
    with caplog.at_level("DEBUG", logger="scarecrow.batch_policy"):
        coordinator.poll_drain(None, capture, elapsed=100)
        coordinator.poll_drain(None, capture, elapsed=200)

    snapshot_messages = [
        record.message
        for record in caplog.records
        if "lacks an energy snapshot seam" in record.message
    ]
    assert len(snapshot_messages) == 1
    assert capture.thresholds == [cfg.SYS_VAD_SILENCE_THRESHOLD] * 2
    assert impl._bindings.on_status.call_count == 0
    coordinator.shutdown(wait=True)


def test_stationary_noise_rejection() -> None:
    """Stationary noise across multiple RMS levels submits zero jobs."""
    cfg = Config()
    for n_rms in [0.0005, 0.0010, 0.0020, 0.0030, 0.0050]:
        np.random.seed(42)
        noise = np.random.normal(0, n_rms, 16000 * 6).astype(np.float32)

        submissions: list[tuple[str, np.ndarray, int]] = []
        coordinator = _make_coordinator(cfg, submissions)

        cap = CorpusReplaySysCapture(noise, cfg=cfg, preload=False)
        for _ in range(len(cap._frames)):
            cap.feed_next_interval()
            coordinator.poll_drain(None, cap, 100)
        coordinator.flush_final(None, cap)

        assert len(submissions) == 0, (
            f"noise_rms={n_rms} produced {len(submissions)} submissions"
        )


def test_synthetic_music_like_fixture_is_rejected() -> None:
    """A bounded, sustained multi-tone proxy is not admitted as speech."""
    cfg = Config()
    sample_rate = 16000
    t = np.arange(sample_rate * 6, dtype=np.float32) / sample_rate
    envelope = 1.0 + 0.2 * np.sin(2 * np.pi * 0.5 * t)
    tones = (
        np.sin(2 * np.pi * 220.0 * t)
        + np.sin(2 * np.pi * 277.0 * t)
        + np.sin(2 * np.pi * 330.0 * t)
    ) / 3.0
    music_like = (0.004 * envelope * tones).astype(np.float32)

    submissions: list[tuple[str, np.ndarray, int]] = []
    coordinator = _make_coordinator(cfg, submissions)
    impl = coordinator._impl
    cap = CorpusReplaySysCapture(music_like, cfg=cfg, preload=False)
    for _ in range(len(cap._frames)):
        cap.feed_next_interval()
        coordinator.poll_drain(None, cap, 100)
    coordinator.flush_final(None, cap)

    assert submissions == []
    assert impl.sys_rejection_reasons.get("stationary_noise", 0) > 0
    coordinator.shutdown(wait=True)


def test_content_free_stage_counters_and_reasons() -> None:
    """Stage counters record content-free counts and rejection reasons."""
    cfg = Config()
    submissions: list[tuple[str, np.ndarray, int]] = []
    coordinator = _make_coordinator(cfg, submissions)
    impl = coordinator._impl

    assert impl.sys_stage_counters["drained"] == 0
    assert impl.sys_stage_counters["submitted"] == 0

    # Feed silence clip: increments drained, gate_evaluated, gate_rejected
    silence_path = AEC_DIR / "synthetic-silence-steady.wav"
    cap_silence = CorpusReplaySysCapture(silence_path, cfg=cfg, preload=False)
    for _ in range(len(cap_silence._frames)):
        cap_silence.feed_next_interval()
        coordinator.poll_drain(None, cap_silence, 100)

    assert impl.sys_stage_counters["drained"] > 0
    assert impl.sys_stage_counters["gate_rejected"] > 0
    assert impl.sys_stage_counters["submitted"] == 0
    assert "below_silence_floor" in impl.sys_rejection_reasons

    # Feed quiet speech clip: increments gate_accepted and submitted
    speech_path = ENRICHMENT_DIR / "synthetic-enrichment-speech-quiet.wav"
    cap_speech = CorpusReplaySysCapture(speech_path, cfg=cfg, preload=False)
    for _ in range(len(cap_speech._frames)):
        cap_speech.feed_next_interval()
        coordinator.poll_drain(None, cap_speech, 100)

    assert impl.sys_stage_counters["gate_accepted"] > 0
    assert impl.sys_stage_counters["submitted"] > 0


def test_submitted_counter_only_counts_successful_job_admission() -> None:
    """A positive gate decision rejected by the job owner is not submitted."""
    cfg = Config()
    submissions: list[tuple[str, np.ndarray, int]] = []
    coordinator = _make_coordinator(cfg, submissions)
    impl = coordinator._impl
    t = np.arange(20_800, dtype=np.float32) / 16000.0
    speech = 0.004 * np.sin(2 * np.pi * 300.0 * t)
    audio = np.concatenate([speech, np.zeros(20_800, dtype=np.float32)])
    cap = CorpusReplaySysCapture(audio, cfg=cfg, preload=True)

    def reject_submit(*_args, **_kwargs):
        return False

    impl._submit_drain = reject_submit
    assert impl._soft_drain_sys(cap, elapsed=2600) is True
    assert impl.sys_stage_counters["gate_accepted"] == 1
    assert impl.sys_stage_counters["submitted"] == 0
    assert impl.sys_stage_counters["submit_rejected"] == 1
    assert submissions == []
    coordinator.shutdown(wait=True)


def test_sys_dispatch_fails_closed_on_empty_energy_metadata_and_bad_gain() -> None:
    """The actual soft-drain dispatcher rejects missing energies and bad gain."""
    cfg = Config()
    submissions: list[tuple[str, np.ndarray, int]] = []
    coordinator = _make_coordinator(cfg, submissions)
    impl = coordinator._impl

    class MissingEnergyCapture:
        buffer_seconds = 0.0

        def drain_to_silence(self, **_kwargs):
            return np.ones(32000, dtype=np.float32), []

    coordinator.poll_drain(None, MissingEnergyCapture(), elapsed=100)
    assert impl.sys_rejection_reasons["malformed_empty"] == 1
    assert impl.sys_stage_counters["submitted"] == 0

    # Malformed values must fail closed through the dispatcher and its
    # rejection logger without being re-evaluated by diagnostic formatting.
    for malformed in ([0.01, "bad"], [0.01, True]):

        class MalformedEnergyCapture:
            buffer_seconds = 0.0

            def drain_to_silence(self, _energies=malformed, **_kwargs):
                return np.ones(32000, dtype=np.float32), _energies

        coordinator.poll_drain(None, MalformedEnergyCapture(), elapsed=100)

    assert impl.sys_rejection_reasons["malformed_non_finite_or_negative"] == 2
    assert impl.sys_stage_counters["submitted"] == 0

    cfg.SYS_GAIN = float("nan")
    t = np.arange(20_800, dtype=np.float32) / 16000.0
    speech = 0.004 * np.sin(2 * np.pi * 300.0 * t)
    audio = np.concatenate([speech, np.zeros(20_800, dtype=np.float32)])
    cap = CorpusReplaySysCapture(audio, cfg=cfg, preload=True)
    coordinator.poll_drain(None, cap, elapsed=2600)
    assert impl.sys_rejection_reasons["invalid_gain"] == 1
    assert impl.sys_stage_counters["submitted"] == 0
    assert submissions == []
    coordinator.shutdown(wait=True)


def _legacy_refresh_observation(
    audio: np.ndarray, cfg: Config
) -> tuple[list[np.ndarray], float, list[str]]:
    """Small pre-change oracle for PM-8's fixed threshold, gate and residual warning."""
    cap = CorpusReplaySysCapture(audio, cfg=cfg, preload=True)
    result = cap.drain_to_silence(
        silence_threshold=0.010,
        min_silence_ms=cfg.SYS_VAD_MIN_SILENCE_MS,
        max_buffer_seconds=cfg.SYS_VAD_MAX_BUFFER_SECONDS,
        min_buffer_seconds=cfg.SYS_VAD_MIN_BUFFER_SECONDS,
    )
    submitted: list[np.ndarray] = []
    if result is not None:
        drained, energies = result
        profile = BatchGatePolicy.profile(
            energies,
            threshold=0.010,
            minimum_ratio=cfg.SYS_VAD_MIN_SPEECH_RATIO,
        )
        if profile is None or profile.accepted:
            submitted.append(drained)
    residual = cap.buffer_seconds
    warnings = []
    if residual >= cfg.SYS_VAD_MIN_BUFFER_SECONDS:
        warnings.append(
            f"Dropped ~{residual:.1f}s of in-progress system audio at device "
            "refresh (no silence boundary to transcribe on)"
        )
    return submitted, residual, warnings


@pytest.mark.parametrize("kind", ["quiet", "normal_boundary", "normal_residual"])
def test_pm8_refresh_behavior_matches_previous_boundary_gate_and_warning(
    kind: str,
) -> None:
    """Quiet, normal and residual refresh behavior matches its pre-change oracle."""
    cfg = Config()
    if kind == "quiet":
        audio = np.full(40_000, 0.004, dtype=np.float32)
    elif kind == "normal_boundary":
        t = np.arange(20_800, dtype=np.float32) / 16000.0
        speech = 0.04 * np.sin(2 * np.pi * 300.0 * t)
        audio = np.concatenate([speech, np.zeros(20_800, dtype=np.float32)])
    else:
        t = np.arange(40_000, dtype=np.float32) / 16000.0
        audio = (0.05 * np.sin(2 * np.pi * 300.0 * t)).astype(np.float32)

    expected_submissions, expected_residual, expected_warnings = (
        _legacy_refresh_observation(audio, cfg)
    )
    submissions: list[tuple[str, np.ndarray, int]] = []
    coordinator = _make_coordinator(cfg, submissions)
    impl = coordinator._impl
    cap = CorpusReplaySysCapture(audio, cfg=cfg, preload=True)
    observed_thresholds: list[float] = []
    original_drain = cap.drain_to_silence_with_spans

    def record_threshold(**kwargs):
        observed_thresholds.append(kwargs["silence_threshold"])
        return original_drain(**kwargs)

    cap.drain_to_silence_with_spans = record_threshold
    impl._drain_sys_before_teardown(cap, elapsed=2500)

    actual_submissions = [submitted for _, submitted, _ in submissions]
    assert observed_thresholds == [cfg.SYS_VAD_REFRESH_SILENCE_THRESHOLD]
    assert len(actual_submissions) == len(expected_submissions)
    for actual, expected in zip(actual_submissions, expected_submissions, strict=True):
        np.testing.assert_array_equal(actual, expected)
    assert cap.buffer_seconds == pytest.approx(expected_residual)
    warning_calls = impl._bindings.on_warning.call_args_list
    assert [call.args[0] for call in warning_calls] == expected_warnings
    if expected_warnings:
        assert warning_calls[0].kwargs == {"dedup_key": "sys-drop-refresh"}

    coordinator.shutdown(wait=True)


def test_lifecycle_pause_stop_rotation() -> None:
    """Explicit pause, stop, and rotation transitions preserve capture integrity."""
    cfg = Config()
    submissions: list[tuple[str, np.ndarray, int]] = []
    coordinator = _make_coordinator(cfg, submissions)

    speech_path = ENRICHMENT_DIR / "synthetic-enrichment-speech-quieter.wav"
    cap = CorpusReplaySysCapture(speech_path, cfg=cfg, preload=False)

    # 1. Feed some frames then pause
    for _ in range(15):
        cap.feed_next_interval()
    coordinator.pause_drain(None, cap, elapsed=1500)
    # Pause drains accumulated speech
    assert len(submissions) >= 1

    # 2. Segment rotation boundary drain
    for _ in range(15):
        cap.feed_next_interval()
    coordinator.boundary_drain(None, cap, elapsed=3000)

    # 3. Feed remaining frames and final flush at stop
    while cap.feed_next_interval():
        pass
    coordinator.flush_final(None, cap)
    submitted_samples = sum(len(a) for _, a, _ in submissions)
    total_audio, _sample_rate = load_corpus_clip(speech_path)
    assert submitted_samples / len(total_audio) >= 0.90
