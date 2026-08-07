#!/usr/bin/env python3
"""Offline checks for the unified capture plan's hardware artifacts.

This is deliberately an analysis tool, not a production dependency.  It has
three independent modes:

``switch``
    Assert that a device-switch log contains one bounded intentional gap and
    no watchdog/recovery activity.
``ab``
    Compare standalone and tee archives against known source recordings.
``alignment``
    Estimate the near-to-far offset from one tee session.

The commands write JSON so a hardware result can be reviewed or rerun without
retyping the measurements.  They return non-zero when a required acceptance
condition is not met.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import numpy as np
import soundfile as sf


def _load(path: Path) -> tuple[np.ndarray, int, dict[str, object]]:
    info = sf.info(path)
    audio, rate = sf.read(path, dtype="float32", always_2d=True)
    mono = np.asarray(audio, dtype=np.float32).mean(axis=1)
    return (
        mono,
        int(rate),
        {
            "path": str(path),
            "sample_rate": int(info.samplerate),
            "channels": int(info.channels),
            "frames": int(info.frames),
            "duration_seconds": float(info.duration),
        },
    )


def _resample(signal: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    if src_rate == dst_rate or signal.size == 0:
        return signal
    count = max(1, round(signal.size * dst_rate / src_rate))
    old_x = np.linspace(0.0, 1.0, signal.size, endpoint=False)
    new_x = np.linspace(0.0, 1.0, count, endpoint=False)
    return np.interp(new_x, old_x, signal).astype(np.float32)


def _envelope(signal: np.ndarray, rate: int, window_ms: float = 100.0) -> np.ndarray:
    size = max(1, round(rate * window_ms / 1000.0))
    usable = signal[: signal.size - signal.size % size]
    if usable.size == 0:
        return np.zeros(0, dtype=np.float64)
    return np.sqrt(np.mean(usable.reshape(-1, size).astype(np.float64) ** 2, axis=1))


def _cosine(left: np.ndarray, right: np.ndarray) -> float:
    n = min(left.size, right.size)
    if n == 0:
        return 0.0
    a = left[:n].astype(np.float64)
    b = right[:n].astype(np.float64)
    denom = np.linalg.norm(a) * np.linalg.norm(b)
    return float(np.dot(a, b) / denom) if denom else 0.0


def _spectrum(signal: np.ndarray, rate: int, bins: int = 48) -> np.ndarray:
    if signal.size == 0:
        return np.zeros(bins, dtype=np.float64)
    n = min(signal.size, rate * 30)
    sample = signal[:n].astype(np.float64)
    window = np.hanning(sample.size)
    spectrum = np.abs(np.fft.rfft(sample * window))
    edges = np.linspace(0, spectrum.size, bins + 1, dtype=int)
    return np.array(
        [spectrum[edges[i] : edges[i + 1]].mean() for i in range(bins)],
        dtype=np.float64,
    )


def _archive_metrics(source_path: Path, archive_path: Path) -> dict[str, object]:
    source, source_rate, source_info = _load(source_path)
    archive, archive_rate, archive_info = _load(archive_path)
    source_at_archive = _resample(source, source_rate, archive_rate)
    n = min(source_at_archive.size, archive.size)
    source_clip = source_at_archive[:n]
    archive_clip = archive[:n]
    source_env = _envelope(source_clip, archive_rate)
    archive_env = _envelope(archive_clip, archive_rate)
    source_spec = _spectrum(source_clip, archive_rate)
    archive_spec = _spectrum(archive_clip, archive_rate)
    source_duration = source.size / source_rate if source_rate else 0.0
    archive_duration = archive.size / archive_rate if archive_rate else 0.0
    return {
        "source": source_info,
        "archive": archive_info,
        "duration_delta_seconds": archive_duration - source_duration,
        "sample_delta": int(archive.size - source_at_archive.size),
        "rms_source": float(np.sqrt(np.mean(source_clip**2))) if n else 0.0,
        "rms_archive": float(np.sqrt(np.mean(archive_clip**2))) if n else 0.0,
        "envelope_cosine": _cosine(source_env, archive_env),
        "spectral_cosine": _cosine(source_spec, archive_spec),
        "source_rate": source_rate,
        "archive_rate": archive_rate,
        "archive_channels": archive_info["channels"],
    }


def _ab(args: argparse.Namespace) -> int:
    results: dict[str, object] = {"mode": "ab", "pairs": {}}
    pair_specs = {
        "a": (args.source_a, args.standalone_a, args.tee_a),
        "b": (args.source_b, args.standalone_b, args.tee_b),
    }
    verdicts: list[str] = []
    for label, (source, standalone, tee) in pair_specs.items():
        if not all((source, standalone, tee)):
            continue
        standalone_metrics = _archive_metrics(source, standalone)
        tee_metrics = _archive_metrics(source, tee)
        results["pairs"][label] = {
            "standalone": standalone_metrics,
            "tee": tee_metrics,
        }
        for path_label, metrics in (
            ("standalone", standalone_metrics),
            ("tee", tee_metrics),
        ):
            duration_ok = abs(float(metrics["duration_delta_seconds"])) <= 0.25
            envelope_ok = float(metrics["envelope_cosine"]) >= 0.70
            spectrum_ok = float(metrics["spectral_cosine"]) >= 0.70
            verdict = (
                "equivalent"
                if duration_ok and envelope_ok and spectrum_ok
                else "divergent"
            )
            verdicts.append(f"{label}/{path_label}: {verdict}")
    if not results["pairs"]:
        raise SystemExit(
            "ab requires at least one complete source/standalone/tee triplet"
        )
    results["verdicts"] = verdicts
    _write(args.output, results)
    return 0 if all(v.endswith("equivalent") for v in verdicts) else 1


_FORBIDDEN_SWITCH = re.compile(
    r"Raw mic callbacks ceased|"
    r"watchdog tag=(?:mic|sys|aec) event=restart_call|"
    r"attempting recovery|"
    r"failed to recover|"
    r"recovery rebuild failed|"
    r"System audio dropped — recovering|"
    r"Echo cancellation dropped — recovering"
)


def _switch(args: argparse.Namespace) -> int:
    lines = args.log.read_text(errors="replace").splitlines()
    starts = [line for line in lines if "device_switch_gap phase=start" in line]
    ends = [line for line in lines if "device_switch_gap phase=end" in line]
    forbidden = [line for line in lines if _FORBIDDEN_SWITCH.search(line)]
    result = {
        "mode": "switch",
        "log": str(args.log),
        "intentional_gap_starts": len(starts),
        "intentional_gap_ends": len(ends),
        "forbidden_recovery_lines": forbidden,
        "verdict": "pass"
        if len(starts) == len(ends) == 1 and not forbidden
        else "fail",
    }
    _write(args.output, result)
    return 0 if result["verdict"] == "pass" else 1


def _alignment(args: argparse.Namespace) -> int:
    near, near_rate, near_info = _load(args.near)
    far, far_rate, far_info = _load(args.far)
    target_rate = min(near_rate, far_rate, 16000)
    near = _resample(near, near_rate, target_rate)
    far = _resample(far, far_rate, target_rate)
    n = min(near.size, far.size)
    near = near[:n].astype(np.float64)
    far = far[:n].astype(np.float64)
    near -= near.mean() if n else 0.0
    far -= far.mean() if n else 0.0
    if n:
        # FFT correlation keeps a multi-minute hardware capture tractable;
        # np.correlate(..., mode="full") is quadratic in the sample count.
        nfft = 1 << (2 * n - 1).bit_length()
        circular = np.fft.irfft(
            np.fft.rfft(near, nfft) * np.conj(np.fft.rfft(far, nfft)), nfft
        )
        correlation = (
            circular[:1]
            if n == 1
            else np.concatenate((circular[-(n - 1) :], circular[:n]))
        )
        lag = int(np.argmax(correlation) - (n - 1))
        peak = float(correlation.max())
        denom = float(np.linalg.norm(near) * np.linalg.norm(far))
        normalized = peak / denom if denom else 0.0
    else:
        lag = 0
        normalized = 0.0
    result = {
        "mode": "alignment",
        "near": near_info,
        "far": far_info,
        "analysis_rate": target_rate,
        "overlap_samples": n,
        "offset_samples_far_relative_to_near": lag,
        "offset_ms": 1000.0 * lag / target_rate if target_rate else 0.0,
        "normalized_correlation": normalized,
    }
    _write(args.output, result)
    return 0


def _write(path: Path, value: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
    print(json.dumps(value, indent=2, sort_keys=True))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)

    switch = sub.add_parser("switch", help="check a device-switch debug log")
    switch.add_argument("--log", type=Path, required=True)
    switch.add_argument("--output", type=Path, required=True)
    switch.set_defaults(run=_switch)

    ab = sub.add_parser("ab", help="compare sequential source/path captures")
    for name in (
        "source_a",
        "standalone_a",
        "tee_a",
        "source_b",
        "standalone_b",
        "tee_b",
    ):
        ab.add_argument(f"--{name.replace('_', '-')}", type=Path)
    ab.add_argument("--output", type=Path, required=True)
    ab.set_defaults(run=_ab)

    alignment = sub.add_parser("alignment", help="measure near/far offset")
    alignment.add_argument("--near", type=Path, required=True)
    alignment.add_argument("--far", type=Path, required=True)
    alignment.add_argument("--output", type=Path, required=True)
    alignment.set_defaults(run=_alignment)
    return parser


if __name__ == "__main__":
    try:
        parsed = _parser().parse_args()
        raise SystemExit(parsed.run(parsed))
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"analysis failed: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
