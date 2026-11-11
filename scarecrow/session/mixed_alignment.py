"""Mixed-playback verdict: may a recording's Mic and System files share one timeline?

``mixed_alignment.json`` is derived from the registry and the host-clock
alignment sidecar (``archive_alignment.json``) and rewritten by
``ArchiveRegistry.terminal`` each time an asset finishes, so it always
reflects every asset finished so far. The Mac library reads it to offer Mixed
playback: one mic file and one system file played together, the system file
shifted by ``sys_offset_ns``. A recording without the file (every recording
made before it existed) has no Mixed playback.

The offset is constant, so it is qualified only when it is right everywhere:

1. exactly one complete mic asset and one complete system asset (a segment
   rotation splits a source across files: ``segmented``; a source never
   captured or never finished: ``missing_source``);
2. both have an alignment entry whose first frame has a host time, whose
   anchors are complete and map every written frame (else ``unaligned``);
3. no anchor of either asset jumps more than the stamp gap threshold from the
   one before it (lost or paused source audio: ``timing_gap``), and at every
   point of the shared timeline the two sources' deviations from their
   first-frame lines differ by at most ``tolerance_ns`` (else ``drift``). Both
   sources may drift from the host clock together; only their difference is
   heard.

Schema ``scarecrow.mixed_alignment.v1``::

    {schema, recording_id, qualified, reason, tolerance_ns, max_deviation_ns,
     sys_offset_ns, assets: [{audio_asset_id, source, sample_rate,
     written_frames, monotonic_start_ns}]}

``reason`` is a code from ``REASONS`` (None when qualified); the reader maps
it to user copy. ``sys_offset_ns`` is ``sys start - mic start`` (None unless
qualified); ``assets`` lists the two files it binds, so a reader can refuse a
verdict whose files have changed.
"""

from __future__ import annotations

import contextlib
from itertools import pairwise
from pathlib import Path

from scarecrow.session.archive_spans import atomic_json
from scarecrow.session_layout import MIXED_ALIGNMENT
from scarecrow.source_clock_stamp import GAP_THRESHOLD_NS, NS_PER_S

MIXED_NAME = MIXED_ALIGNMENT.name
MIXED_SCHEMA = "scarecrow.mixed_alignment.v1"
# Largest Mic-versus-System timing difference accepted for one constant offset.
MIXED_TOLERANCE_NS = 20_000_000
REASONS = ("segmented", "missing_source", "unaligned", "timing_gap", "drift")


def _steps(entry, shift_ns):
    """``(timeline_ns, deviation_ns)`` at each anchor; constant until the next.

    Timeline 0 is the mic's first frame; ``shift_ns`` places this asset on it.
    """
    start, rate = entry["monotonic_start_ns"], entry["sample_rate"]
    return [
        (shift_ns + frame * NS_PER_S // rate, ns - (start + frame * NS_PER_S // rate))
        for frame, ns in entry["anchors"]
    ]


def _deviation_at(steps, position) -> int:
    value = 0
    for at, deviation in steps:
        if at > position:
            break
        value = deviation
    return value


def _largest_jump(steps) -> int:
    deviations = [deviation for _at, deviation in steps]
    return max(
        (abs(b - a) for a, b in pairwise(deviations)),
        default=0,
    )


def _aligned(asset, entry) -> bool:
    return (
        entry is not None
        and asset["terminal_status"] == "complete"
        and entry["unknown_reason"] is None
        and not entry["anchors_truncated"]
        and entry["monotonic_start_ns"] is not None
        and entry["mapped_end_frame"] == asset["written_frames"]
        and asset["written_frames"] > 0
    )


def derive_mixed_alignment(
    recording_id, assets, entries, *, tolerance_ns=MIXED_TOLERANCE_NS
) -> dict:
    """Return the v1 verdict for registry ``assets`` and alignment ``entries``.

    Args:
        recording_id: The recording the registry belongs to.
        assets: Registry asset rows (``archive_spans.json`` ``assets``).
        entries: ``audio_asset_id -> alignment entry`` (sidecar entries).
        tolerance_ns: Largest combined deviation that still qualifies.

    Returns:
        A detached dict in the ``scarecrow.mixed_alignment.v1`` schema.
    """
    by_source = {"mic": [], "sys": []}
    for asset in assets:
        if asset.get("asset_role") == "aec_near_support":
            continue
        by_source.setdefault(asset["source"], []).append(asset)
    verdict = {
        "schema": MIXED_SCHEMA,
        "recording_id": recording_id,
        "qualified": False,
        "reason": None,
        "tolerance_ns": tolerance_ns,
        "max_deviation_ns": None,
        "sys_offset_ns": None,
        "assets": [],
    }
    mics, syss = by_source["mic"], by_source["sys"]
    if len(mics) > 1 or len(syss) > 1:
        verdict["reason"] = "segmented"
        return verdict
    if not mics or not syss:
        verdict["reason"] = "missing_source"
        return verdict
    pair = (mics[0], syss[0])
    verdict["assets"] = [
        {
            "audio_asset_id": asset["audio_asset_id"],
            "source": asset["source"],
            "sample_rate": asset["sample_rate"],
            "written_frames": asset["written_frames"],
            "monotonic_start_ns": (entries.get(asset["audio_asset_id"]) or {}).get(
                "monotonic_start_ns"
            ),
        }
        for asset in pair
    ]
    if not all(_aligned(a, entries.get(a["audio_asset_id"])) for a in pair):
        verdict["reason"] = "unaligned"
        return verdict
    mic, sys = (entries[a["audio_asset_id"]] for a in pair)
    offset = sys["monotonic_start_ns"] - mic["monotonic_start_ns"]
    mic_steps, sys_steps = _steps(mic, 0), _steps(sys, offset)
    relative = max(
        abs(_deviation_at(mic_steps, at) - _deviation_at(sys_steps, at))
        for at, _deviation in mic_steps + sys_steps
    )
    verdict["max_deviation_ns"] = relative
    if max(_largest_jump(mic_steps), _largest_jump(sys_steps)) > GAP_THRESHOLD_NS:
        verdict["reason"] = "timing_gap"
    elif relative > tolerance_ns:
        verdict["reason"] = "drift"
    else:
        verdict["qualified"] = True
        verdict["sys_offset_ns"] = offset
    return verdict


def publish_mixed_alignment(session_dir, recording_id, assets, entries) -> None:
    """Atomically replace the verdict, or remove it if it cannot be written.

    A stale verdict must never outlive the registry it was derived from, so a
    failed write deletes any earlier file before re-raising.
    """
    path = MIXED_ALIGNMENT.at(Path(session_dir))
    try:
        atomic_json(path, derive_mixed_alignment(recording_id, assets, entries))
    except Exception:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        raise
