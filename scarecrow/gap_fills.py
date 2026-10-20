"""Durable sidecar of text recovered for dropped live-STT windows.

``stt_gaps.json`` says where live transcription dropped audio; after Stop a
bounded job (``gap_fill_job``) transcribes those windows again from the archived
WAV and records the result here. ``transcript.jsonl`` is never touched, so every
digest that binds its bytes stays valid; readers that want the recovered text
overlay it with its provenance. Design and schema: ``docs/stt-gap-fills.md``.

The file is JSON Lines, one row per ``stt_gaps.json`` interval, rewritten whole
and atomically. A reader trusts it all or not at all: an absent, oversized,
symlinked or malformed sidecar, or one answering a different ``stt_gaps.json``,
reads as no fills, which is today's behaviour.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
from pathlib import Path

from scarecrow.atomic_io import atomic_write_bytes
from scarecrow.batch_jobs.dropped_intervals import SIDECAR_NAME as GAPS_NAME

log = logging.getLogger(__name__)

SIDECAR_NAME = "stt_gap_fills.jsonl"
SCHEMA = "scarecrow.stt_gap_fills.v1"
MAX_BYTES = 4 * 1024 * 1024
MAX_ROWS = 512
MAX_TEXT_CHARS = 8000

FILLED, EMPTY, SKIPPED, FAILED, NOT_ATTEMPTED = (
    "filled",
    "empty",
    "skipped",
    "failed",
    "not_attempted",
)
STATUSES = (FILLED, EMPTY, SKIPPED, FAILED, NOT_ATTEMPTED)
# A rerun leaves these alone; ``failed`` and ``not_attempted`` are retried.
TERMINAL = frozenset({FILLED, EMPTY, SKIPPED})


def gaps_digest(session_dir: Path | str) -> str | None:
    """SHA-256 of ``stt_gaps.json``, or None when it is absent or unreadable."""
    path = Path(session_dir) / GAPS_NAME
    try:
        if path.is_symlink() or not path.is_file():
            return None
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def interval_id(gap: dict) -> str:
    """Stable id of one dropped window: its identity and archive ranges."""
    ranges = [
        [r["audio_asset_id"], r["start_frame"], r["end_frame"]]
        for r in gap.get("ranges", [])
    ]
    body = json.dumps(
        [
            gap.get("source"),
            gap.get("bucket"),
            gap.get("bounds"),
            gap.get("start_s"),
            gap.get("duration_s"),
            ranges,
        ],
        separators=(",", ":"),
    )
    return "gap-" + hashlib.sha256(body.encode()).hexdigest()[:16]


def valid_seconds(value: object) -> bool:
    """Whether ``value`` is a finite, non-negative int or float (not a bool)."""
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _valid_row(row: object) -> bool:
    if not isinstance(row, dict) or row.get("schema") != SCHEMA:
        return False
    text = row.get("text", "")
    return (
        isinstance(row.get("interval_id"), str)
        and isinstance(row.get("gaps_sha256"), str)
        and row.get("source") in ("mic", "sys")
        and valid_seconds(row.get("start_s"))
        and valid_seconds(row.get("duration_s"))
        and row.get("status") in STATUSES
        and isinstance(text, str)
        and len(text) <= MAX_TEXT_CHARS
        and "\x00" not in text
        and isinstance(row.get("ranges"), list)
        and isinstance(row.get("provenance"), dict)
    )


def load_rows(session_dir: Path | str) -> list[dict] | None:
    """Every row of the sidecar, or None when it must be treated as absent."""
    path = Path(session_dir) / SIDECAR_NAME
    try:
        if path.is_symlink() or not path.is_file():
            return None
        with path.open("rb") as handle:
            data = handle.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            return None
        rows = [json.loads(line) for line in data.splitlines() if line.strip()]
    except (OSError, ValueError, RecursionError):
        log.debug("gap fill sidecar unreadable", exc_info=True)
        return None
    if len(rows) > MAX_ROWS or not all(_valid_row(row) for row in rows):
        return None
    if len({row["interval_id"] for row in rows}) != len(rows):
        return None
    return rows


def write_rows(session_dir: Path | str, rows: list[dict]) -> None:
    """Atomically replace the sidecar with ``rows`` (one JSON object per line).

    Raises:
        ValueError: A row is invalid or the file would exceed ``MAX_BYTES``.
    """
    if len(rows) > MAX_ROWS or not all(_valid_row(row) for row in rows):
        raise ValueError("invalid gap fill rows")
    data = b"".join(
        json.dumps(row, separators=(",", ":"), allow_nan=False).encode() + b"\n"
        for row in rows
    )
    if len(data) > MAX_BYTES:
        raise ValueError("gap fill sidecar capacity exceeded")
    atomic_write_bytes(Path(session_dir) / SIDECAR_NAME, data)


def read_gap_fills(session_dir: Path | str) -> list[dict]:
    """Recovered windows to overlay on a transcript, in session-clock order.

    Returns the ``filled`` rows only, and only while ``stt_gaps.json`` still
    hashes to the digest the rows answered. Never raises.
    """
    try:
        rows = load_rows(session_dir)
        if not rows:
            return []
        digest = gaps_digest(session_dir)
        if digest is None or any(row["gaps_sha256"] != digest for row in rows):
            return []
        fills = [r for r in rows if r["status"] == FILLED and r["text"].strip()]
        return sorted(fills, key=lambda r: r["start_s"])
    except Exception:
        log.debug("gap fills unavailable", exc_info=True)
        return []
