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
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from scarecrow.atomic_io import atomic_write_bytes
from scarecrow.batch_jobs.dropped_intervals import SIDECAR_SCHEMAS
from scarecrow.session_layout import STT_GAP_FILLS, STT_GAPS

log = logging.getLogger(__name__)

SIDECAR_NAME = STT_GAP_FILLS.name
SCHEMA = "scarecrow.stt_gap_fills.v1"
MAX_BYTES = 4 * 1024 * 1024
MAX_ROWS = 512
MAX_TEXT_CHARS = 8000
MAX_SLICE_ATTEMPTS = 3
MAX_GAP_MANIFEST_BYTES = 1024 * 1024
INCOMPLETE_AUDIO_NOTICE = (
    "Some speech could not be recovered because source audio is unavailable."
)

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
ABSENT = "absent"
PRESENT = "present"
UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class GapFillSnapshot:
    """One bounded byte snapshot and the recovered rows projected from it."""

    state: str
    sha256: str | None
    fills: tuple[dict, ...] = ()
    incomplete_audio_notice: str | None = None
    incomplete_audio_reasons: tuple[str, ...] = ()


def _decode_rows(data: bytes) -> list[dict] | None:
    """Parse and validate one already-read sidecar byte string."""
    if len(data) > MAX_BYTES:
        return None
    try:
        rows = [json.loads(line) for line in data.splitlines() if line.strip()]
    except (ValueError, RecursionError, OverflowError):
        return None
    if len(rows) > MAX_ROWS or not all(_valid_row(row) for row in rows):
        return None
    if len({row["interval_id"] for row in rows}) != len(rows):
        return None
    return rows


def gaps_digest(session_dir: Path | str) -> str | None:
    """SHA-256 of ``stt_gaps.json``, or None when it is absent or unreadable."""
    path = STT_GAPS.at(Path(session_dir))
    try:
        if path.is_symlink() or not path.is_file():
            return None
        with path.open("rb") as handle:
            data = handle.read(MAX_GAP_MANIFEST_BYTES + 1)
        if len(data) > MAX_GAP_MANIFEST_BYTES:
            return None
        return hashlib.sha256(data).hexdigest()
    except OSError:
        return None


def incomplete_audio_status(session_dir: Path | str) -> dict[str, object] | None:
    """Return content-free source-loss notice data from the bound manifest.

    The notice covers audio that was never archived, interval/range overflow,
    and loss rows recorded by the recovery job. It does not imply that located
    archived audio has finished retrying. Callers must check recovery status
    separately before admitting a summary.
    """
    session = Path(session_dir)
    reasons: set[str] = set()
    manifest = _read_gap_manifest(session)
    if manifest is not None:
        if _positive_count(manifest.get("truncated")):
            reasons.add("interval_capacity")
        for interval in manifest.get("intervals", []):
            if not isinstance(interval, dict):
                continue
            if _positive_count(interval.get("ranges_truncated")) or _positive_count(
                interval.get("unlocated_truncated")
            ):
                reasons.add("range_capacity")
            if interval.get("unlocated"):
                reasons.add("audio_unarchived")
            if interval.get("bounds", "none") == "none":
                reasons.add("audio_unlocated")

    current_digest = gaps_digest(session)
    rows = load_rows(session)
    for row in rows or []:
        if current_digest is None or row["gaps_sha256"] != current_digest:
            continue
        incomplete = row.get("incomplete_audio")
        if isinstance(incomplete, dict):
            reason = incomplete.get("reason")
            if isinstance(reason, str) and _valid_reason_code(reason):
                reasons.add(reason)
    if not reasons:
        return None
    return {
        "reasons": sorted(reasons),
        "notice": INCOMPLETE_AUDIO_NOTICE,
    }


def recovery_status(session_dir: Path | str) -> dict[str, object]:
    """Report whether every saved dropped interval has a terminal result.

    Invalid manifests, unreadable archive maps, or missing interval rows stay
    pending. Manifest overflow and audio extents that were never archived are
    reported separately as an incomplete-source notice.
    """
    session = Path(session_dir)
    path = STT_GAPS.at(session)
    manifest_present = path.exists() or path.is_symlink()
    if path.is_symlink():
        return {
            "pending": True,
            "capacity_blocked": False,
            "manifest_present": True,
            "manifest_sha256": None,
        }
    if not path.exists():
        return {
            "pending": False,
            "capacity_blocked": False,
            "manifest_present": False,
            "manifest_sha256": None,
        }
    manifest = _read_gap_manifest(session)
    manifest_digest = gaps_digest(session)
    if manifest is None or manifest_digest is None:
        return {
            "pending": True,
            "capacity_blocked": False,
            "manifest_present": manifest_present,
            "manifest_sha256": manifest_digest,
        }
    capacity_blocked = _manifest_capacity_blocked(manifest)
    if not manifest["intervals"]:
        return {
            "pending": capacity_blocked,
            "capacity_blocked": capacity_blocked,
            "manifest_present": manifest_present,
            "manifest_sha256": manifest_digest,
        }

    from scarecrow.turn_audio_map import build_turn_audio_map

    try:
        audio_map = build_turn_audio_map(session)
    except Exception:
        return {
            "pending": True,
            "capacity_blocked": capacity_blocked,
            "manifest_present": manifest_present,
            "manifest_sha256": manifest_digest,
        }
    if not audio_map.available or len(audio_map.gaps) != len(manifest["intervals"]):
        return {
            "pending": True,
            "capacity_blocked": capacity_blocked,
            "manifest_present": manifest_present,
            "manifest_sha256": manifest_digest,
        }
    expected = []
    for gap in audio_map.gaps:
        if not (
            gap.get("source") in ("mic", "sys")
            and valid_seconds(gap.get("start_s"))
            and valid_seconds(gap.get("duration_s"))
        ):
            return {
                "pending": True,
                "capacity_blocked": capacity_blocked,
                "manifest_present": manifest_present,
                "manifest_sha256": manifest_digest,
            }
        expected.append(interval_id(gap))
    rows = {
        row["interval_id"]: row
        for row in load_rows(session) or []
        if row["gaps_sha256"] == manifest_digest
    }
    pending = capacity_blocked or any(_row_pending(rows.get(key)) for key in expected)
    return {
        "pending": pending,
        "capacity_blocked": capacity_blocked,
        "manifest_present": manifest_present,
        "manifest_sha256": manifest_digest,
    }


def _row_pending(row: dict | None) -> bool:
    """Fail closed for incomplete legacy rows and clipped archive ranges."""
    if row is None or row.get("status") not in TERMINAL:
        return True
    if row["status"] in (FILLED, EMPTY):
        truncated = row.get("truncated_seconds")
        return not valid_seconds(truncated) or truncated > 0
    if row["status"] == SKIPPED:
        return not isinstance(row.get("incomplete_audio"), dict)
    return False


def _manifest_capacity_blocked(manifest: dict) -> bool:
    """Fail closed when the gap ledger reports omitted recovery evidence."""
    count = manifest.get("truncated", 0)
    if type(count) is not int or count < 0:
        return True
    if count:
        return True
    for interval in manifest["intervals"]:
        if not isinstance(interval, dict):
            return True
        for field in ("ranges_truncated", "unlocated_truncated"):
            count = interval.get(field, 0)
            if type(count) is not int or count < 0 or count:
                return True
    return False


def _read_gap_manifest(session_dir: Path) -> dict | None:
    """Read a small, non-symlink gap manifest for its fixed loss counters."""
    path = STT_GAPS.at(session_dir)
    try:
        if path.is_symlink() or not path.is_file():
            return None
        with path.open("rb") as handle:
            raw = handle.read(MAX_GAP_MANIFEST_BYTES + 1)
        if len(raw) > MAX_GAP_MANIFEST_BYTES:
            return None
        value = json.loads(raw)
    except (OSError, ValueError, RecursionError, OverflowError):
        return None
    if (
        not isinstance(value, dict)
        or value.get("schema") not in SIDECAR_SCHEMAS
        or not isinstance(value.get("intervals"), list)
    ):
        return None
    return value


def _positive_count(value: object) -> bool:
    """Whether a manifest overflow counter records at least one lost item."""
    return type(value) is int and value > 0


def _valid_reason_code(value: object) -> bool:
    """Accept only fixed lower-case reason identifiers from the sidecar."""
    return (
        isinstance(value, str)
        and value.isascii()
        and value.replace("_", "").isalnum()
        and value.islower()
    )


def _valid_slice_reason(value: str) -> bool:
    """Validate a short, content-free slice failure cause."""
    return (
        isinstance(value, str)
        and 1 <= len(value) <= 64
        and value.isascii()
        and value.replace("_", "").isalnum()
    )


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
    try:
        return type(value) in (int, float) and math.isfinite(value) and value >= 0
    except OverflowError:
        return False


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
        and _valid_incomplete_audio(row.get("incomplete_audio"))
        and _valid_slice_progress(row.get("provenance", {}).get("slices"))
    )


def _valid_incomplete_audio(value: object) -> bool:
    """Validate optional fixed source-loss data on a parent interval row."""
    if value is None:
        return True
    return (
        isinstance(value, dict)
        and _valid_reason_code(value.get("reason", ""))
        and value.get("notice") == INCOMPLETE_AUDIO_NOTICE
    )


def _valid_slice_progress(value: object) -> bool:
    """Bound and validate per-slice replay state stored in a parent row."""
    if value is None:
        return True
    if not isinstance(value, list) or len(value) > 256:
        return False
    keys: set[str] = set()
    for item in value:
        if not isinstance(item, dict):
            return False
        key = item.get("key")
        text = item.get("text", "")
        attempts = item.get("attempts")
        piece = item.get("piece")
        start = item.get("start_sample")
        end = item.get("end_sample")
        if (
            not isinstance(key, str)
            or len(key) > 40
            or key in keys
            or type(piece) is not int
            or piece < 0
            or type(start) is not int
            or type(end) is not int
            or start < 0
            or end <= start
            or key != f"{piece}:{start}:{end}"
            or item.get("status") not in ("running", FILLED, EMPTY, FAILED)
            or not isinstance(text, str)
            or len(text) > MAX_TEXT_CHARS
            or type(attempts) is not int
            or not 0 <= attempts <= MAX_SLICE_ATTEMPTS
            or not (item.get("reason") is None or _valid_slice_reason(item["reason"]))
        ):
            return False
        keys.add(key)
    return True


def load_rows(session_dir: Path | str) -> list[dict] | None:
    """Every row of the sidecar, or None when it must be treated as absent."""
    path = STT_GAP_FILLS.at(Path(session_dir))
    try:
        if path.is_symlink() or not path.is_file():
            return None
        with path.open("rb") as handle:
            data = handle.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            return None
    except OSError:
        log.debug("gap fill sidecar unreadable", exc_info=True)
        return None
    return _decode_rows(data)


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
    atomic_write_bytes(STT_GAP_FILLS.at(Path(session_dir)), data)


def read_gap_fill_snapshot(session_dir: Path | str) -> GapFillSnapshot:
    """Read sidecar bytes once, then hash and project from that same snapshot.

    Missing is distinct from a present empty file. Readable malformed or stale
    bytes retain their digest but produce no fills. Unsafe, oversized, or
    unstable files are unavailable and produce no digest or fills. Never raises.
    """
    path = STT_GAP_FILLS.at(Path(session_dir))
    incomplete_audio = incomplete_audio_status(session_dir)
    notice = incomplete_audio["notice"] if incomplete_audio else None
    reasons = tuple(incomplete_audio["reasons"]) if incomplete_audio else ()
    metadata = {
        "incomplete_audio_notice": notice,
        "incomplete_audio_reasons": reasons,
    }
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return GapFillSnapshot(ABSENT, None, **metadata)
    except OSError:
        log.debug("gap fill sidecar unavailable", exc_info=True)
        return GapFillSnapshot(UNAVAILABLE, None, **metadata)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_BYTES:
            return GapFillSnapshot(UNAVAILABLE, None, **metadata)
        data = bytearray()
        while len(data) <= MAX_BYTES:
            chunk = os.read(fd, min(65536, MAX_BYTES + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        after = os.fstat(fd)
        identity_before = (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
            before.st_ctime_ns,
        )
        identity_after = (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        )
        if (
            len(data) > MAX_BYTES
            or identity_before != identity_after
            or len(data) != after.st_size
        ):
            return GapFillSnapshot(UNAVAILABLE, None)
        raw = bytes(data)
        sidecar_digest = hashlib.sha256(raw).hexdigest()
        rows = _decode_rows(raw)
        if rows is None:
            return GapFillSnapshot(PRESENT, sidecar_digest, **metadata)
        if not rows:
            return GapFillSnapshot(PRESENT, sidecar_digest, **metadata)
        digest = gaps_digest(session_dir)
        if digest is None or any(row["gaps_sha256"] != digest for row in rows):
            return GapFillSnapshot(PRESENT, sidecar_digest, **metadata)
        fills = [r for r in rows if r["status"] == FILLED and r["text"].strip()]
        return GapFillSnapshot(
            PRESENT,
            sidecar_digest,
            tuple(sorted(fills, key=lambda r: r["start_s"])),
            **metadata,
        )
    except (OSError, ValueError, RecursionError):
        log.debug("gap fills unavailable", exc_info=True)
        return GapFillSnapshot(UNAVAILABLE, None, **metadata)
    finally:
        os.close(fd)


def read_gap_fills(session_dir: Path | str) -> list[dict]:
    """Recovered windows to overlay on a transcript, in session-clock order."""
    return list(read_gap_fill_snapshot(session_dir).fills)
