"""Person-first discovery of corrected speech usable as voice evidence.

The catalog answers "what recordings exist" and the evidence owner answers
"can this exact passage be used". This module answers the question the People
editor actually asks: for one saved person, which corrected turns are already
explicitly linked to that person, which belong to a different saved person,
and which corrected turns are still unlinked. Display names and recording
titles never establish identity; only the saved ``library_person_id`` binding
does.
"""

from __future__ import annotations

from itertools import combinations
from pathlib import Path

from .prior_context.title import read_events, recording_date, recording_title
from .recording_audio_seek import RecordingAudioSeekProjector
from .recording_document import RecordingDocumentError
from .session.archive_spans import ArchiveSpanError
from .speaker_library.primitives import MIN_REFERENCE_SECONDS

_MAX_SAME_SPEAKER = 24
_MAX_DIFFERENT_SPEAKER = 24
_MAX_UNLINKED = 30
_MAX_UNUSABLE = 12
_MAX_LABEL_CHARS = 120
_MAX_DATE_CHARS = 10
_MAX_EXCERPT_CHARS = 140


def _error(message: str):
    from .managed_voice_evidence import ManagedVoiceEvidenceError

    return ManagedVoiceEvidenceError(message)


def _recording_names(root: Path) -> list[str]:
    """Return safe recording names without imposing a scan-count cutoff."""
    try:
        return sorted(
            child.name
            for child in root.iterdir()
            if not child.name.startswith(".")
            and not child.is_symlink()
            and child.is_dir()
            and not (child / ".discarded").exists()
            and not (child / "transcript.jsonl").is_symlink()
            and (child / "transcript.jsonl").is_file()
        )
    except OSError as exc:
        raise _error("recordings folder is unavailable") from exc


def _one_line(value: object, limit: int) -> str:
    """Return bounded, whitespace-normalized display text or an empty string."""
    if not isinstance(value, str):
        return ""
    # Bound the split itself: transcript lines are not assumed small.
    return " ".join(value[: limit * 4].split())[:limit]


def _geometry(
    store, recording_id: str, document, entry, checks: dict
) -> tuple[dict | None, str | None]:
    """Validate the exact seek range and overlap proof without decoding audio.

    A preview re-resolves the passage and remains authoritative. This check
    keeps turns that cannot be evidence out of the selection lists.
    """
    session = store.validate_address(recording_id)
    if session.is_symlink() or not session.is_dir():
        return None, "recording_unavailable"
    try:
        projector = checks.get("projector")
        if projector is None:
            projector = RecordingAudioSeekProjector(
                session, recording_id, document.source_sha256
            )
            checks["projector"] = projector
        projection = projector.for_entry(entry.to_dict())
    except (OSError, ValueError, TypeError, KeyError, ArchiveSpanError):
        return None, "audio_unavailable"
    target = projection.get("audio_seek") if isinstance(projection, dict) else None
    if not isinstance(target, dict) or target.get("status") != "seekable":
        return None, "audio_unavailable"
    ranges = target.get("ranges")
    if not isinstance(ranges, list) or len(ranges) != 1:
        return None, "audio_ambiguous"
    item = ranges[0]
    if (
        not isinstance(item, dict)
        or item.get("source") not in {None, entry.source}
        or target.get("source") != entry.source
        or type(item.get("start_frame")) is not int
        or type(item.get("end_frame")) is not int
        or type(item.get("sample_rate")) is not int
        or item["start_frame"] < 0
        or item["end_frame"] <= item["start_frame"]
        or item["sample_rate"] <= 0
    ):
        return None, "audio_ambiguous"
    if item["end_frame"] - item["start_frame"] > 30 * item["sample_rate"]:
        return None, "audio_too_long"
    if projector._import_receipt is None and projector._import_reason is None:
        from .managed_voice_evidence_overlap import (
            EvidenceOverlapError,
            archive_overlap_digest,
        )
        from .poststop_speaker_reconciliation import qualified_archive_turns

        audio_map = projector._audio_map
        if audio_map is None or not audio_map.available:
            return None, "audio_unavailable"
        qualified = checks.get("qualified")
        if qualified is None:
            try:
                qualified = qualified_archive_turns(
                    session, recording_id, document.entries
                )
            except (
                OSError,
                ValueError,
                TypeError,
                KeyError,
                ArchiveSpanError,
            ):
                return None, "audio_unavailable"
            checks["qualified"] = qualified
        if not isinstance(qualified.get("qualified"), dict) or (
            entry.entry_id not in qualified["qualified"]
        ):
            return None, "audio_unavailable"
        try:
            archive_overlap_digest(session, recording_id, audio_map, entry, qualified)
        except EvidenceOverlapError:
            return None, "overlap_unverified"
        except (OSError, ValueError, TypeError, KeyError, ArchiveSpanError):
            return None, "audio_unavailable"
    rate = item["sample_rate"]
    duration_frames = item["end_frame"] - item["start_frame"]
    return {
        "start_seconds": round(item["start_frame"] / rate, 3),
        "end_seconds": round(item["end_frame"] / rate, 3),
        "duration_seconds": round(duration_frames / rate, 3),
        "can_enroll": duration_frames >= MIN_REFERENCE_SECONDS * rate,
    }, None


def _candidate(
    *,
    recording_id: str,
    entry_id: str,
    title: str,
    date: str,
    geometry: dict,
    source: str,
    excerpt: str,
    person_id: str | None,
    person_name: str | None,
    revision: int,
    reason: str | None = None,
) -> dict:
    row = {
        "recording_id": recording_id,
        "entry_id": entry_id,
        "recording_title": title,
        "recording_date": date,
        **geometry,
        "source": source,
        "excerpt": excerpt,
        "person_id": person_id,
        "person_name": person_name,
        "revision": revision,
    }
    if reason is not None:
        row["reason"] = reason
    return row


def _candidate_slot(
    rows: list[dict],
    recording_id: str,
    limit: int,
    *,
    can_enroll: bool = False,
):
    """Prefer enrollment-ready speech while retaining recording diversity."""
    if len(rows) < limit:
        return True, None
    counts: dict[str, int] = {}
    for row in rows:
        name = row["recording_id"]
        counts[name] = counts.get(name, 0) + 1
    enrollable_count = sum(row.get("can_enroll") is True for row in rows)
    if can_enroll:
        for index in range(len(rows) - 1, -1, -1):
            row = rows[index]
            if (
                row["recording_id"] == recording_id
                and row.get("can_enroll") is not True
            ):
                return True, index
        for index in range(len(rows) - 1, -1, -1):
            row = rows[index]
            if counts[row["recording_id"]] > 1 and row.get("can_enroll") is not True:
                return True, index
        for index in range(len(rows) - 1, -1, -1):
            row = rows[index]
            if counts[row["recording_id"]] > 1:
                return True, index
        if not enrollable_count:
            return True, len(rows) - 1
        return False, None
    if recording_id in counts:
        return False, None
    for index in range(len(rows) - 1, -1, -1):
        row = rows[index]
        if counts[row["recording_id"]] > 1 and row.get("can_enroll") is not True:
            return True, index
    if enrollable_count > 1:
        for index in range(len(rows) - 1, -1, -1):
            row = rows[index]
            if counts[row["recording_id"]] > 1:
                return True, index
    return False, None


def _category_saturated(
    rows: list[dict], limit: int, *, require_enrollable: bool = False
) -> bool:
    """True when a full, diverse result has the evidence its task requires."""
    return (
        len(rows) >= limit
        and len({row["recording_id"] for row in rows}) == len(rows)
        and (
            not require_enrollable or any(row.get("can_enroll") is True for row in rows)
        )
    )


def _triple_possible(same: list[dict], different: list[dict]) -> bool:
    recordings = sorted({row["recording_id"] for row in same})
    other_recordings = {row["recording_id"] for row in different}
    return any(
        any(other not in pair for other in other_recordings)
        for pair in combinations(recordings, 2)
    )


def _missing(
    same: list[dict],
    different: list[dict],
    unusable: list[dict],
    *,
    unreadable: int,
    truncated: bool,
) -> list[str]:
    missing = []
    same_unusable = sum(1 for row in unusable if row.get("_scope") == "same")
    different_unusable = sum(1 for row in unusable if row.get("_scope") == "different")
    if not same:
        missing.append("no_usable_linked_turns" if same_unusable else "no_linked_turns")
    elif len({row["recording_id"] for row in same}) < 2:
        missing.append("no_second_linked_recording")
    if not different:
        missing.append(
            "no_usable_different_speaker_turns"
            if different_unusable
            else "no_different_speaker_turns"
        )
    elif same and not _triple_possible(same, different):
        missing.append("need_distinct_different_recording")
    if unreadable:
        missing.append("some_recordings_unreadable")
    if truncated and (
        not same
        or not different
        or len({row["recording_id"] for row in same}) < 2
        or not _triple_possible(same, different)
    ):
        missing.append("scan_truncated")
    return missing


class ManagedVoiceEvidencePeopleMixin:
    """Find eligible linked and unlinked corrected turns for one saved person."""

    def person_evidence(self, person_id: str) -> dict:
        """Return bounded evidence options for one saved person.

        The scan is read-only, walks the most recent recordings first, and
        never derives identity from a transcript name, recording title or
        display label.
        """
        from .managed_voice_evidence import (
            _bounded_text,
            _has_split,
            _human_correction,
        )
        from .speaker_identities import get_identity_store

        person_id = _bounded_text(person_id, "person_id", 256)
        identity_store = get_identity_store(self.document_store.recordings_root)
        person = identity_store.get_person(person_id) if identity_store else None
        if person is None:
            raise _error("saved person is unavailable")

        root: Path = self.document_store.recordings_root
        names = list(reversed(_recording_names(root)))
        same: list[dict] = []
        different: list[dict] = []
        unlinked: list[dict] = []
        unusable: list[dict] = []
        title_cache: dict[str, tuple[str, str]] = {}
        recording_checks: dict[str, dict] = {}
        person_names: dict[str, str | None] = {person_id: person.preferred_name}
        scanned = 0
        unreadable = 0
        truncated = False

        def labels(recording_id: str) -> tuple[str, str]:
            cached = title_cache.get(recording_id)
            if cached is None:
                session = root / recording_id
                try:
                    events = read_events(session)
                    cached = (
                        _one_line(recording_title(session, events), _MAX_LABEL_CHARS),
                        _one_line(recording_date(session, events), _MAX_DATE_CHARS),
                    )
                except (OSError, ValueError, TypeError):
                    cached = ("", "")
                title_cache[recording_id] = cached
            return cached

        def resolved_name(candidate_id: str) -> str | None:
            if candidate_id not in person_names:
                saved = (
                    identity_store.get_person(candidate_id)
                    if identity_store is not None
                    else None
                )
                person_names[candidate_id] = saved.preferred_name if saved else None
            return person_names[candidate_id]

        for recording_id in names:
            if all(
                (
                    _category_saturated(
                        same, _MAX_SAME_SPEAKER, require_enrollable=True
                    ),
                    _category_saturated(different, _MAX_DIFFERENT_SPEAKER),
                    _category_saturated(unlinked, _MAX_UNLINKED),
                )
            ):
                truncated = True
                break
            scanned += 1
            try:
                document = self.document_store.load_document(recording_id)
            except (OSError, RecordingDocumentError, ValueError, TypeError):
                unreadable += 1
                continue
            if (
                document.has_conflict
                or document.is_read_only
                or not document.correction_state_available
            ):
                unreadable += 1
                continue
            for entry in document.entries:
                if (
                    entry.entry_type != "transcript"
                    or entry.is_deleted
                    or entry.source not in {"mic", "sys"}
                    or entry.entry_id != f"line_{entry.line_index}"
                    or _has_split(document, entry.entry_id)
                ):
                    continue
                decision = _human_correction(document, entry)
                if decision is None or not entry.text.strip():
                    continue
                bound_person = decision.get("library_person_id")
                if bound_person is not None and (
                    not isinstance(bound_person, str) or not bound_person
                ):
                    continue
                if bound_person is None:
                    category, limit = unlinked, _MAX_UNLINKED
                elif bound_person == person_id:
                    category, limit = same, _MAX_SAME_SPEAKER
                else:
                    category, limit = different, _MAX_DIFFERENT_SPEAKER
                if bound_person is not None and decision.get("remember") is not True:
                    target_scope = "same" if bound_person == person_id else "different"
                    if (
                        not any(
                            row.get("recording_id") == recording_id
                            and row.get("entry_id") == entry.entry_id
                            and row.get("_scope") == target_scope
                            for row in unusable
                        )
                        and len(unusable) < _MAX_UNUSABLE
                    ):
                        title, date = labels(recording_id)
                        unusable.append(
                            {
                                **_candidate(
                                    recording_id=recording_id,
                                    entry_id=entry.entry_id,
                                    title=title,
                                    date=date,
                                    geometry={
                                        "start_seconds": 0.0,
                                        "end_seconds": 0.0,
                                        "duration_seconds": 0.0,
                                        "can_enroll": False,
                                    },
                                    source=entry.source,
                                    excerpt=_one_line(entry.text, _MAX_EXCERPT_CHARS),
                                    person_id=bound_person,
                                    person_name=resolved_name(bound_person),
                                    revision=document.revision,
                                    reason="binding_not_saved",
                                ),
                                "_scope": target_scope,
                            }
                        )
                    continue
                if bound_person is not None and resolved_name(bound_person) is None:
                    if len(unusable) < _MAX_UNUSABLE:
                        title, date = labels(recording_id)
                        unusable.append(
                            {
                                **_candidate(
                                    recording_id=recording_id,
                                    entry_id=entry.entry_id,
                                    title=title,
                                    date=date,
                                    geometry={
                                        "start_seconds": 0.0,
                                        "end_seconds": 0.0,
                                        "duration_seconds": 0.0,
                                        "can_enroll": False,
                                    },
                                    source=entry.source,
                                    excerpt=_one_line(entry.text, _MAX_EXCERPT_CHARS),
                                    person_id=bound_person,
                                    person_name=None,
                                    revision=document.revision,
                                    reason="saved_person_unavailable",
                                ),
                                "_scope": (
                                    "same" if bound_person == person_id else "different"
                                ),
                            }
                        )
                    continue
                geometry, reason = _geometry(
                    self.document_store,
                    recording_id,
                    document,
                    entry,
                    recording_checks.setdefault(recording_id, {}),
                )
                title, date = labels(recording_id)
                if geometry is None:
                    if len(unusable) < _MAX_UNUSABLE:
                        unusable.append(
                            {
                                **_candidate(
                                    recording_id=recording_id,
                                    entry_id=entry.entry_id,
                                    title=title,
                                    date=date,
                                    geometry={
                                        "start_seconds": 0.0,
                                        "end_seconds": 0.0,
                                        "duration_seconds": 0.0,
                                        "can_enroll": False,
                                    },
                                    source=entry.source,
                                    excerpt=_one_line(entry.text, _MAX_EXCERPT_CHARS),
                                    person_id=bound_person,
                                    person_name=(
                                        resolved_name(bound_person)
                                        if bound_person is not None
                                        else None
                                    ),
                                    revision=document.revision,
                                    reason=reason,
                                ),
                                "_scope": (
                                    "same"
                                    if bound_person == person_id
                                    else "different"
                                    if bound_person is not None
                                    else "unlinked"
                                ),
                            }
                        )
                    continue
                if category is same:
                    keep, replacement = _candidate_slot(
                        category,
                        recording_id,
                        limit,
                        can_enroll=geometry["can_enroll"],
                    )
                    if not keep:
                        continue
                else:
                    keep, replacement = _candidate_slot(category, recording_id, limit)
                    if not keep:
                        continue
                row = _candidate(
                    recording_id=recording_id,
                    entry_id=entry.entry_id,
                    title=title,
                    date=date,
                    geometry=geometry,
                    source=entry.source,
                    excerpt=_one_line(entry.text, _MAX_EXCERPT_CHARS),
                    person_id=bound_person,
                    person_name=(
                        resolved_name(bound_person)
                        if bound_person is not None
                        else None
                    ),
                    revision=document.revision,
                )
                if replacement is not None:
                    category.pop(replacement)
                category.append(row)

        missing = _missing(
            same,
            different,
            unusable,
            unreadable=unreadable,
            truncated=truncated,
        )
        for row in unusable:
            row.pop("_scope", None)
        return {
            "schema": "managed_person_evidence_v1",
            "person_id": person_id,
            "same_speaker": same,
            "different_speaker": different,
            "unlinked": unlinked,
            "unusable": unusable,
            "missing": missing,
            "scanned_recordings": scanned,
            "unreadable_recordings": unreadable,
            "truncated": truncated,
        }
