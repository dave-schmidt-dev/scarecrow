"""Removed lines and roster names for the post-stop live speaker publication.

``publish_live_speakers`` runs once after the recording marker is released and
writes these pieces into the recording document in the same mutation as the
human voice overrides, so every consumer of the effective projection (Recording
detail, corrected text export, HTML/PDF reports, speaker review, summaries and
reprocess) sees them without reading the live journal itself:

* a line the owner removed becomes a document deletion (``is_deleted``), the
  document's own visibility mechanism, restorable through document history;
* in roster mode the automatic member names ride in one compact metadata
  record, below every human decision and above diarization names.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterable, Mapping

from .recording_document_projection import ROSTER_NAMES_KEY
from .recording_summary_selection import metadata_correction

log = logging.getLogger(__name__)

# The names map is stored in every history snapshot that changes it; at about 25
# bytes a line this stays far below the document history budget.
ROSTER_NAME_MAX_ENTRIES = 4000


def hide_removed_lines(
    corrections: dict[str, dict], entries: Iterable, removed: Collection[str]
) -> int:
    """Mark journal-removed transcript entries deleted in ``corrections``.

    Returns how many entries changed; a line already deleted is left alone, so
    a re-run adds nothing. A line the owner already edited keeps that text.
    """
    changed = 0
    for entry in entries:
        if entry.entry_id not in removed or entry.is_deleted:
            continue
        prior = corrections.get(entry.entry_id) or {}
        corrections[entry.entry_id] = {
            "line_index": entry.line_index,
            "source_digest": entry.source_digest,
            "text": prior.get("text", entry.text),
            "is_deleted": True,
            "entry_type": entry.entry_type,
            "source": entry.source,
            "elapsed": entry.elapsed,
            "timestamp": entry.timestamp,
            "speaker": entry.speaker,
            "annotation_id": entry.annotation_id,
            "tag": entry.tag,
        }
        changed += 1
    return changed


def set_roster_names(
    corrections: dict[str, dict], doc, names: Mapping[str, str]
) -> bool:
    """Store ``{entry_id: member name}`` as the automatic roster record.

    Returns False when nothing changed (no names, too many, or identical to the
    record already published), True after replacing the record.
    """
    if not names:
        return False
    if len(names) > ROSTER_NAME_MAX_ENTRIES:
        log.warning(
            "roster names skipped for %s: %d lines exceed %d",
            doc.session_id,
            len(names),
            ROSTER_NAME_MAX_ENTRIES,
        )
        return False
    members = list(dict.fromkeys(names.values()))
    value = {
        "recording_id": doc.session_id,
        "source_sha256": doc.source_sha256,
        "members": members,
        "entries": {entry_id: members.index(n) for entry_id, n in names.items()},
    }
    if corrections.get(ROSTER_NAMES_KEY, {}).get("value") == value:
        return False
    corrections[ROSTER_NAMES_KEY] = metadata_correction(value)
    return True
