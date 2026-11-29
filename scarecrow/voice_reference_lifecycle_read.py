"""Targeted impact planning, undo guards, and canonical mutation helpers."""

from __future__ import annotations

import copy

from scarecrow.prior_context.title import recording_title
from scarecrow.recording_document import (
    RecordingDocumentError,
    validate_session_address,
)
from scarecrow.speaker_identities import SpeakerIdentityStore
from scarecrow.speaker_identity_model import (
    ContinuityStatus,
    Person,
    validate_bounded_text,
)
from scarecrow.speaker_library import EMBEDDING_MODEL_ID
from scarecrow.speaker_library.persistence import read_library_data
from scarecrow.voice_reference_lifecycle_model import (
    _MAX_ROWS,
    _MAX_TEXT,
    _SHA256,
    ReferenceLifecycleError,
    _digest,
    _identity_data,
    _index_key,
    _locator,
    _managed_reference_id,
    _person,
    _sample_duration,
    _sha_bytes,
    _validate_model_pin,
    _voice_data,
)
from scarecrow.voice_reference_lifecycle_storage import read_bounded, read_state


class LifecycleReadMixin:
    def _read_snapshot(self, person_id: str):
        identity = _identity_data(self.root)
        if identity is None or person_id not in identity["people"]:
            raise ReferenceLifecycleError("person is no longer available")
        person = _person(person_id, identity["people"][person_id])
        try:
            known = read_library_data(self.root / "known_speakers.json")
        except OSError as exc:
            raise ReferenceLifecycleError("speaker library is unavailable") from exc
        if known is None:
            known = {
                "version": 1,
                "embedding_model": EMBEDDING_MODEL_ID,
                "thresholds": {"T_high": 0.7, "T_low": 0.55},
                "speakers": {},
            }
        voice = _voice_data(self.root)
        state = read_state(self.root)
        self._validate_state(state)
        return person, known, voice, state, identity

    def _validate_state(self, state: dict) -> None:
        if len(state["references"]) > _MAX_ROWS or len(state["deleted_people"]) > 1000:
            raise ReferenceLifecycleError(
                "private lifecycle state exceeds its row bound"
            )
        for reference_id, row in state["references"].items():
            if (
                not isinstance(reference_id, str)
                or not 0 < len(reference_id.encode("utf-8")) <= 128
                or not isinstance(row, dict)
                or set(row)
                - {
                    "source",
                    "member_id",
                    "sample_id",
                    "source_kind",
                    "locator",
                    "evidence_fingerprint",
                    "model_pin",
                }
                or not {"source", "member_id", "sample_id", "source_kind"} <= set(row)
                or row["source"] not in {"known_speakers", "voice_references"}
                or row["source_kind"] not in {"exact", "legacy"}
                or not all(
                    isinstance(row[key], str)
                    and 0 < len(row[key].encode("utf-8")) <= _MAX_TEXT
                    for key in ("member_id", "sample_id")
                )
                or reference_id
                != _index_key(row["source"], row["member_id"], row["sample_id"])
            ):
                raise ReferenceLifecycleError(
                    "private reference locator index is invalid"
                )
            if (
                row["source"] == "voice_references"
                and row["sample_id"] != row["member_id"]
            ):
                raise ReferenceLifecycleError(
                    "private voice reference identity is invalid"
                )
            if row["source_kind"] == "exact":
                if not _SHA256.fullmatch(str(row.get("evidence_fingerprint", ""))):
                    raise ReferenceLifecycleError(
                        "private evidence fingerprint is invalid"
                    )
                _locator(row.get("locator"))
                pin = row.get("model_pin")
                if pin is not None and not isinstance(pin, dict):
                    raise ReferenceLifecycleError("private model binding is invalid")
                if pin is not None:
                    _validate_model_pin(pin)
            elif row.get("locator") is not None:
                raise ReferenceLifecycleError(
                    "legacy evidence cannot carry an exact locator"
                )
        for person_id, row in state["deleted_people"].items():
            if (
                not isinstance(person_id, str)
                or not isinstance(row, dict)
                or set(row) != {"display_name", "deleted_revision"}
                or not isinstance(row["display_name"], str)
                or type(row["deleted_revision"]) is not int
            ):
                raise ReferenceLifecycleError(
                    "private deleted-person record is invalid"
                )
        undos = state.get("undo")
        if not isinstance(undos, dict) or len(undos) > 1000:
            raise ReferenceLifecycleError("private undo records exceed their bound")
        for person_id, undo in undos.items():
            if (
                not isinstance(person_id, str)
                or not isinstance(undo, dict)
                or undo.get("person_id") != person_id
                or set(undo)
                != {
                    "undo_id",
                    "person_id",
                    "kind",
                    "display_name",
                    "reference_rows",
                    "snapshot",
                    "expected",
                }
                or not isinstance(undo["undo_id"], str)
                or undo["kind"] not in {"remove_reference", "delete_person", "forget"}
                or not isinstance(undo["display_name"], str)
                or not isinstance(undo["reference_rows"], list)
                or not isinstance(undo["snapshot"], dict)
                or not isinstance(undo["expected"], dict)
            ):
                raise ReferenceLifecycleError("private undo record is invalid")

    def _reference_rows(
        self, person: Person, known: dict, voice: dict, state: dict
    ) -> list[dict]:
        rows = []
        index = state["references"]
        for member in person.members:
            if member.source == "known_speakers":
                samples = known["speakers"].get(member.member_id, [])
                if not isinstance(samples, list):
                    raise ReferenceLifecycleError("speaker member samples are invalid")
                for sample in samples:
                    sample_id = (
                        sample.get("sample_id") if isinstance(sample, dict) else None
                    )
                    if not isinstance(sample_id, str):
                        raise ReferenceLifecycleError(
                            "speaker sample identity is invalid"
                        )
                    source_ref_id = None
                    if known["version"] == 2:
                        matches = [
                            rid
                            for rid, ref in known["references"].items()
                            if ref.get("identity_id") == member.member_id
                            and ref.get("sample_id") == sample_id
                        ]
                        if len(matches) > 1:
                            raise ReferenceLifecycleError(
                                "schema-2 sample has shared owners"
                            )
                        source_ref_id = matches[0] if matches else None
                    evidence_id = source_ref_id or sample_id
                    reference_id = _managed_reference_id(
                        person.person_id,
                        "known_speakers",
                        member.member_id,
                        evidence_id,
                    )
                    provenance_key = _index_key(
                        "known_speakers", member.member_id, sample_id
                    )
                    indexed = index.get(provenance_key)
                    fingerprint = _digest(sample)
                    locator = None
                    exact = bool(
                        isinstance(indexed, dict)
                        and indexed.get("source") == "known_speakers"
                        and indexed.get("member_id") == member.member_id
                        and indexed.get("sample_id") == sample_id
                        and indexed.get("source_kind") == "exact"
                        and indexed.get("evidence_fingerprint") == fingerprint
                    )
                    if exact:
                        locator = _locator(indexed.get("locator"))
                    row = {
                        "reference_id": reference_id,
                        "source_kind": "exact" if exact else "legacy",
                        "playable": False,
                        "_source": "known_speakers",
                        "_member_id": member.member_id,
                        "_sample_id": sample_id,
                        "_index_key": provenance_key,
                        "_source_ref_id": source_ref_id,
                        "_sample": copy.deepcopy(sample),
                        "_locator": locator,
                    }
                    if exact and locator:
                        start, end, rate = (
                            locator["start_frame"],
                            locator["end_frame"],
                            locator["sample_rate"],
                        )
                        row.update(
                            channel=locator.get("channel", locator.get("source")),
                            start_seconds=start / rate,
                            end_seconds=end / rate,
                            duration_seconds=(end - start) / rate,
                        )
                        row["_recording_id"] = locator.get("recording_id")
                    else:
                        meta = sample.get("meta")
                        if isinstance(meta, dict):
                            row["_recording_id"] = meta.get("session")
                        seconds = _sample_duration(sample)
                        if seconds is not None:
                            row["legacy_seconds"] = seconds
                    rows.append(row)
            else:
                label = member.member_id
                reference = voice["references"].get(label)
                if not isinstance(reference, dict):
                    continue
                reference_id = _managed_reference_id(
                    person.person_id,
                    "voice_references",
                    label,
                    label,
                )
                provenance_key = _index_key("voice_references", label, label)
                indexed = index.get(provenance_key)
                fingerprint = _digest(reference)
                exact = bool(
                    isinstance(indexed, dict)
                    and indexed.get("source") == "voice_references"
                    and indexed.get("member_id") == label
                    and indexed.get("source_kind") == "exact"
                    and indexed.get("evidence_fingerprint") == fingerprint
                )
                locator = _locator(indexed.get("locator")) if exact else None
                row = {
                    "reference_id": reference_id,
                    "source_kind": "exact" if exact else "legacy",
                    "playable": False,
                    "_source": "voice_references",
                    "_member_id": label,
                    "_sample_id": None,
                    "_index_key": provenance_key,
                    "_source_ref_id": label,
                    "_voice_label": label,
                    "_reference": copy.deepcopy(reference),
                    "_locator": locator,
                }
                if exact and locator:
                    start, end, rate = (
                        locator["start_frame"],
                        locator["end_frame"],
                        locator["sample_rate"],
                    )
                    row.update(
                        channel=locator.get("channel", locator.get("source")),
                        start_seconds=start / rate,
                        end_seconds=end / rate,
                        duration_seconds=(end - start) / rate,
                    )
                    row["_recording_id"] = locator.get("recording_id")
                rows.append(row)
        return sorted(rows, key=lambda row: row["reference_id"])

    def _recording_source(self, recording_id: object) -> dict[str, str]:
        """Return a local address and title for an existing transcript."""
        if not isinstance(recording_id, str) or not recording_id:
            return {}
        try:
            session = validate_session_address(self.root, recording_id)
            transcript = session / "transcript.jsonl"
            if transcript.is_symlink() or not transcript.is_file():
                return {}
            source = {"source_recording_id": session.name}
            title = " ".join(recording_title(session).split())[:120]
            if title:
                source["recording_title"] = title
            return source
        except (RecordingDocumentError, OSError, ValueError, TypeError):
            return {}

    @staticmethod
    def _validate_operation(operation: str, reference_id: str | None) -> None:
        if operation not in {"remove_reference", "delete_person", "undo", "forget"}:
            raise ReferenceLifecycleError("unknown reference lifecycle operation")
        if operation == "remove_reference":
            validate_bounded_text(reference_id, "reference_id")
        elif reference_id is not None:
            raise ReferenceLifecycleError("reference_id is only valid for removal")

    @staticmethod
    def _voice_label_data(voice: dict, label: str) -> dict:
        return {
            key: copy.deepcopy(value[label])
            for key, value in voice.items()
            if key in {"names", "references", "colors", "removed"}
            and isinstance(value, dict)
            and label in value
        }

    def _preview_digest(
        self, person_id: str, operation: str, reference_id: str | None, plan: dict
    ) -> str:
        return _digest(
            {
                "person_id": person_id,
                "operation": operation,
                "reference_id": reference_id,
                "touch": plan["touch"],
            }
        )

    def _enrollment_target_unlocked(self, person_id: str) -> dict:
        identity = _identity_data(self.root)
        if identity is None or person_id not in identity["people"]:
            raise ReferenceLifecycleError("person is no longer available")
        person = _person(person_id, identity["people"][person_id])
        catalog = SpeakerIdentityStore(self.root).catalog()
        summary = next(
            (row for row in catalog["people"] if row["person_id"] == person_id), None
        )
        if summary is None:
            raise ReferenceLifecycleError("person membership is unavailable")
        members = [
            row
            for row in summary["members"]
            if row["source"] == "known_speakers"
            and row["continuity_status"] == ContinuityStatus.VALID
        ]
        if len(members) != 1:
            reason = (
                "no valid known-speaker member"
                if not members
                else "multiple known-speaker members require selection"
            )
            raise ReferenceLifecycleError(reason)
        member_id = members[0]["member_id"]
        library = read_library_data(self.root / "known_speakers.json")
        if library is None or library["version"] != 1:
            raise ReferenceLifecycleError(
                "exact enrollment requires a schema-1 speaker library"
            )
        samples = library["speakers"].get(member_id)
        if not isinstance(samples, list):
            raise ReferenceLifecycleError("selected speaker member disappeared")
        state = read_state(self.root)
        self._validate_state(state)
        index_fingerprints = sorted(
            {
                row["locator"]["evidence_digest"]
                for row in state["references"].values()
                if row.get("source") == "known_speakers"
                and row.get("member_id") == member_id
                and row.get("source_kind") == "exact"
                and isinstance(row.get("locator"), dict)
            }
        )
        raw_library = read_bounded(self.root / "known_speakers.json", 16 * 1024 * 1024)
        membership_fingerprint = _digest(
            {
                "person": person.to_dict(),
                "member": members[0],
            }
        )
        return {
            "person_id": person_id,
            "preferred_name": person.preferred_name,
            "member_id": member_id,
            "identity_revision": identity["revision"],
            "membership_fingerprint": membership_fingerprint,
            "target_sample_ids": sorted(row["sample_id"] for row in samples),
            "library_revision": _sha_bytes(raw_library),
            "locator_index_revision": _digest(state["references"]),
            "existing_reference_fingerprints": index_fingerprints,
        }

    @staticmethod
    def _guard_from_target(guard: dict, target: dict) -> dict:
        current = copy.deepcopy(guard)
        for key in (
            "person_id",
            "identity_revision",
            "membership_fingerprint",
            "member_id",
            "target_sample_ids",
            "library_revision",
            "locator_index_revision",
            "existing_reference_fingerprints",
        ):
            current[key] = target[key]
        return current
