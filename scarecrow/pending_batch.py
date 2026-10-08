"""Shared best-effort pending transcription sentinel and next-launch warning."""

from __future__ import annotations

import contextlib
import json
import logging
from datetime import datetime
from pathlib import Path

log = logging.getLogger(__name__)
MARKER_NAME = ".pending_batch"


def write_pending_batch(marker: Path, pending_count: int) -> None:
    """Record active jobs without replacing the primary shutdown outcome."""
    if not pending_count:
        return
    log.warning(
        "%d batch transcription job(s) still pending at shutdown", pending_count
    )
    with contextlib.suppress(OSError):
        marker.write_text(
            json.dumps(
                {
                    "pending_count": pending_count,
                    "timestamp": datetime.now().isoformat(timespec="seconds"),
                }
            ),
            encoding="utf-8",
        )


def consume_pending_batch(marker: Path) -> str | None:
    """Consume once; read failure retains the marker, malformed data warns only."""
    try:
        raw = marker.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        log.exception("Failed to read pending-batch marker %s", marker)
        return None
    with contextlib.suppress(OSError):
        marker.unlink()
    try:
        count = int(json.loads(raw)["pending_count"])
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        log.warning("Malformed pending-batch marker %s", marker)
        return None
    noun = "recording" if count == 1 else "recordings"
    verb = "was" if count == 1 else "were"
    return f"{count} {noun} {verb} pending when you last quit"
