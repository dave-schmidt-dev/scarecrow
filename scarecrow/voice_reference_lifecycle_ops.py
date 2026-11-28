"""Targeted impact planning, undo guards, and canonical mutation helpers."""

from __future__ import annotations

import copy
from uuid import NAMESPACE_URL, uuid5

from scarecrow.speaker_library import EMBEDDING_MODEL_ID
from scarecrow.speaker_library.persistence import read_library_data
from scarecrow.voice_reference_lifecycle_model import (
    ReferenceLifecycleError,
    UndoUnavailableError,
    _digest,
    _identity_data,
    _json_bytes,
    _library_bytes,
    _person,
    _voice_data,
)
from scarecrow.voice_reference_lifecycle_read import LifecycleReadMixin
from scarecrow.voice_reference_lifecycle_storage import read_state


class LifecycleOpsMixin(LifecycleReadMixin):
    def _build_plan(
        self, person_id: str, operation: str, reference_id: str | None
    ) -> dict:
        state = read_state(self.root)
        self._validate_state(state)
        identity = _identity_data(self.root)
        known = read_library_data(self.root / "known_speakers.json")
        if known is None:
            known = {
                "version": 1,
                "embedding_model": EMBEDDING_MODEL_ID,
                "thresholds": {"T_high": 0.7, "T_low": 0.55},
                "speakers": {},
            }
        voice = _voice_data(self.root)
        if operation == "undo":
            undo = self._undo_for(state, person_id)
            if undo is None:
                raise UndoUnavailableError("no undo is available for this person")
            if not self._undo_matches(undo, known, voice, identity, state):
                raise UndoUnavailableError(
                    "saved evidence changed; undo is unavailable"
                )
            return {
                "kind": "undo",
                "person": None,
                "references": copy.deepcopy(undo["reference_rows"]),
                "undo": copy.deepcopy(undo),
                "touch": _digest(
                    {"undo_id": undo["undo_id"], "expected": undo["expected"]}
                ),
                "known": known,
                "voice": voice,
                "identity": identity,
                "state": state,
            }
        active = identity is not None and person_id in identity["people"]
        if operation == "forget" and not active:
            deleted = state["deleted_people"].get(person_id)
            if deleted is None:
                raise ReferenceLifecycleError("deleted person is no longer available")
            undo = self._undo_for(state, person_id)
            refs = copy.deepcopy(undo["reference_rows"]) if undo is not None else []
            return {
                "kind": "forget_deleted",
                "person": None,
                "references": refs,
                "touch": _digest(
                    {
                        "deleted": deleted,
                        "undo_id": undo.get("undo_id") if undo else None,
                    }
                ),
                "known": known,
                "voice": voice,
                "identity": identity,
                "state": state,
            }
        if not active:
            raise ReferenceLifecycleError("person is no longer available")
        person = _person(person_id, identity["people"][person_id])
        all_rows = self._reference_rows(person, known, voice, state)
        if operation == "remove_reference":
            rows = [row for row in all_rows if row["reference_id"] == reference_id]
            if len(rows) != 1:
                raise ReferenceLifecycleError("reference is no longer available")
        else:
            rows = all_rows
        if operation in {"delete_person", "forget"}:
            target_members = [(m.source, m.member_id) for m in person.members]
        else:
            row = rows[0]
            target_members = [(row["_source"], row["_member_id"])]
        selected_ids = {row["_index_key"] for row in rows}
        selected_samples = {}
        selected_v2_refs = {}
        selected_voice = {}
        selected_index = {}
        touched_known_members = {}
        for source, member_id in target_members:
            if source == "known_speakers":
                current = known["speakers"].get(member_id, [])
                touched_known_members[member_id] = copy.deepcopy(current)
                ids = {
                    row["_sample_id"]
                    for row in rows
                    if row["_source"] == source and row["_member_id"] == member_id
                }
                if operation in {"delete_person", "forget"}:
                    ids = {sample["sample_id"] for sample in current}
                selected_samples[member_id] = [
                    {"index": i, "sample": copy.deepcopy(sample)}
                    for i, sample in enumerate(current)
                    if sample["sample_id"] in ids
                ]
                if known["version"] == 2:
                    for rid, ref in known["references"].items():
                        if ref["identity_id"] == member_id and ref["sample_id"] in ids:
                            selected_v2_refs[rid] = copy.deepcopy(ref)
            else:
                selected_voice[member_id] = self._voice_label_data(voice, member_id)
        for rid in selected_ids:
            if rid in state["references"]:
                selected_index[rid] = copy.deepcopy(state["references"][rid])
        if operation in {"delete_person", "forget"}:
            # Remove orphaned private bindings for every member even if a row
            # could not be shown because its canonical sample was already absent.
            selected_index.update(
                {
                    rid: copy.deepcopy(row)
                    for rid, row in state["references"].items()
                    if (row["source"], row["member_id"]) in set(target_members)
                }
            )
        remove_profile = operation in {"delete_person", "forget"}
        person_before = (
            copy.deepcopy(identity["people"][person_id]) if remove_profile else None
        )
        sidecar_undo_before = None
        if (
            remove_profile
            and (identity.get("undo") or {}).get("merged_person_id") == person_id
        ):
            sidecar_undo_before = copy.deepcopy(identity["undo"])
        snapshot = {
            "known_samples": selected_samples,
            "known_v2_references": selected_v2_refs,
            "voice_entries": selected_voice,
            "identity_person": person_before,
            "identity_undo_before": sidecar_undo_before,
            "index_entries": selected_index,
            "target_members": [list(row) for row in target_members],
        }
        touch = {
            "person": person.to_dict(),
            "member_samples": touched_known_members,
            "voice_entries": selected_voice,
            "references": {key: state["references"].get(key) for key in selected_ids},
            "remove_profile": remove_profile,
        }
        return {
            "kind": operation,
            "person": person,
            "person_row": person.to_dict(),
            "references": copy.deepcopy(rows),
            "target_members": target_members,
            "sample_ids": {
                member_id: [item["sample"]["sample_id"] for item in items]
                for member_id, items in selected_samples.items()
            },
            "snapshot": snapshot,
            "touch": _digest(touch),
            "known": known,
            "voice": voice,
            "identity": identity,
            "state": state,
            "remove_profile": remove_profile,
            "permanent": operation == "forget",
        }

    def _undo_expected(
        self, undo: dict, known: dict, voice: dict, identity: dict | None, state: dict
    ) -> bool:
        expected = undo["expected"]
        if not isinstance(identity, dict):
            identity = {"people": {}, "undo": None}
        if any(
            _digest(known["speakers"].get(member_id, [])) != fingerprint
            for member_id, fingerprint in expected["known_members"].items()
        ):
            return False
        if any(
            _digest(self._voice_label_data(voice, label)) != fingerprint
            for label, fingerprint in expected["voice_labels"].items()
        ):
            return False
        if any(
            _digest(known["references"].get(reference_id)) != fingerprint
            for reference_id, fingerprint in expected["known_v2_references"].items()
        ):
            return False
        if any(
            _digest(state["references"].get(reference_id)) != fingerprint
            for reference_id, fingerprint in expected["index_entries"].items()
        ):
            return False
        person_id = undo["person_id"]
        if "membership_fingerprint" in expected:
            person = identity["people"].get(person_id)
            members = person.get("members") if isinstance(person, dict) else None
            if _digest(members) != expected["membership_fingerprint"]:
                return False
        if (
            "person_fingerprint" in expected
            and _digest(identity["people"].get(person_id))
            != expected["person_fingerprint"]
        ):
            return False
        return (
            "identity_undo_fingerprint" not in expected
            or _digest(identity.get("undo")) == expected["identity_undo_fingerprint"]
        )

    def _undo_is_current(
        self,
        person_id: str,
        known: dict,
        voice: dict,
        state: dict,
        identity: dict | None,
    ) -> bool:
        undo = self._undo_for(state, person_id)
        return bool(
            undo is not None
            and self._undo_expected(undo, known, voice, identity, state)
        )

    @staticmethod
    def _undo_for(state: dict, person_id: str) -> dict | None:
        """Return one person's independent bounded undo record, if present."""
        undo = (state.get("undo") or {}).get(person_id)
        return undo if isinstance(undo, dict) else None

    def _undo_matches(
        self, undo: dict, known: dict, voice: dict, identity: dict | None, state: dict
    ) -> bool:
        return bool(
            self._undo_for(state, undo["person_id"]) == undo
            and self._undo_expected(undo, known, voice, identity, state)
        )

    def _apply_plan(
        self, person_id: str, operation: str, plan: dict
    ) -> tuple[dict, dict]:
        if plan["kind"] == "forget_deleted":
            state = plan["state"]
            state["deleted_people"].pop(person_id, None)
            state["undo"].pop(person_id, None)
            state["revision"] += 1
            return {}, state
        if plan["kind"] == "undo":
            return self._restore_undo(person_id, plan)

        known = copy.deepcopy(plan["known"])
        voice = copy.deepcopy(plan["voice"])
        identity = copy.deepcopy(plan["identity"])
        state = copy.deepcopy(plan["state"])
        snapshot = copy.deepcopy(plan["snapshot"])
        for member_id, removed_rows in snapshot["known_samples"].items():
            remove_ids = {row["sample"]["sample_id"] for row in removed_rows}
            remaining = [
                sample
                for sample in known["speakers"].get(member_id, [])
                if sample["sample_id"] not in remove_ids
            ]
            if known["version"] == 1 and not remaining:
                known["speakers"].pop(member_id, None)
            else:
                known["speakers"][member_id] = remaining
        for reference_id in snapshot["known_v2_references"]:
            known["references"].pop(reference_id, None)
        for label in snapshot["voice_entries"]:
            for key in ("names", "references", "colors", "removed"):
                voice.get(key, {}).pop(label, None)
        for reference_id in snapshot["index_entries"]:
            state["references"].pop(reference_id, None)
        remove_profile = plan["remove_profile"]
        if remove_profile:
            identity["people"].pop(person_id, None)
            if (identity.get("undo") or {}).get("merged_person_id") == person_id:
                identity["undo"]["invalidated"] = "person evidence was deleted"
            identity["revision"] += 1
        if snapshot["voice_entries"]:
            voice["revision"] = int(voice.get("revision", 0)) + 1
        state["revision"] += 1
        if plan["permanent"]:
            state["deleted_people"].pop(person_id, None)
            state["undo"].pop(person_id, None)
        else:
            if remove_profile:
                state["deleted_people"][person_id] = {
                    "display_name": plan["person"].preferred_name,
                    "deleted_revision": state["revision"],
                }
            expected = self._expected_after(
                person_id, snapshot, known, voice, identity, state
            )
            state["undo"][person_id] = {
                "undo_id": uuid5(
                    NAMESPACE_URL,
                    f"scarecrow:undo:{person_id}:{state['revision']}:{_digest(snapshot)}",
                ).hex,
                "person_id": person_id,
                "kind": operation,
                "display_name": plan["person"].preferred_name,
                "reference_rows": self._public_reference_rows(plan["references"]),
                "snapshot": snapshot,
                "expected": expected,
            }
        changes = {}
        if snapshot["known_samples"]:
            changes["known_speakers.json"] = _library_bytes(known)
        if snapshot["known_v2_references"] and not snapshot["known_samples"]:
            changes["known_speakers.json"] = _library_bytes(known)
        if snapshot["voice_entries"]:
            changes["voice_references.json"] = _json_bytes(voice)
        if remove_profile:
            changes["speaker_identities.json"] = _json_bytes(identity, pretty=True)
        return changes, state

    @staticmethod
    def _public_reference_rows(rows: list[dict]) -> list[dict]:
        return [
            {
                key: copy.deepcopy(value)
                for key, value in row.items()
                if not key.startswith("_")
            }
            for row in rows
        ]

    def _expected_after(
        self,
        person_id: str,
        snapshot: dict,
        known: dict,
        voice: dict,
        identity: dict | None,
        state: dict,
    ) -> dict:
        expected = {
            "known_members": {
                member_id: _digest(known["speakers"].get(member_id, []))
                for member_id in snapshot["known_samples"]
            },
            "voice_labels": {
                label: _digest(self._voice_label_data(voice, label))
                for label in snapshot["voice_entries"]
            },
            "known_v2_references": {
                reference_id: _digest(known["references"].get(reference_id))
                for reference_id in snapshot["known_v2_references"]
            },
            "index_entries": {
                reference_id: _digest(state["references"].get(reference_id))
                for reference_id in snapshot["index_entries"]
            },
        }
        person = identity["people"].get(person_id) if identity else None
        expected["membership_fingerprint"] = _digest(
            person.get("members") if isinstance(person, dict) else None
        )
        if snapshot["identity_person"] is not None:
            expected["person_fingerprint"] = _digest(
                identity["people"].get(person_id) if identity else None
            )
        if snapshot["identity_undo_before"] is not None:
            expected["identity_undo_fingerprint"] = _digest(
                identity.get("undo") if identity else None
            )
        return expected

    def _restore_undo(self, person_id: str, plan: dict) -> tuple[dict, dict]:
        undo = plan["undo"]
        snapshot = undo["snapshot"]
        known = copy.deepcopy(plan["known"])
        voice = copy.deepcopy(plan["voice"])
        identity = copy.deepcopy(plan["identity"])
        state = copy.deepcopy(plan["state"])
        for member_id, removed_rows in snapshot["known_samples"].items():
            samples = known["speakers"].setdefault(member_id, [])
            for row in sorted(removed_rows, key=lambda item: item["index"]):
                index = min(row["index"], len(samples))
                samples.insert(index, copy.deepcopy(row["sample"]))
        for reference_id, reference in snapshot["known_v2_references"].items():
            known["references"][reference_id] = copy.deepcopy(reference)
        for label, values in snapshot["voice_entries"].items():
            for key, value in values.items():
                voice.setdefault(key, {})[label] = copy.deepcopy(value)
        if snapshot["identity_person"] is not None:
            if identity is None:
                raise UndoUnavailableError("identity metadata is unavailable")
            identity["people"][person_id] = copy.deepcopy(snapshot["identity_person"])
            identity["revision"] += 1
        if snapshot["identity_undo_before"] is not None:
            identity["undo"] = copy.deepcopy(snapshot["identity_undo_before"])
            if snapshot["identity_person"] is None:
                identity["revision"] += 1
        for reference_id, row in snapshot["index_entries"].items():
            state["references"][reference_id] = copy.deepcopy(row)
        if snapshot["voice_entries"]:
            voice["revision"] = int(voice.get("revision", 0)) + 1
        state["deleted_people"].pop(person_id, None)
        state["undo"].pop(person_id, None)
        state["revision"] += 1
        changes = {}
        if snapshot["known_samples"] or snapshot["known_v2_references"]:
            changes["known_speakers.json"] = _library_bytes(known)
        if snapshot["voice_entries"]:
            changes["voice_references.json"] = _json_bytes(voice)
        if (
            snapshot["identity_person"] is not None
            or snapshot["identity_undo_before"] is not None
        ):
            changes["speaker_identities.json"] = _json_bytes(identity, pretty=True)
        return changes, state
