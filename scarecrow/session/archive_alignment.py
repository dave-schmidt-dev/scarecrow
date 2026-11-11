"""Versioned host-clock alignment sidecar for raw archive assets.

``archive_alignment.json`` records, per completed raw asset, where its archive
frames sit on the shared ``time.monotonic_ns()`` host clock, so a mic asset
and a system asset of one recording can be placed on one timeline. It is
written atomically by ``ArchiveRegistry.terminal`` and never edited by readers.
A recording without the file (every recording made before it existed) has no
alignment and reads exactly as before.

Schema ``scarecrow.archive_alignment.v1``::

    {schema, recording_id, assets: [{
        audio_asset_id, source, segment_id, sample_rate, written_frames,
        clock, method, monotonic_start_ns, anchors: [[frame, ns], ...],
        mapped_end_frame, anchors_truncated, reanchor_tolerance_ns,
        max_residual_ns, unknown_reason}]}

Frame ``f`` with ``anchors[i][0] <= f < anchors[i+1][0]`` (or ``f <
mapped_end_frame`` for the last anchor) is at ``anchors[i][1] + (f -
anchors[i][0]) * 1e9 / sample_rate``. Frames before the first anchor or at
or after ``mapped_end_frame`` are unmapped.
"""

from __future__ import annotations

from pathlib import Path

from scarecrow.session.archive_spans import (
    MAX_ASSETS,
    ArchiveSpanError,
    _read_json,
    atomic_json,
)
from scarecrow.session_layout import ARCHIVE_ALIGNMENT
from scarecrow.source_clock_stamp import HOST_CLOCK, MAX_ANCHORS, STAMP_METHODS

ALIGNMENT_NAME = ARCHIVE_ALIGNMENT.name
ALIGNMENT_SCHEMA = "scarecrow.archive_alignment.v1"
MAX_ALIGNMENT_BYTES = 1024 * 1024
_ENTRY_KEYS = frozenset(
    {
        "audio_asset_id",
        "source",
        "segment_id",
        "sample_rate",
        "written_frames",
        "clock",
        "method",
        "monotonic_start_ns",
        "anchors",
        "mapped_end_frame",
        "anchors_truncated",
        "reanchor_tolerance_ns",
        "max_residual_ns",
        "unknown_reason",
    }
)


def publish_archive_alignment(session_dir, recording_id, entries) -> None:
    """Atomically replace the sidecar with ``entries`` (one per asset)."""
    atomic_json(
        ARCHIVE_ALIGNMENT.at(Path(session_dir)),
        {
            "schema": ALIGNMENT_SCHEMA,
            "recording_id": recording_id,
            "assets": list(entries),
        },
    )


def _nonneg_int(value) -> bool:
    return type(value) is int and value >= 0


def _check_entry(entry, asset) -> None:
    if not isinstance(entry, dict) or set(entry) != _ENTRY_KEYS:
        raise ArchiveSpanError("invalid alignment entry schema")
    if any(
        entry[key] != asset[key]
        for key in (
            "audio_asset_id",
            "source",
            "segment_id",
            "sample_rate",
            "written_frames",
        )
    ):
        raise ArchiveSpanError("alignment/registry asset mismatch")
    if entry["clock"] != HOST_CLOCK or entry["method"] not in STAMP_METHODS:
        raise ArchiveSpanError("unknown alignment clock or method")
    anchors = entry["anchors"]
    if not isinstance(anchors, list) or len(anchors) > MAX_ANCHORS:
        raise ArchiveSpanError("invalid alignment anchors")
    previous = None
    for anchor in anchors:
        if (
            not isinstance(anchor, list)
            or len(anchor) != 2
            or not all(_nonneg_int(v) for v in anchor)
            or anchor[0] >= entry["written_frames"]
            or (
                previous is not None
                and (anchor[0] <= previous[0] or anchor[1] <= previous[1])
            )
        ):
            raise ArchiveSpanError("invalid or unordered alignment anchor")
        previous = anchor
    start = entry["monotonic_start_ns"]
    expected_start = anchors[0][1] if anchors and anchors[0][0] == 0 else None
    end = entry["mapped_end_frame"]
    reason = entry["unknown_reason"]
    if (
        start != expected_start
        or (start is not None and not _nonneg_int(start))
        or not _nonneg_int(end)
        or end > entry["written_frames"]
        or (previous is not None and end <= previous[0])
        or type(entry["anchors_truncated"]) is not bool
        or not _nonneg_int(entry["reanchor_tolerance_ns"])
        or not _nonneg_int(entry["max_residual_ns"])
        or (reason is not None and (not isinstance(reason, str) or not reason))
        or (not anchors and reason is None)
    ):
        raise ArchiveSpanError("invalid alignment values")


def load_archive_alignment(session_dir, registry):
    """Return the validated sidecar for a validated registry, or None if absent.

    Args:
        session_dir: The recording directory.
        registry: The dict ``load_archive_spans`` returned for this recording.

    Returns:
        A detached dict keyed ``audio_asset_id -> entry``, or None when the
        recording has no sidecar (older recordings).

    Raises:
        ArchiveSpanError: The sidecar exists but is malformed, foreign, or
            disagrees with the registry. Readers must not guess around it.
    """
    path = ARCHIVE_ALIGNMENT.at(Path(session_dir))
    if not path.exists() and not path.is_symlink():
        return None
    value = _read_json(path, MAX_ALIGNMENT_BYTES)
    if (
        not isinstance(value, dict)
        or set(value) != {"schema", "recording_id", "assets"}
        or value["schema"] != ALIGNMENT_SCHEMA
        or value["recording_id"] != registry.get("recording_id")
        or not isinstance(value["assets"], list)
        or len(value["assets"]) > MAX_ASSETS
    ):
        raise ArchiveSpanError("alignment schema/recording mismatch")
    assets = {asset["audio_asset_id"]: asset for asset in registry["assets"]}
    result = {}
    for entry in value["assets"]:
        stem = entry.get("audio_asset_id") if isinstance(entry, dict) else None
        if stem not in assets or stem in result:
            raise ArchiveSpanError("unregistered or duplicate alignment asset")
        _check_entry(entry, assets[stem])
        result[stem] = entry
    return result


def frame_to_monotonic_ns(entry, frame):
    """Map one archive frame of a validated entry to host time, or None."""
    if type(frame) is not int or not 0 <= frame < entry["mapped_end_frame"]:
        return None
    anchor = None
    for candidate in entry["anchors"]:
        if candidate[0] > frame:
            break
        anchor = candidate
    if anchor is None:
        return None
    return anchor[1] + (frame - anchor[0]) * 1_000_000_000 // entry["sample_rate"]
