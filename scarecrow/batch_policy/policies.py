"""
Pure VAD/window/breaker policy value objects (no executor state), plus the module logger
the drain mixins share.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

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

    def system_accepts(self, energies: list[float], cfg: Any) -> bool:
        profile = self.profile(
            energies,
            threshold=cfg.SYS_VAD_SILENCE_THRESHOLD,
            minimum_ratio=cfg.SYS_VAD_MIN_SPEECH_RATIO,
        )
        return profile is None or profile.accepted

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
