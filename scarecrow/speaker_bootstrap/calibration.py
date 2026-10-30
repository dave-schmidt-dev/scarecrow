"""Run calibration end to end and print its report."""

from __future__ import annotations

from pathlib import Path

from scarecrow.speaker_library import (
    SpeakerLibrary,
)

from . import calibration_collect
from .calibration_compute import CalibrationReport, compute_calibration


def run_calibration(
    recordings_dir: Path,
    library: SpeakerLibrary,
    *,
    dry_run: bool = False,
) -> CalibrationReport:
    """Collect labeled embeddings, compute calibration, optionally update library.

    This is the shared implementation called by both ``_cmd_calibrate`` and at
    the end of ``_cmd_label``.

    Args:
        recordings_dir: Root recordings directory to scan.
        library: Pre-loaded :class:`SpeakerLibrary` instance.
        dry_run: When True, compute and print the report but do NOT call
            :meth:`~SpeakerLibrary.set_thresholds` or
            :meth:`~SpeakerLibrary.save`.

    Returns:
        :class:`CalibrationReport` summarising the calibration run.
    """
    from scarecrow.recording_speaker_splits import MixedClusterExclusionCache

    exclusion_cache = MixedClusterExclusionCache()
    labeled, n_scanned = calibration_collect.collect_labeled_embeddings(
        recordings_dir, exclusion_cache=exclusion_cache
    )
    report = compute_calibration(labeled)
    report.n_sessions_scanned = n_scanned
    if exclusion_cache.unverifiable_sessions:
        count = len(exclusion_cache.unverifiable_sessions)
        recording = "recording" if count == 1 else "recordings"
        report.warnings.append(
            f"Skipped speaker data from {count} {recording} because correction "
            "metadata could not be verified; those samples were excluded."
        )

    _print_calibration_report(report)

    if not dry_run:
        library.commit(lambda fresh: fresh.set_thresholds(report.t_high, report.t_low))
        print("  Library thresholds updated.")
    else:
        print("  (dry-run: library not modified)")

    return report


def _print_calibration_report(report: CalibrationReport) -> None:
    """Print a formatted calibration report to stdout.

    Args:
        report: Populated :class:`CalibrationReport` instance.
    """
    print()
    print("  Calibration report")
    print("  " + "─" * 38)
    print(f"  Sessions scanned: {report.n_sessions_scanned}")
    print(f"  Labeled clusters: {report.n_labeled_clusters}")
    print(
        f"  Same-speaker pairs: {report.same_speaker_pairs}"
        f"  mean={report.same_mean:.2f} ± {report.same_std:.2f}"
    )
    print(
        f"  Diff-speaker pairs: {report.diff_speaker_pairs}"
        f"  mean={report.diff_mean:.2f} ± {report.diff_std:.2f}"
    )
    print(f"  Chosen thresholds: T_high={report.t_high:.2f}  T_low={report.t_low:.2f}")
    print(f"  (Defaults retained: {str(report.used_defaults).lower()})")
    for w in report.warnings:
        print(f"  Warning: {w}")
