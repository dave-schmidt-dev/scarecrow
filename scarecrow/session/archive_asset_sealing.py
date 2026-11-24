"""Deferred, bounded content seals for closed capture assets."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from pathlib import Path

from scarecrow.session.archive_asset_files import (
    MAX_SEAL_ASSET_BYTES,
    ArchiveSpanError,
    asset_path,
    seal_asset_sha256,
)
from scarecrow.session.archive_spans import (
    MAX_REGISTRY_BYTES,
    _read_json,
    atomic_json,
    load_archive_spans,
)
from scarecrow.session.audio_compaction import _load_record, _valid_entry
from scarecrow.session_layout import ARCHIVE_SPANS

log = logging.getLogger(__name__)

MAX_SEAL_TOTAL_BYTES = 2 * 1024**3
MAX_SEAL_TOTAL_SECONDS = 30.0


def seal_closed_audio_assets(
    session_dir: Path | str,
    *,
    progress: Callable[[str], object] | None = None,
) -> dict[str, int]:
    """Add content digests to audio files still matching their Stop witness.

    The post-call worker owns this bounded pass. A missing registry is a normal
    legacy condition. No legacy file is hashed without an identity witness
    recorded when its writer closed.

    Args:
        session_dir: Closed recording directory.
        progress: Optional status callback, called only when work is pending.

    Returns:
        Counts of assets sealed and assets that could not be sealed.
    """
    result = {"sealed": 0, "unavailable": 0}
    session = Path(session_dir)
    registry_path = ARCHIVE_SPANS.at(session)
    if session.is_symlink() or not session.is_dir() or registry_path.is_symlink():
        return result
    if not registry_path.exists():
        return result
    try:
        raw_registry = _read_json(registry_path, MAX_REGISTRY_BYTES)
        recording_id = (
            raw_registry.get("recording_id") if isinstance(raw_registry, dict) else None
        )
        if not isinstance(recording_id, str):
            return result
        registry = load_archive_spans(session, recording_id)
    except (ArchiveSpanError, OSError, TypeError, ValueError):
        log.warning("Closed audio registry unavailable for sealing", exc_info=True)
        return result

    pending = [
        asset
        for asset in registry["assets"]
        if asset.get("terminal_status") == "complete"
        and asset.get("audio_sha256") is None
        and isinstance(asset.get("audio_identity"), list)
    ]
    if not pending:
        return result
    if progress is not None:
        try:
            progress("Verifying closed audio")
        except Exception:
            log.debug("Audio seal progress callback failed", exc_info=True)

    deadline = time.monotonic() + MAX_SEAL_TOTAL_SECONDS
    bytes_remaining = MAX_SEAL_TOTAL_BYTES
    compaction = _load_record(session)
    for asset in pending:
        identity = asset["audio_identity"]
        digest = None
        try:
            path = asset_path(session, asset)
            compacted = _compaction_digest(
                compaction,
                asset,
                path,
                identity,
            )
            if compacted is not None:
                digest = compacted
            elif path.suffix == ".wav":
                size = identity[2]
                if (
                    size <= bytes_remaining
                    and size <= MAX_SEAL_ASSET_BYTES
                    and time.monotonic() < deadline
                ):
                    digest = seal_asset_sha256(
                        session,
                        asset,
                        path,
                        identity,
                        deadline=deadline,
                        max_bytes=bytes_remaining,
                    )
                    bytes_remaining -= size
            if digest is None:
                result["unavailable"] += 1
                continue
            asset["audio_sha256"] = digest
            result["sealed"] += 1
        except (ArchiveSpanError, OSError, ValueError, TypeError):
            result["unavailable"] += 1
            log.debug(
                "Closed audio asset was not sealed: %s",
                asset.get("audio_asset_id"),
                exc_info=True,
            )
        if time.monotonic() >= deadline:
            result["unavailable"] += sum(
                1 for remaining in pending if remaining.get("audio_sha256") is None
            )
            break

    if result["sealed"]:
        try:
            current = _read_json(registry_path, MAX_REGISTRY_BYTES)
            if current != raw_registry:
                log.warning("Closed audio registry changed during sealing")
                return result
            atomic_json(registry_path, registry)
        except (ArchiveSpanError, OSError, ValueError, TypeError):
            log.warning("Could not publish closed audio seals", exc_info=True)
            result["unavailable"] += result["sealed"]
            result["sealed"] = 0
    return result


def _compaction_digest(compaction, asset, path, expected_identity):
    """Reuse a compaction hash only when it cites this Stop-time WAV identity."""
    if not isinstance(compaction, dict) or path.suffix not in {".wav", ".flac"}:
        return None
    row = compaction.get("assets", {}).get(asset.get("audio_asset_id"))
    if (
        not isinstance(row, dict)
        or not _valid_entry(row)
        or row["original"]["descriptor"] != expected_identity
        or row["frames"] != asset.get("written_frames")
        or row["sample_rate"] != asset.get("sample_rate")
        or row["channels"] != len(asset.get("channel_layout", []))
    ):
        return None
    if path.suffix == ".wav":
        return row["original"]["sha256"]
    return row["flac"]["sha256"]
