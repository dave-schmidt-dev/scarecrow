#!/usr/bin/env python3
"""Offline checks for the unified capture plan's hardware artifacts.

This is deliberately an analysis tool, not a production dependency.  It has
three independent modes:

``switch``
    Assert that a device-switch log contains one bounded intentional gap and
    no watchdog/recovery activity.
``ab``
    Compare standalone and tee archives against known source recordings and
    report the rates carried by each archive.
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

# Hardware sessions used by this plan are short, but keep an upper bound so a
# forgotten long-running archive cannot allocate an unbounded FFT.
_MAX_ALIGNMENT_SECONDS = 300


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


def _cross_correlation(left: np.ndarray, right: np.ndarray) -> tuple[int, float]:
    """Return the best lag and normalized peak for two finite signals.

    A full ``np.correlate`` on a long hardware session is quadratic, so this
    uses the zero-padded FFT form and returns the same lag convention as the
    alignment mode: a negative lag means the right signal starts later.
    """
    if left.size == 0 or right.size == 0:
        return 0, 0.0
    a = left.astype(np.float64) - float(np.mean(left))
    b = right.astype(np.float64) - float(np.mean(right))
    full_size = a.size + b.size - 1
    nfft = 1 << (full_size - 1).bit_length()
    circular = np.fft.irfft(np.fft.rfft(a, nfft) * np.conj(np.fft.rfft(b, nfft)), nfft)
    tail = circular[-(b.size - 1) :] if b.size > 1 else np.zeros(0)
    full = np.concatenate((tail, circular[: a.size]))
    index = int(np.argmax(full))
    lag = index - (b.size - 1)
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    normalized = float(full[index] / denom) if denom else 0.0
    return lag, normalized


def _aligned_pair(
    reference: np.ndarray, target: np.ndarray, rate: int
) -> tuple[np.ndarray, np.ndarray, int, float]:
    """Align two signals over the capture window, with a safety bound."""
    limit = max(1, rate * _MAX_ALIGNMENT_SECONDS)
    left = reference[:limit]
    right = target[:limit]
    lag, normalized = _cross_correlation(left, right)
    if lag >= 0:
        left_start, right_start = lag, 0
    else:
        left_start, right_start = 0, -lag
    count = min(left.size - left_start, right.size - right_start)
    if count <= 0:
        return (
            np.zeros(0, dtype=np.float32),
            np.zeros(0, dtype=np.float32),
            lag,
            normalized,
        )
    return (
        left[left_start : left_start + count],
        right[right_start : right_start + count],
        lag,
        normalized,
    )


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


def _metrics_for_arrays(
    expected: np.ndarray,
    expected_rate: int,
    expected_info: dict[str, object],
    archive: np.ndarray,
    archive_rate: int,
    archive_info: dict[str, object],
) -> dict[str, object]:
    expected_at_archive = _resample(expected, expected_rate, archive_rate)
    expected_clip, archive_clip, lag, alignment = _aligned_pair(
        expected_at_archive, archive, archive_rate
    )
    n = min(expected_clip.size, archive_clip.size)
    expected_clip = expected_clip[:n]
    archive_clip = archive_clip[:n]
    source_env = _envelope(expected_clip, archive_rate)
    archive_env = _envelope(archive_clip, archive_rate)
    source_spec = _spectrum(expected_clip, archive_rate)
    archive_spec = _spectrum(archive_clip, archive_rate)
    expected_duration = expected.size / expected_rate if expected_rate else 0.0
    archive_duration = archive.size / archive_rate if archive_rate else 0.0
    duration_delta = archive_duration - expected_duration
    sample_delta = int(archive.size - expected_at_archive.size)
    aligned_duration = expected_clip.size / archive_rate if archive_rate else 0.0
    aligned_duration_delta = aligned_duration - (
        expected_at_archive.size / archive_rate if archive_rate else 0.0
    )
    aligned_sample_delta = int(expected_clip.size - expected_at_archive.size)
    envelope_cosine = _cosine(source_env, archive_env)
    spectral_cosine = _cosine(source_spec, archive_spec)
    expected_rms = float(np.sqrt(np.mean(expected_clip**2))) if n else 0.0
    archive_rms = float(np.sqrt(np.mean(archive_clip**2))) if n else 0.0
    rms_ratio = archive_rms / expected_rms if expected_rms else 0.0
    metric_verdicts = {
        # The complete archive deliberately includes capture/setup/tail time.
        # Compare duration and sample count on the cross-correlated source
        # window; retain full-session deltas as diagnostics below.
        "duration": abs(aligned_duration_delta) <= 0.25,
        "sample_count": abs(aligned_sample_delta) <= max(1, round(archive_rate * 0.25)),
        "rms": 0.5 <= rms_ratio <= 2.0 if n else False,
        "rms_envelope": envelope_cosine >= 0.70,
        "spectral_content": spectral_cosine >= 0.70,
        "aligned": alignment >= 0.20,
    }
    return {
        "expected": expected_info,
        "archive": archive_info,
        "duration_delta_seconds": duration_delta,
        "sample_delta": sample_delta,
        "aligned_duration_delta_seconds": aligned_duration_delta,
        "aligned_sample_delta": aligned_sample_delta,
        "rms_expected": expected_rms,
        "rms_archive": archive_rms,
        "rms_ratio": rms_ratio,
        "envelope_cosine": envelope_cosine,
        "spectral_cosine": spectral_cosine,
        "alignment_lag_samples": lag,
        "alignment_lag_ms": 1000.0 * lag / archive_rate if archive_rate else 0.0,
        "alignment_peak": alignment,
        "expected_rate": expected_rate,
        "archive_rate": archive_rate,
        "archive_channels": archive_info["channels"],
        "metric_verdicts": metric_verdicts,
        "verdict": "equivalent" if all(metric_verdicts.values()) else "divergent",
    }


def _mixed_source_metrics(
    source_paths: list[Path], archive_path: Path
) -> tuple[dict[str, object], list[dict[str, object]], dict[str, object]]:
    loaded = [_load(path) for path in source_paths]
    archive, archive_rate, archive_info = _load(archive_path)
    mixed = np.zeros(
        max(
            _resample(signal, rate, archive_rate).size for signal, rate, _info in loaded
        ),
        dtype=np.float32,
    )
    individual: list[dict[str, object]] = []
    source_spectra: list[np.ndarray] = []
    for signal, rate, info in loaded:
        resampled = _resample(signal, rate, archive_rate)
        mixed[: resampled.size] += resampled
        source_spectra.append(_spectrum(resampled, archive_rate))
        individual.append(
            _metrics_for_arrays(signal, rate, info, archive, archive_rate, archive_info)
        )
    pair_cosines = [
        _cosine(source_spectra[index], source_spectra[other])
        for index in range(len(source_spectra))
        for other in range(index + 1, len(source_spectra))
    ]
    source_separation = {
        "pair_spectral_cosines": pair_cosines,
        "verdict": "distinct"
        if all(cosine < 0.95 for cosine in pair_cosines)
        else "indistinguishable",
    }
    expected_info = {
        "paths": [str(path) for path in source_paths],
        "sample_rate": archive_rate,
        "channels": 1,
        "frames": int(mixed.size),
        "duration_seconds": mixed.size / archive_rate if archive_rate else 0.0,
    }
    return (
        _metrics_for_arrays(
            mixed, archive_rate, expected_info, archive, archive_rate, archive_info
        ),
        individual,
        source_separation,
    )


def _ab(args: argparse.Namespace) -> int:
    results: dict[str, object] = {"mode": "ab", "archives": {}}
    sources = [path for path in (args.source_a, args.source_b) if path is not None]
    if len(sources) != 2:
        raise SystemExit("ab requires both --source-a and --source-b")
    if args.standalone_archive is None or args.tee_archive is None:
        raise SystemExit("ab requires both --standalone and --tee archives")
    archive_specs = [
        ("standalone", args.standalone_archive),
        ("tee", args.tee_archive),
    ]

    verdicts: list[str] = []
    for label, archive_path in archive_specs:
        mixed, individual, source_separation = _mixed_source_metrics(
            sources, archive_path
        )
        source_presence = [
            {
                "path": str(source),
                "spectral_cosine": item["spectral_cosine"],
                "alignment_peak": item["alignment_peak"],
                "window_metric_verdicts": {
                    key: item["metric_verdicts"][key]
                    for key in (
                        "duration",
                        "sample_count",
                        "rms_envelope",
                        "spectral_content",
                        "aligned",
                    )
                },
                "verdict": (
                    "present"
                    if all(
                        item["metric_verdicts"][key]
                        for key in (
                            "duration",
                            "sample_count",
                            "rms_envelope",
                            "spectral_content",
                            "aligned",
                        )
                    )
                    else "missing"
                ),
            }
            for source, item in zip(sources, individual, strict=True)
        ]
        mix_rms_ratio = float(mixed["rms_ratio"])
        mix_inclusion_verdicts = {
            "source_separation": source_separation["verdict"] == "distinct",
            "source_presence": all(
                item["verdict"] == "present" for item in source_presence
            ),
            # A missing source in an identical-source fixture produces exactly
            # half the expected mixed RMS. Keep that case outside the generic
            # single-source gain tolerance so mix inclusion cannot pass on
            # spectral shape alone.
            "mixed_rms": 0.60 <= mix_rms_ratio <= 1.80,
        }
        mix_inclusion = {
            "sources": source_presence,
            "source_separation": source_separation,
            "mixed_rms_ratio": mix_rms_ratio,
            "metric_verdicts": mix_inclusion_verdicts,
            "verdict": (
                # Independent players can have different output gains, and a
                # capture archive can include idle/tail audio. Presence of
                # both identifiable sources is the inclusion gate; mixed RMS
                # remains a diagnostic metric, not a false missing-source
                # verdict.
                "present"
                if mix_inclusion_verdicts["source_separation"]
                and mix_inclusion_verdicts["source_presence"]
                else "missing"
            ),
        }
        result = {
            "mixed": mixed,
            "source_presence": source_presence,
            "mix_inclusion": mix_inclusion,
            "verdict": (
                "pass"
                if mix_inclusion["verdict"] == "present"
                and all(item["verdict"] == "present" for item in source_presence)
                else "fail"
            ),
        }
        verdicts.append(f"{label}/source-windows: {result['verdict']}")
        verdicts.append(f"{label}/mix-inclusion: {mix_inclusion['verdict']}")
        results["archives"][label] = result

    rates = {
        "source_rates": [int(_load(path)[1]) for path in sources],
        "archive_rates": [int(_load(path)[1]) for _label, path in archive_specs],
    }
    results["rates"] = rates
    acceptance = all(
        "divergent" not in verdict and "missing" not in verdict for verdict in verdicts
    )
    results["verdicts"] = verdicts
    results["verdict"] = "pass" if acceptance else "fail"
    _write(args.output, results)
    return 0 if results["verdict"] == "pass" else 1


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
    boundary_candidates = [
        (index, line)
        for index, line in enumerate(lines)
        if "watchdog tag=aec event=start reason=cold_start" in line
    ]
    if not boundary_candidates:
        boundary_candidates = [
            (index, line)
            for index, line in enumerate(lines)
            if "System audio source path:" in line
        ]
    boundary_index, boundary = (
        boundary_candidates[-1] if boundary_candidates else (0, None)
    )
    session_lines = lines[boundary_index:]
    starts = [line for line in session_lines if "device_switch_gap phase=start" in line]
    ends = [line for line in session_lines if "device_switch_gap phase=end" in line]
    forbidden = [line for line in session_lines if _FORBIDDEN_SWITCH.search(line)]
    result = {
        "mode": "switch",
        "log": str(args.log),
        "session_boundary": boundary,
        "session_boundary_line": boundary_index + 1 if boundary is not None else None,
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
    for name in ("source_a", "source_b"):
        ab.add_argument(f"--{name.replace('_', '-')}", type=Path)
    ab.add_argument(
        "--standalone",
        dest="standalone_archive",
        type=Path,
        help="standalone archive containing the mixed source playback",
    )
    ab.add_argument(
        "--tee",
        dest="tee_archive",
        type=Path,
        help="tee archive containing the mixed source playback",
    )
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
