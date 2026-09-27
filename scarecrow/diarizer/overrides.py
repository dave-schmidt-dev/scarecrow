"""Reading and writing per-session and per-segment speaker overrides."""

from __future__ import annotations

import json
from pathlib import Path

from .diar_pipeline import log

# ---------------------------------------------------------------------------
# Per-session overrides (review-pass output)
# ---------------------------------------------------------------------------

_OVERRIDES_FILENAME = "speakers.json"
_OVERRIDES_VERSION = 1


def _overrides_path(session_dir: Path) -> Path:
    return session_dir / _OVERRIDES_FILENAME


def load_speaker_overrides(session_dir: Path) -> dict[str, str] | None:
    """Return cluster→name mappings from ``speakers.json``, or None.

    None means the file is absent, malformed, or contains no usable mappings.
    Empty-string values are filtered out so a skip becomes "use the fallback."
    """
    path = _overrides_path(session_dir)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        log.warning("Failed to read speaker overrides: %s", path)
        return None
    mappings = data.get("mappings")
    if not isinstance(mappings, dict):
        return None
    filtered = {str(k): str(v).strip() for k, v in mappings.items() if str(v).strip()}
    return filtered or None


_SEG_OVERRIDES_FILENAME = "speakers_segments.json"
_SEG_OVERRIDES_VERSION = 1


def _load_segment_overrides(session_dir: Path, segment: int) -> dict[str, str] | None:
    """Return the label→name map for *segment* from ``speakers_segments.json``.

    Reads the per-segment provenance file written by the offline labeler.
    Returns ``None`` when the file is absent, malformed, or contains no entry
    for *segment*.

    Args:
        session_dir: Session directory that may contain ``speakers_segments.json``.
        segment: 1-based segment number to look up.

    Returns:
        A ``{label: name}`` mapping for this segment, or ``None`` if unavailable.
    """
    path = session_dir / _SEG_OVERRIDES_FILENAME
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        seg_map: dict[int, dict[str, str]] = {
            int(seg_str): {lbl: name for lbl, name in decisions.items()}
            for seg_str, decisions in data.get("segments", {}).items()
        }
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        log.debug("Could not read %s: %s", path, exc)
        return None
    return seg_map.get(segment) or None


def save_segment_overrides(
    session_dir: Path,
    segments_provenance: dict[str, dict[str, str]],
) -> None:
    """Atomically write ``speakers_segments.json`` to *session_dir*.

    Args:
        session_dir: Session directory.
        segments_provenance: Mapping ``{seg_str: {label: name}}`` to persist.
    """
    payload = {"version": _SEG_OVERRIDES_VERSION, "segments": segments_provenance}
    path = session_dir / _SEG_OVERRIDES_FILENAME
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(path)


def save_speaker_overrides(session_dir: Path, mappings: dict[str, str]) -> None:
    """Write cluster→name mappings to ``speakers.json``.

    Empty-string values are dropped before writing. Existing files are
    overwritten atomically (write to temp, then rename).
    """
    cleaned = {str(k): str(v).strip() for k, v in mappings.items() if str(v).strip()}
    payload = {"version": _OVERRIDES_VERSION, "mappings": cleaned}
    path = _overrides_path(session_dir)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(path)
