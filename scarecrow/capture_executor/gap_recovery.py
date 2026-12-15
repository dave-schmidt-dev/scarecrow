"""Saved speech-gap recovery eligibility and summary gating."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from pathlib import Path

from scarecrow import gap_fills
from scarecrow.session import (
    durable_wav_capture_layout,
    read_active_marker,
    session_is_live,
)
from scarecrow.session_layout import STT_GAPS
from scarecrow.transcription_models import is_not_ready_reason

_SAFE_FAILURE_REASON = re.compile(r"[A-Za-z0-9_.-]{1,64}\Z")


def summary_source_pin_status(marker) -> tuple[bool, bool]:
    """Return summary-pin presence and parse validity without reading assets."""
    if not isinstance(marker, dict) or marker.get("owner") != "local-capture":
        return False, False
    if "summary_job" not in marker:
        return False, False
    try:
        from scarecrow.summarizer.backends import SummaryJob

        SummaryJob.from_payload(marker["summary_job"])
    except (KeyError, TypeError, ValueError):
        return True, False
    return True, True


def is_saved_gap_capture(session_dir: Path, marker) -> bool:
    """Check whether a dead local capture has a saved gap manifest and WAVs."""
    return (
        marker is not None
        and marker.get("owner") == "local-capture"
        and marker.get("phase") is None
        and STT_GAPS.at(session_dir).is_file()
        and not session_is_live(session_dir)
        and durable_wav_capture_layout(session_dir) is not None
    )


def saved_stt_gap_recovery_sessions(
    recordings_root: Path,
) -> tuple[list[tuple[str, dict]], list[str]]:
    """List stale recordings with saved gaps and owners that are still live.

    The marker snapshot travels with each candidate. A recovery worker compares
    it again while holding the session's stable marker-claim lock before it
    reads archived audio.
    """
    if not recordings_root.exists():
        return [], []
    candidates = []
    live_owners = []
    directories = sorted(path for path in recordings_root.iterdir() if path.is_dir())
    for session_dir in directories:
        marker = read_active_marker(session_dir)
        if (
            marker is None
            or marker.get("owner") != "local-capture"
            or marker.get("phase") is not None
            or not STT_GAPS.at(session_dir).is_file()
        ):
            continue
        if session_is_live(session_dir):
            live_owners.append(session_dir.name)
        elif durable_wav_capture_layout(session_dir) is not None:
            candidates.append((session_dir.name, marker))
    return candidates, live_owners


def recover_gaps_before_summary(
    session,
    progress: Callable[[str], object],
    cancelled: Callable[[], bool],
) -> None:
    """Replay saved STT gaps until canonical recovery readiness allows summary."""
    from scarecrow.gap_fill_job import run_after_stop_hook
    from scarecrow.recording_recovered_intervals import assert_recovery_ready

    gaps_path = STT_GAPS.at(session.session_dir)
    if not gaps_path.exists():
        return
    delays = (0.25, 0.5)
    stalled_runs = 0
    while True:
        if cancelled():
            raise RuntimeError(
                "Speech recovery stopped by a processing request; "
                "transcript gaps remain."
            )
        before = _recovery_progress_signature(session.session_dir)
        state = gap_fills.recovery_status(session.session_dir)
        if state.get("capacity_blocked"):
            raise RuntimeError(
                "Speech recovery reached its saved audio capacity; summary is held."
            )
        if not state.get("pending", True):
            _assert_terminal_skips_are_documented(session.session_dir)
            assert_recovery_ready(session.session_dir)
            return

        outcome = run_after_stop_hook(
            session.session_dir, progress=progress, cancelled=cancelled
        )
        after_state = gap_fills.recovery_status(session.session_dir)
        if after_state.get("capacity_blocked"):
            raise RuntimeError(
                "Speech recovery reached its saved audio capacity; summary is held."
            )
        _assert_terminal_skips_are_documented(session.session_dir)
        if not after_state.get("pending", True):
            assert_recovery_ready(session.session_dir)
            return

        if cancelled():
            raise RuntimeError(
                "Speech recovery stopped by a processing request; "
                "transcript gaps remain."
            )
        cause = _retry_exhaustion_cause(session.session_dir)
        if cause is not None:
            if all(map(is_not_ready_reason, cause.split(", "))):
                # Nothing was attempted and nothing was spent: the owner must
                # install the model (or repair the snapshot), then recovery
                # resumes from the retained audio.
                raise RuntimeError(
                    f"Speech recovery is waiting for the speech model ({cause}); "
                    "transcript gaps remain."
                )
            raise RuntimeError(
                "Speech recovery exhausted three attempts after "
                f"{cause}; transcript gaps remain."
            )

        after = _recovery_progress_signature(session.session_dir)
        if after != before and (outcome is None or outcome.available):
            stalled_runs = 0
            continue
        if stalled_runs >= len(delays):
            cause = _retry_exhaustion_cause(session.session_dir)
            suffix = f" after {cause}" if cause is not None else ""
            raise RuntimeError(
                "Speech recovery could not complete saved audio ranges"
                f"{suffix}; transcript gaps remain."
            )
        progress(f"Retrying saved speech gaps ({stalled_runs + 2}/3)")
        time.sleep(delays[stalled_runs])
        stalled_runs += 1


def _recovery_progress_signature(session_dir: Path) -> tuple | None:
    """Summarize durable status without comparing transcript text or timestamps."""
    rows = gap_fills.load_rows(session_dir)
    if rows is None:
        return None
    signature = []
    for row in rows:
        provenance = row.get("provenance", {})
        slices = provenance.get("slices", [])
        signature.append(
            (
                row.get("gaps_sha256"),
                row.get("interval_id"),
                row.get("status"),
                row.get("reason"),
                provenance.get("retry_attempts", 0),
                provenance.get("retry_exhausted") is True,
                tuple(
                    (
                        item.get("key"),
                        item.get("status"),
                        item.get("attempts", 0),
                        item.get("reason"),
                    )
                    for item in slices
                    if isinstance(item, dict)
                ),
            )
        )
    return tuple(sorted(signature))


def _retry_exhaustion_cause(session_dir: Path) -> str | None:
    """Return only validated fixed reason codes for exhausted retries."""
    digest = gap_fills.gaps_digest(session_dir)
    rows = gap_fills.load_rows(session_dir)
    if digest is None or rows is None:
        return None
    causes = sorted(
        {
            row.get("reason")
            for row in rows
            if row.get("gaps_sha256") == digest
            and isinstance(row.get("reason"), str)
            and _SAFE_FAILURE_REASON.fullmatch(row["reason"])
            and (
                (
                    row.get("status") == gap_fills.FAILED
                    and row.get("provenance", {}).get("retry_exhausted") is True
                )
                # Deferred, not exhausted: the owner has a recovery action.
                or (
                    row.get("status") == gap_fills.NOT_ATTEMPTED
                    and is_not_ready_reason(row["reason"])
                )
            )
        }
    )
    return ", ".join(causes) or None


def _assert_terminal_skips_are_documented(session_dir: Path) -> None:
    """Allow source-loss skips only when current rows carry the fixed notice."""
    digest = gap_fills.gaps_digest(session_dir)
    rows = gap_fills.load_rows(session_dir) or []
    for row in rows:
        if row.get("gaps_sha256") != digest or row.get("status") != gap_fills.SKIPPED:
            continue
        incomplete = row.get("incomplete_audio")
        if (
            not isinstance(incomplete, dict)
            or incomplete.get("notice") != gap_fills.INCOMPLETE_AUDIO_NOTICE
        ):
            raise RuntimeError(
                "Speech recovery found audio that cannot be replayed; summary is held."
            )
