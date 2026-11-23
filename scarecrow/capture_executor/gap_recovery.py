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


def saved_stt_gap_recovery_candidate(recordings_root: Path) -> str | None:
    """Return the only dead interrupted capture eligible for automatic repair."""
    if not recordings_root.exists():
        return None
    candidates = [
        child.name
        for child in sorted(path for path in recordings_root.iterdir() if path.is_dir())
        if is_saved_gap_capture(child, read_active_marker(child))
    ]
    return candidates[0] if len(candidates) == 1 else None


def recover_gaps_before_summary(
    session,
    progress: Callable[[str], object],
    cancelled: Callable[[], bool],
) -> None:
    """Retry saved STT gaps with bounded backoff before summary admission."""
    from scarecrow.gap_fill_job import run_after_stop_hook

    gaps_path = STT_GAPS.at(session.session_dir)
    if not gaps_path.exists():
        return
    delays = (0.25, 0.5)
    for attempt in range(len(delays) + 1):
        outcome = run_after_stop_hook(
            session.session_dir, progress=progress, cancelled=cancelled
        )
        if outcome is None:
            raise RuntimeError("Speech recovery could not read the saved audio gaps.")
        if not outcome.available:
            raise RuntimeError(
                "Speech recovery could not verify the saved audio ranges."
            )
        if outcome.counts.get("skipped", 0):
            raise RuntimeError(
                "Speech recovery found audio that cannot be replayed; summary is held."
            )
        unresolved = sum(
            outcome.counts.get(status, 0)
            for status in ("failed", "not_attempted", "skipped")
        )
        if unresolved:
            if cancelled():
                raise RuntimeError(
                    "Speech recovery stopped by a processing request; "
                    "transcript gaps remain."
                )
            if attempt == len(delays):
                rows = gap_fills.load_rows(session.session_dir) or []
                causes = sorted(
                    {
                        row.get("reason")
                        for row in rows
                        if row.get("status") == gap_fills.FAILED
                        and row.get("provenance", {}).get("retry_exhausted") is True
                        and isinstance(row.get("reason"), str)
                        and _SAFE_FAILURE_REASON.fullmatch(row["reason"])
                    }
                )
                cause = ", ".join(causes) or "unknown transcription failure"
                raise RuntimeError(
                    "Speech recovery exhausted three attempts after "
                    f"{cause}; transcript gaps remain."
                )
            progress(f"Retrying saved speech gaps ({attempt + 2}/3)")
            time.sleep(delays[attempt])
            continue
        rows = gap_fills.load_rows(session.session_dir)
        if rows is None:
            raise RuntimeError("Speech recovery could not verify its saved results.")
        if any(
            row.get("truncated_seconds", 0) > 0 or row.get("unlocated_seconds", 0) > 0
            for row in rows
        ):
            raise RuntimeError(
                "Speech recovery left archived audio unresolved; summary is held."
            )
        return
    raise RuntimeError(
        "Speech recovery exhausted three attempts; transcript gaps remain."
    )
