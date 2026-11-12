"""Before-and-after checks for debug retention: tree manifest and reader snapshot.

Both return names, numbers and ids only, never file contents. The retention
script compares them around every apply and stops on the first difference.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

from scarecrow.poststop_speaker_reconciliation import archive_recording_id
from scarecrow.recording_document import RecordingDocumentError
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.session.archive_spans import ArchiveSpanError, load_archive_spans
from scarecrow.source_sample_clock import canonical_digest
from scarecrow.turn_audio_map import CAPTURE_SOURCES, build_turn_audio_map


def tree_manifest(recording: Path) -> dict[str, tuple[str, int, int]]:
    """Return relative path to ``(type, size, mtime_ns)`` for every entry.

    Args:
        recording: The recording directory to walk with ``lstat``.

    Returns:
        A dict keyed by POSIX-relative paths. Types are ``file``, ``dir``,
        ``symlink``, or ``other``. Names and numbers only.

    Raises:
        OSError: When a directory cannot be listed or an entry vanishes during
            the walk, so an incomplete manifest never compares equal.
    """
    recording = Path(recording)
    result: dict[str, tuple[str, int, int]] = {}

    def walk(directory: Path) -> None:
        for name in sorted(os.listdir(directory)):
            path = directory / name
            rel = path.relative_to(recording).as_posix()
            st = os.lstat(path)
            if stat.S_ISLNK(st.st_mode):
                kind = "symlink"
            elif stat.S_ISDIR(st.st_mode):
                kind = "dir"
            elif stat.S_ISREG(st.st_mode):
                kind = "file"
            else:
                kind = "other"
            result[rel] = (kind, st.st_size, st.st_mtime_ns)
            if kind == "dir":
                walk(path)

    walk(recording)
    return result


def reader_snapshot(recording: Path) -> dict:
    """Return counts and ids a concurrent writer would change.

    Args:
        recording: The recording directory.

    Returns:
        Registry digest or load-error text, turn-map exact/partial/unlocated
        counts per source, membership-proven entry count, and selected summary
        version id. Counts and ids only. The document counts are skipped for a
        recording with no Trash ledger entry, because loading its document
        would create one at the recordings root.
    """
    recording = Path(recording)
    snapshot: dict = {
        "turn_map": {
            source: {"exact": 0, "partial": 0, "unlocated": 0}
            for source in CAPTURE_SOURCES
        },
        "membership_proven_count": 0,
        "selected_summary_version_id": None,
    }
    try:
        rid = archive_recording_id(recording, recording.name)
        registry = load_archive_spans(recording, rid)
        snapshot["registry_digest"] = canonical_digest(registry)
    except (ArchiveSpanError, OSError, ValueError, TypeError, KeyError) as exc:
        snapshot["registry_digest"] = f"error: {exc}"
    audio_map = build_turn_audio_map(recording)
    if audio_map.available:
        summary = audio_map.summary()
        snapshot["turn_map"] = {
            source: {
                status: int(summary["sources"][source][status])
                for status in ("exact", "partial", "unlocated")
            }
            for source in CAPTURE_SOURCES
        }
    try:
        store = RecordingDocumentStore(recording.parent)
        fence = store.trash_fence
        # A load takes a reader permit, which creates the ledger entry or its
        # lock file when either is missing; skip rather than write.
        lock = fence.root / fence.directory / (fence._key(recording.name) + ".lock")
        if fence.read(recording.name) is None or not lock.is_file():
            snapshot["membership_proven_count"] = "skipped: no ledger entry"
            return snapshot
        doc = store.load_document(recording.name, _resolve_summary=False)
        snapshot["membership_proven_count"] = sum(
            1 for entry in doc.entries if entry.membership_proven
        )
        selected = doc.summary_selection or {}
        snapshot["selected_summary_version_id"] = selected.get("version_id")
    except (RecordingDocumentError, OSError, ValueError, TypeError, KeyError) as exc:
        snapshot["membership_proven_count"] = f"error: {exc}"
        snapshot["selected_summary_version_id"] = None
    return snapshot
