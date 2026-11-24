"""Read-only, file-bound audio targets for recording detail transcript rows."""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from scarecrow.recording_document import compute_entry_digest
from scarecrow.session.archive_asset_files import (
    SUPPORT_ROLE,
    ArchiveSpanError,
    asset_path,
    canonical_asset_id,
)

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_MAX_FRAME = 1 << 63
_MAX_SEEK_FILE_BYTES = 16 * 1024**3
_MAX_QUOTE_RANGES = 64


def _stat_identity(value: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        value.st_dev,
        value.st_ino,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def _file_fingerprint(session: Path, path: Path) -> dict[str, int] | None:
    """Return a no-follow file lease for a contained archive asset."""
    try:
        relative = path.relative_to(session)
    except ValueError:
        return None
    parts = relative.parts
    if not parts or len(parts) > 2 or any(part in {"", ".", ".."} for part in parts):
        return None
    try:
        canonical_asset_id(path.name)
    except ArchiveSpanError:
        return None
    opened: list[int] = []
    try:
        parent_fd = os.open(session, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        opened.append(parent_fd)
        for component in parts[:-1]:
            parent_fd = os.open(
                component,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=parent_fd,
            )
            opened.append(parent_fd)
        fd = os.open(
            parts[-1],
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=parent_fd,
        )
        opened.append(fd)
        before = os.fstat(fd)
        current = os.stat(parts[-1], dir_fd=parent_fd, follow_symlinks=False)
        if (
            not stat.S_ISREG(before.st_mode)
            or not 0 < before.st_size <= _MAX_SEEK_FILE_BYTES
            or before.st_mtime_ns < 0
            or _stat_identity(before) != _stat_identity(current)
            or _stat_identity(before) != _stat_identity(os.fstat(fd))
        ):
            return None
        return {"byte_count": before.st_size, "modified_ns": before.st_mtime_ns}
    except OSError:
        return None
    finally:
        for fd in reversed(opened):
            os.close(fd)


def _valid_range(value: object, asset_frames: int) -> bool:
    return (
        type(value) is dict
        and set(value) == {"start_frame", "end_frame", "precision"}
        and type(value["start_frame"]) is int
        and type(value["end_frame"]) is int
        and isinstance(value["precision"], str)
        and 0 <= value["start_frame"] < value["end_frame"] <= asset_frames
        and value["end_frame"] < _MAX_FRAME
        and value["precision"] in {"word_timed", "stt_chunk"}
    )


class RecordingAudioSeekProjector:
    """Lazily resolve exact per-entry ranges for one paged detail response."""

    def __init__(
        self,
        session_dir: Path | str,
        recording_id: str,
        transcript_sha256: str,
    ) -> None:
        self.session = Path(session_dir)
        self.recording_id = recording_id
        self.transcript_sha256 = transcript_sha256
        self._prepared = False
        self._import_receipt: dict[str, Any] | None = None
        self._import_events: dict[int, dict[str, Any]] = {}
        self._import_reason: str | None = None
        self._audio_map = None
        self._assets: dict[str, dict[str, Any]] = {}
        self._range_cache: dict[str, dict[str, Any] | None] = {}
        self._compaction_loaded = False
        self._compaction_record: dict[str, Any] | None = None

    def for_entry(self, entry: Mapping[str, Any]) -> dict[str, object] | None:
        """Return bridge fields for a transcript row, or None for non-transcript."""
        if entry.get("entry_type") != "transcript":
            return None
        self._prepare()
        entry_id = entry.get("entry_id")
        source_digest = entry.get("source_digest")
        if (
            not isinstance(entry_id, str)
            or len(entry_id) > 256
            or not isinstance(source_digest, str)
            or _SHA256.fullmatch(source_digest) is None
        ):
            return {"audio_seek": self._unavailable(entry, "entry_identity_invalid")}
        if self._import_receipt is not None or self._import_reason is not None:
            target = self._import_target(entry)
        else:
            target = self._archive_target(entry)
        # Old recordings without trustworthy audio evidence keep their
        # established bridge shape. Seek metadata is additive only when the
        # recording has a usable evidence map or an explicit per-entry result.
        if target.get("status") == "unavailable" and target.get("reason") in {
            "audio_map_unavailable",
            "audio_identity_unavailable",
        }:
            return None
        return {"audio_seek": target}

    def _prepare(self) -> None:
        if self._prepared:
            return
        self._prepared = True
        if self.session.is_symlink() or not self.session.is_dir():
            self._import_reason = "recording_unavailable"
            return
        from scarecrow.audio_import_receipt import (
            RECEIPT_FILENAME,
            validate_audio_import,
        )

        receipt_path = self.session / RECEIPT_FILENAME
        if receipt_path.exists() or receipt_path.is_symlink():
            try:
                receipt = validate_audio_import(
                    self.session,
                    verify_audio=False,
                    include_transcript_events=True,
                )
            except (OSError, ValueError, TypeError):
                self._import_reason = "import_receipt_invalid"
                return
            if (
                receipt.get("recording_id") != self.recording_id
                or receipt.get("transcript_sha256") != self.transcript_sha256
                or not isinstance(receipt.get("transcript_events"), list)
            ):
                self._import_reason = "import_receipt_binding_mismatch"
                return
            self._import_receipt = receipt
            self._import_events = {
                index: event
                for index, event in enumerate(receipt["transcript_events"])
                if isinstance(event, dict)
            }
            return
        from scarecrow.turn_audio_map import build_turn_audio_map

        try:
            self._audio_map = build_turn_audio_map(self.session, self.recording_id)
        except (ArchiveSpanError, OSError, ValueError, TypeError):
            self._audio_map = None
            return
        registry = getattr(self._audio_map, "_registry", None)
        if isinstance(registry, dict):
            self._assets = {
                asset["audio_asset_id"]: asset
                for asset in registry.get("assets", [])
                if isinstance(asset, dict)
                and isinstance(asset.get("audio_asset_id"), str)
            }

    def _base(
        self,
        entry: Mapping[str, Any],
        status: str,
        *,
        reason: str | None = None,
        source: str | None = None,
        precision: str | None = None,
        ranges: list[dict[str, object]] | None = None,
    ) -> dict[str, object]:
        result: dict[str, object] = {
            "status": status,
            "entry_id": entry.get("entry_id"),
            "source_digest": entry.get("source_digest"),
            "source": source if source in {"mic", "sys"} else None,
            "precision": precision,
            "ranges": ranges or [],
        }
        if reason is not None:
            result["reason"] = reason
        return result

    def _unavailable(
        self, entry: Mapping[str, Any], reason: str, *, source: str | None = None
    ) -> dict[str, object]:
        return self._base(entry, "unavailable", reason=reason, source=source)

    def _import_target(self, entry: Mapping[str, Any]) -> dict[str, object]:
        receipt = self._import_receipt
        source = entry.get("source") if isinstance(entry.get("source"), str) else None
        if receipt is None:
            return self._unavailable(
                entry, self._import_reason or "import_receipt_invalid", source=source
            )
        line_index = entry.get("line_index")
        if type(line_index) is not int or entry.get("entry_id") != f"line_{line_index}":
            return self._unavailable(entry, "import_entry_unanchored", source=source)
        event = self._import_events.get(line_index)
        if (
            event is None
            or event.get("type") != "transcript"
            or event.get("source") != "sys"
            or source != "sys"
            or compute_entry_digest(event) != entry.get("source_digest")
        ):
            return self._unavailable(
                entry, "import_entry_binding_mismatch", source=source
            )
        audio_range = event.get("import_audio_range")
        asset_frames = receipt.get("frames")
        if type(asset_frames) is not int or not _valid_range(audio_range, asset_frames):
            return self._unavailable(entry, "import_range_unavailable", source="sys")
        from scarecrow.audio_import_receipt import AUDIO_FILENAME

        path = self.session / AUDIO_FILENAME
        fingerprint = _file_fingerprint(self.session, path)
        if (
            fingerprint is None
            or fingerprint["byte_count"] != receipt.get("audio_bytes")
            or receipt.get("audio_file") != AUDIO_FILENAME
        ):
            return self._unavailable(
                entry, "import_audio_identity_unavailable", source="sys"
            )
        precision = "exact" if audio_range["precision"] == "word_timed" else "stt_chunk"
        item = {
            "audio_asset_id": "audio_sys",
            "file": AUDIO_FILENAME,
            "start_frame": audio_range["start_frame"],
            "end_frame": audio_range["end_frame"],
            "sample_rate": receipt["sample_rate"],
            "asset_frames": asset_frames,
            "audio_sha256": receipt["audio_sha256"],
            **fingerprint,
        }
        return self._base(
            entry, "seekable", source="sys", precision=precision, ranges=[item]
        )

    def _archive_target(self, entry: Mapping[str, Any]) -> dict[str, object]:
        source = entry.get("source") if isinstance(entry.get("source"), str) else None
        audio_map = self._audio_map
        if audio_map is None or not audio_map.available:
            return self._unavailable(entry, "audio_map_unavailable", source=source)
        line_index = entry.get("line_index")
        if type(line_index) is not int or entry.get("entry_id") != f"line_{line_index}":
            return self._unavailable(entry, "entry_unanchored", source=source)
        turn = audio_map.turn(f"line-{line_index}")
        if (
            turn is None
            or audio_map.source_digest_for_turn(f"line-{line_index}")
            != entry.get("source_digest")
            or turn.get("source") != source
            or source not in {"mic", "sys"}
        ):
            return self._unavailable(
                entry, "entry_audio_binding_mismatch", source=source
            )
        if turn.get("status") != "exact":
            reason = (
                "audio_range_partial"
                if turn.get("status") == "partial"
                else "audio_range_unlocated"
            )
            return self._unavailable(entry, reason, source=source)
        ranges = turn.get("ranges")
        if not isinstance(ranges, list) or not ranges:
            return self._unavailable(entry, "audio_range_unlocated", source=source)
        if len(ranges) > _MAX_QUOTE_RANGES:
            return self._unavailable(entry, "audio_range_capacity", source=source)
        items = []
        for source_range in ranges:
            item = self._archive_range(source_range, source)
            if item is None:
                return self._unavailable(
                    entry, "audio_identity_unavailable", source=source
                )
            items.append(item)
        support = [item.get("asset_role") == SUPPORT_ROLE for item in items]
        if all(support):
            for item in items:
                item.pop("asset_role", None)
            return self._base(
                entry,
                "quote_only",
                reason="aec_support_only",
                source=source,
                precision="exact",
                ranges=items,
            )
        if any(support):
            return self._unavailable(
                entry, "mixed_audio_sources_unsupported", source=source
            )
        return self._base(
            entry, "seekable", source=source, precision="exact", ranges=items[:1]
        )

    def _archive_range(
        self, source_range: object, source: str
    ) -> dict[str, object] | None:
        if not isinstance(source_range, dict):
            return None
        try:
            asset_id = canonical_asset_id(source_range.get("audio_asset_id"))
        except ArchiveSpanError:
            return None
        asset = self._assets.get(asset_id)
        if (
            asset is None
            or asset.get("source") != source
            or type(asset.get("written_frames")) is not int
            or not _valid_capture_range(source_range, asset["written_frames"])
        ):
            return None
        file_binding = self._range_cache.get(asset_id)
        if file_binding is None and asset_id not in self._range_cache:
            file_binding = self._capture_file_binding(asset_id, asset)
            self._range_cache[asset_id] = file_binding
        if file_binding is None:
            return None
        item = {
            "audio_asset_id": asset_id,
            "file": file_binding["file"],
            "start_frame": source_range["start_frame"],
            "end_frame": source_range["end_frame"],
            "sample_rate": source_range["sample_rate"],
            "asset_frames": asset["written_frames"],
            "audio_sha256": file_binding["audio_sha256"],
            "byte_count": file_binding["byte_count"],
            "modified_ns": file_binding["modified_ns"],
        }
        if asset.get("asset_role") is not None:
            item["asset_role"] = asset["asset_role"]
        return item

    def _capture_file_binding(
        self, asset_id: str, asset: dict[str, Any]
    ) -> dict[str, Any] | None:
        try:
            path = asset_path(self.session, asset)
        except ArchiveSpanError:
            return None
        digest, stored_size = self._durable_digest(asset_id, asset, path)
        if digest is None:
            return None
        fingerprint = _file_fingerprint(self.session, path)
        if fingerprint is None or (
            stored_size is not None and fingerprint["byte_count"] != stored_size
        ):
            return None
        return {
            "file": path.name,
            "audio_sha256": digest,
            **fingerprint,
        }

    def _durable_digest(
        self, asset_id: str, asset: dict[str, Any], path: Path
    ) -> tuple[str | None, int | None]:
        if path.suffix == ".wav":
            digest = asset.get("audio_sha256")
            if isinstance(digest, str) and _SHA256.fullmatch(digest):
                return digest, None
        self._load_compaction_record()
        row = (self._compaction_record or {}).get("assets", {}).get(asset_id)
        if not isinstance(row, dict):
            return None, None
        from scarecrow.session.audio_compaction import _valid_entry

        if (
            not _valid_entry(row)
            or row["frames"] != asset.get("written_frames")
            or row["sample_rate"] != asset.get("sample_rate")
            or row["channels"] != len(asset.get("channel_layout", []))
        ):
            return None, None
        if path.suffix == ".wav":
            return row["original"]["sha256"], row["original"]["byte_count"]
        if path.suffix == ".flac":
            return row["flac"]["sha256"], row["flac"]["byte_count"]
        return None, None

    def _load_compaction_record(self) -> None:
        if self._compaction_loaded:
            return
        self._compaction_loaded = True
        from scarecrow.session.audio_compaction import _load_record

        self._compaction_record = _load_record(self.session)


def _valid_capture_range(value: dict[str, Any], asset_frames: int) -> bool:
    return (
        type(value.get("start_frame")) is int
        and type(value.get("end_frame")) is int
        and type(value.get("sample_rate")) is int
        and value["sample_rate"] > 0
        and 0 <= value["start_frame"] < value["end_frame"] <= asset_frames
        and value["end_frame"] < _MAX_FRAME
    )
