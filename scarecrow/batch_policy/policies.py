"""
Pure VAD/window/breaker policy value objects (no executor state), plus the module logger
the drain mixins share.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from numbers import Real
from typing import Any

from scarecrow.config import DEFAULT_VAD_NOISE_MULTIPLIER

log = logging.getLogger("scarecrow.batch_policy")


@dataclass(slots=True)
class BatchWindowPolicy:
    """Track source window boundaries and preserve read/swap semantics."""

    mic_start: int = 0
    sys_start: int = 0

    def reset(self, elapsed: int) -> None:
        self.mic_start = elapsed
        self.sys_start = elapsed

    def reset_mic(self, elapsed: int) -> None:
        self.mic_start = elapsed

    def swap(self, source: str, elapsed: int) -> int:
        if source == "mic":
            old = self.mic_start
            self.mic_start = elapsed
            return old
        old = self.sys_start
        self.sys_start = elapsed
        return old


@dataclass(slots=True)
class BatchCircuitBreakerPolicy:
    """Half-open retry policy for consecutive transcription failures."""

    cooldown_start: float = 60.0
    cooldown_max: float = 300.0
    opened_at: float | None = None
    cooldown: float = 60.0
    probe_inflight: bool = False
    shown: bool = False

    def admit(
        self,
        now: float,
        consecutive_failures: int,
        *,
        on_open: Callable[[], None],
    ) -> bool:
        if self.opened_at is None:
            self.opened_at = now
            self.cooldown = self.cooldown_start
            if not self.shown:
                self.shown = True
                on_open()
            return False
        if self.probe_inflight:
            return False
        if now - self.opened_at < self.cooldown:
            return False
        self.probe_inflight = True
        return True

    def settle(
        self,
        now: float,
        consecutive_failures: int,
        *,
        on_restored: Callable[[], None],
    ) -> None:
        self.probe_inflight = False
        if consecutive_failures == 0:
            self.opened_at = None
            self.cooldown = self.cooldown_start
            self.shown = False
            on_restored()
            return
        self.opened_at = now
        self.cooldown = min(self.cooldown * 2, self.cooldown_max)


@dataclass(frozen=True, slots=True)
class BatchSpeechProfile:
    """Pure VAD measurements used by the mic and system gates."""

    speech_ratio: float
    mean_energy: float
    accepted: bool


@dataclass(frozen=True, slots=True)
class SysGateEvaluation:
    """Detailed sys gate decision with content-free diagnostic reasons."""

    profile: BatchSpeechProfile | None
    accepted: bool
    rejection_reason: str | None
    threshold: float
    noise_floor: float


@dataclass(frozen=True, slots=True)
class BatchMicDrainEnergySummary:
    """Content-free measurements for one silence-bounded mic drain."""

    chunk_count: int
    mean_adjusted_energy: float
    max_adjusted_energy: float
    below_silence_fraction: float
    longest_below_silence_ms: float
    primary_speech_fraction: float
    low_floor_fraction: float


class BatchGatePolicy:
    """Evaluate VAD and absolute-energy gates without owning capture state."""

    _SYS_EMPTY_NOISE_FLOOR = 0.0008
    _SYS_NOISE_MULTIPLIER = DEFAULT_VAD_NOISE_MULTIPLIER
    _SYS_ABSOLUTE_SILENCE_FLOOR = 0.0010
    # Fixed synthetic 100 ms fixtures separate the music-like proxy (<2) from
    # labeled quiet speech (>2); this is not a physical-audio qualification.
    _SYS_STATIONARY_RATIO = 2.0

    @staticmethod
    def profile(
        energies: list[float], *, threshold: float, minimum_ratio: float
    ) -> BatchSpeechProfile | None:
        if not energies:
            return None
        floor = threshold * 0.5
        ratio = sum(energy >= floor for energy in energies) / len(energies)
        mean = sum(energies) / len(energies)
        return BatchSpeechProfile(ratio, mean, ratio >= minimum_ratio)

    @staticmethod
    def estimate_noise_floor(energies: Sequence[object]) -> float:
        """Estimate baseline noise floor from the 10th percentile of valid energies."""
        valid = [
            float(e)
            for e in energies
            if isinstance(e, Real)
            and not isinstance(e, bool)
            and math.isfinite(float(e))
            and e >= 0.0
        ]
        if not valid:
            return BatchGatePolicy._SYS_EMPTY_NOISE_FLOOR
        sorted_e = sorted(valid)
        return float(sorted_e[len(sorted_e) // 10])

    @classmethod
    def system_threshold(
        cls,
        energies: Sequence[object] | None,
        cfg: Any,
    ) -> float:
        """Bounded noise-relative threshold for system audio."""
        base_threshold = getattr(cfg, "SYS_VAD_SILENCE_THRESHOLD", 0.002)
        max_threshold = getattr(cfg, "SYS_VAD_MAX_THRESHOLD", 0.010)
        return cls.noise_relative_threshold(
            energies, base_threshold, max_threshold, cls._SYS_NOISE_MULTIPLIER
        )

    @classmethod
    def noise_relative_threshold(
        cls,
        energies: Sequence[object] | None,
        base_threshold: float,
        max_threshold: float,
        multiplier: float,
    ) -> float:
        """Bound the noise-relative silence threshold for either capture path."""
        if energies is None or len(energies) == 0:
            return base_threshold
        noise = cls.estimate_noise_floor(energies)
        return max(
            base_threshold,
            min(max_threshold, noise * multiplier),
        )

    def system_profile(
        self,
        energies: Sequence[object] | None,
        cfg: Any,
        *,
        threshold: float | None = None,
        gain: float | None = None,
        refresh_compat: bool = False,
    ) -> SysGateEvaluation:
        """Evaluate sys admission, optionally preserving the PM-8 refresh gate.

        ``gain`` is validated as capture configuration, but does not scale
        pre-gain energy measurements. Refresh compatibility retains the old
        boundary and speech-ratio decision for valid metadata; malformed
        energies and gain still fail closed.
        """
        if energies is None or len(energies) == 0:
            return SysGateEvaluation(None, False, "malformed_empty", 0.0, 0.0)
        if gain is None:
            gain = getattr(cfg, "SYS_GAIN", 1.0)
        if (
            not isinstance(gain, Real)
            or isinstance(gain, bool)
            or not math.isfinite(float(gain))
            or gain <= 0.0
        ):
            return SysGateEvaluation(None, False, "invalid_gain", 0.0, 0.0)
        for e in energies:
            if (
                not isinstance(e, Real)
                or isinstance(e, bool)
                or not math.isfinite(float(e))
                or e < 0.0
            ):
                return SysGateEvaluation(
                    None, False, "malformed_non_finite_or_negative", 0.0, 0.0
                )
        energies = tuple(float(e) for e in energies)
        max_e = max(energies)
        if max_e == 0.0:
            return SysGateEvaluation(None, False, "all_zero", 0.0, 0.0)

        if not refresh_compat and max_e < self._SYS_ABSOLUTE_SILENCE_FLOOR:
            return SysGateEvaluation(None, False, "below_silence_floor", 0.0, max_e)

        max_stationary = getattr(cfg, "SYS_VAD_MAX_STATIONARY_ENERGY", 0.010)
        min_e = min(energies)
        if not refresh_compat and max_e < max_stationary:
            ratio = max_e / (min_e + 1e-6)
            if ratio < self._SYS_STATIONARY_RATIO:
                return SysGateEvaluation(None, False, "stationary_noise", 0.0, min_e)

        noise_floor = self.estimate_noise_floor(energies)
        if threshold is not None:
            effective_threshold = threshold
        elif refresh_compat:
            effective_threshold = getattr(
                cfg, "SYS_VAD_REFRESH_SILENCE_THRESHOLD", 0.01
            )
        else:
            effective_threshold = self.system_threshold(energies, cfg)
        if (
            not isinstance(effective_threshold, Real)
            or isinstance(effective_threshold, bool)
            or not math.isfinite(float(effective_threshold))
            or effective_threshold < 0.0
        ):
            return SysGateEvaluation(None, False, "invalid_threshold", 0.0, noise_floor)
        effective_threshold = float(effective_threshold)
        min_ratio = getattr(cfg, "SYS_VAD_MIN_SPEECH_RATIO", 0.05)
        prof = self.profile(
            energies, threshold=effective_threshold, minimum_ratio=min_ratio
        )
        if prof is None or not prof.accepted:
            return SysGateEvaluation(
                prof, False, "low_speech_ratio", effective_threshold, noise_floor
            )

        return SysGateEvaluation(prof, True, None, effective_threshold, noise_floor)

    def system_accepts(self, energies: Sequence[object] | None, cfg: Any) -> bool:
        return self.system_profile(energies, cfg).accepted

    def mic_profile(self, energies: list[float], cfg: Any) -> BatchSpeechProfile | None:
        return self.profile(
            energies,
            threshold=cfg.VAD_SILENCE_THRESHOLD,
            minimum_ratio=cfg.VAD_MIN_SPEECH_RATIO,
        )

    def mic_low_floor_profile(
        self, energies: list[float], cfg: Any
    ) -> tuple[BatchSpeechProfile | None, float, bool]:
        """Return primary profile, low-floor ratio, and burst-rescue state."""
        profile = self.mic_profile(energies, cfg)
        if not energies:
            return profile, 0.0, False
        low_floor = cfg.VAD_SILENCE_THRESHOLD * 0.15
        low_ratio = sum(energy >= low_floor for energy in energies) / len(energies)
        high_rescue = (
            cfg.VAD_MIC_ABS_ENERGY_FLOOR > 0.0
            and profile is not None
            and profile.mean_energy >= cfg.VAD_MIC_ABS_ENERGY_FLOOR
        )
        return profile, low_ratio, high_rescue

    @staticmethod
    def mic_drain_energy_summary(
        energies: list[float], *, threshold: float, window_seconds: float
    ) -> BatchMicDrainEnergySummary:
        """Summarize adjusted VAD energies without retaining audio content."""
        chunk_count = len(energies)
        if not chunk_count:
            return BatchMicDrainEnergySummary(0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)

        below = [energy < threshold for energy in energies]
        longest_run = 0
        current_run = 0
        for is_below in below:
            if is_below:
                current_run += 1
                longest_run = max(longest_run, current_run)
            else:
                current_run = 0
        primary_floor = threshold * 0.5
        low_floor = threshold * 0.15
        return BatchMicDrainEnergySummary(
            chunk_count=chunk_count,
            mean_adjusted_energy=sum(energies) / chunk_count,
            max_adjusted_energy=max(energies),
            below_silence_fraction=sum(below) / chunk_count,
            longest_below_silence_ms=(
                longest_run * window_seconds * 1000 / chunk_count
            ),
            primary_speech_fraction=(
                sum(energy >= primary_floor for energy in energies) / chunk_count
            ),
            low_floor_fraction=(
                sum(energy >= low_floor for energy in energies) / chunk_count
            ),
        )

    @staticmethod
    def absolute_floor_accepts(
        energies: list[float], floor: float, *, preserve_below_floor: bool = False
    ) -> bool:
        return (
            not energies
            or preserve_below_floor
            or sum(energies) / len(energies) >= floor
        )
