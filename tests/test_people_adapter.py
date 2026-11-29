"""Synthetic end-to-end coverage for the saved people runtime bridge."""

from __future__ import annotations

import json

from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.runtime_protocol import CommandName, RuntimeCommand
from scarecrow.speaker_library import SpeakerLibrary
from scarecrow.voice_reference_store import VoiceReferenceStore
from tests._speaker_library_support import _admit_ok


def _request(runtime: RuntimeCoordinator, action: str, **fields) -> dict:
    command = RuntimeCommand(
        CommandName.RECORDING_VOICE_REFERENCE,
        "people-settings-test",
        {"action": action, **fields},
    )
    response = runtime.dispatch_operation(command).wait(10).response
    if not response.ok:
        raise AssertionError(f"{action} failed: {response.error}")
    return response.payload


def _saved_people_fixture(root):
    library_path = root / "known_speakers.json"
    library = SpeakerLibrary.load(library_path)
    for name, seed in (("Avery", 41), ("Jordan", 72)):
        library.commit(lambda current, n=name, s=seed: _admit_ok(current, n, s))
    references = VoiceReferenceStore(root / "voice_references.json")
    references.record_name("Avery", "Avery")
    return library_path.read_bytes(), references.path.read_bytes()


def _new_runtime(root):
    return RuntimeCoordinator(recordings_root=root)


def test_first_people_list_imports_both_local_catalogs_without_merging_names(tmp_path):
    library_bytes, reference_bytes = _saved_people_fixture(tmp_path)
    runtime = _new_runtime(tmp_path)
    try:
        result = _request(runtime, "people_list")
    finally:
        runtime.shutdown()

    assert result["schema"] == "people_list_v1"
    people = result["people"]
    matching_names = [
        person for person in people if person["preferred_name"] == "Avery"
    ]
    assert len(matching_names) == 2
    assert len({person["person_id"] for person in matching_names}) == 2
    assert {
        member for person in matching_names for member in person["member_identities"]
    } == {"known_speakers:Avery", "voice_references:Avery"}
    assert (
        next(person for person in people if person["preferred_name"] == "Jordan")[
            "reference_count"
        ]
        == 1
    )
    assert library_bytes == (tmp_path / "known_speakers.json").read_bytes()
    assert reference_bytes == (tmp_path / "voice_references.json").read_bytes()
    assert "embedding" not in json.dumps(result).casefold()
    assert str(tmp_path) not in json.dumps(result)


def test_disabled_people_list_discovers_virtual_rows_without_writing_catalog(tmp_path):
    library_bytes, reference_bytes = _saved_people_fixture(tmp_path)
    runtime = _new_runtime(tmp_path)
    try:
        # Runtime voices are disabled by the normal runtime control.
        runtime._vi_voices_enabled = False
        result = _request(runtime, "people_list")
    finally:
        runtime.shutdown()

    assert len(result["people"]) == 3
    assert not (tmp_path / "speaker_identities.json").exists()
    assert not (tmp_path / "speaker_identities.json.lock").exists()
    assert library_bytes == (tmp_path / "known_speakers.json").read_bytes()
    assert reference_bytes == (tmp_path / "voice_references.json").read_bytes()


def test_malformed_source_is_reported_without_creating_people_metadata(tmp_path):
    library_path = tmp_path / "known_speakers.json"
    library = SpeakerLibrary.load(library_path)
    library.commit(lambda current: _admit_ok(current, "Mina", 19))
    voice_path = tmp_path / "voice_references.json"
    voice_path.write_text('{"names": [], "references": {}}')
    known_before = library_path.read_bytes()
    voice_before = voice_path.read_bytes()

    runtime = _new_runtime(tmp_path)
    try:
        command = RuntimeCommand(
            CommandName.RECORDING_VOICE_REFERENCE,
            "malformed-source-test",
            {"action": "people_list"},
        )
        response = runtime.dispatch_operation(command).wait(10).response
        assert response.ok is False
    finally:
        runtime.shutdown()

    assert library_path.read_bytes() == known_before
    assert voice_path.read_bytes() == voice_before
    assert not (tmp_path / "speaker_identities.json").exists()


def test_oversized_source_catalog_fails_before_people_metadata_is_written(tmp_path):
    voice_path = tmp_path / "voice_references.json"
    names = {f"person-{index}": f"Person {index}" for index in range(1001)}
    voice_path.write_text(json.dumps({"names": names, "references": {}}))
    source_before = voice_path.read_bytes()

    runtime = _new_runtime(tmp_path)
    try:
        response = (
            runtime.dispatch_operation(
                RuntimeCommand(
                    CommandName.RECORDING_VOICE_REFERENCE,
                    "oversized-people-test",
                    {"action": "people_list"},
                )
            )
            .wait(10)
            .response
        )
        assert response.ok is False
    finally:
        runtime.shutdown()

    assert voice_path.read_bytes() == source_before
    assert not (tmp_path / "speaker_identities.json").exists()
    assert not (tmp_path / "speaker_identities.json.lock").exists()


def test_merge_reopen_search_alias_and_undo_leave_source_libraries_unchanged(tmp_path):
    library_bytes, reference_bytes = _saved_people_fixture(tmp_path)
    runtime = _new_runtime(tmp_path)
    try:
        listed = _request(runtime, "people_list")
        by_name = {person["preferred_name"]: person for person in listed["people"]}
        first = by_name["Jordan"]
        second = next(
            person
            for person in listed["people"]
            if person["preferred_name"] == "Avery"
            and "known_speakers:Avery" in person["member_identities"]
        )
        preview = _request(
            runtime,
            "people_preview",
            source_person_id=first["person_id"],
            target_person_id=second["person_id"],
        )
        assert len(preview["preview_digest"]) == 64
        assert preview["source_summary"]["preferred_name"] == "Jordan"
        assert preview["target_summary"]["preferred_name"] == "Avery"
        assert preview["source_summary"]["references"][0]["member_id"] == "Jordan"
        assert preview["target_summary"]["references"][0]["member_id"] == "Avery"
        assert preview["proposed_reference_count"] == 2
        merged = _request(
            runtime,
            "people_merge",
            source_person_id=first["person_id"],
            target_person_id=second["person_id"],
            preview_digest=preview["preview_digest"],
            confirmed=True,
        )
        assert merged["person"]["can_undo"] is True
        assert merged["person"]["person_id"] == second["person_id"]
    finally:
        runtime.shutdown()

    runtime = _new_runtime(tmp_path)
    try:
        reopened = _request(runtime, "people_list")
        [person] = [
            item
            for item in reopened["people"]
            if item["person_id"] == second["person_id"]
        ]
        assert "Jordan" in person["aliases"]
        assert person["preferred_name"] == "Avery"
        assert person["reference_count"] == 2
        _request(
            runtime,
            "people_undo",
            person_id=person["person_id"],
            undo_revision=person["undo_revision"],
            confirmed=True,
        )
        restored = _request(runtime, "people_list")["people"]
        assert {item["person_id"] for item in restored} >= {
            first["person_id"],
            second["person_id"],
        }
        reference_counts = {
            member: person["reference_count"]
            for person in restored
            for member in person["member_identities"]
        }
        assert reference_counts == {
            "known_speakers:Jordan": 1,
            "known_speakers:Avery": 1,
            "voice_references:Avery": 0,
        }
    finally:
        runtime.shutdown()
    assert library_bytes == (tmp_path / "known_speakers.json").read_bytes()
    assert reference_bytes == (tmp_path / "voice_references.json").read_bytes()


def test_merge_preview_keeps_wire_source_target_order_and_target_survives(tmp_path):
    library = SpeakerLibrary.load(tmp_path / "known_speakers.json")
    library.commit(lambda current: _admit_ok(current, "Source", 21))
    library.commit(lambda current: _admit_ok(current, "Target", 31))
    library.commit(lambda current: _admit_ok(current, "Target", 32))

    runtime = _new_runtime(tmp_path)
    try:
        people = _request(runtime, "people_list")["people"]
        source = next(
            person for person in people if person["preferred_name"] == "Source"
        )
        target = next(
            person for person in people if person["preferred_name"] == "Target"
        )
        fields = {
            "source_person_id": source["person_id"],
            "target_person_id": target["person_id"],
        }
        preview = _request(runtime, "people_preview", **fields)

        assert preview["source_summary"]["preferred_name"] == "Source"
        assert preview["source_summary"]["member_identities"] == [
            "known_speakers:Source"
        ]
        assert preview["source_summary"]["reference_count"] == 1
        assert preview["target_summary"]["preferred_name"] == "Target"
        assert preview["target_summary"]["member_identities"] == [
            "known_speakers:Target"
        ]
        assert preview["target_summary"]["reference_count"] == 2
        assert preview["proposed_preferred_name"] == "Target"
        assert preview["proposed_reference_count"] == 3

        merged = _request(
            runtime,
            "people_merge",
            **fields,
            preview_digest=preview["preview_digest"],
            confirmed=True,
        )["person"]
        assert merged["person_id"] == target["person_id"]
        assert merged["preferred_name"] == "Target"
        assert "Source" in merged["aliases"]
        assert merged["reference_count"] == 3
        assert merged["can_undo"] is True

        _request(
            runtime,
            "people_undo",
            person_id=target["person_id"],
            undo_revision=merged["undo_revision"],
            confirmed=True,
        )
        restored = _request(runtime, "people_list")["people"]
        assert {person["person_id"] for person in restored} == {
            source["person_id"],
            target["person_id"],
        }
    finally:
        runtime.shutdown()


def test_people_reads_use_fresh_grouped_samples_without_rewriting_fingerprints(
    tmp_path,
):
    _saved_people_fixture(tmp_path)
    runtime = _new_runtime(tmp_path)
    identity_path = tmp_path / "speaker_identities.json"
    library_path = tmp_path / "known_speakers.json"
    voice_path = tmp_path / "voice_references.json"
    try:
        people = _request(runtime, "people_list")["people"]
        known_avery = next(
            person
            for person in people
            if person["preferred_name"] == "Avery"
            and "known_speakers:Avery" in person["member_identities"]
        )
        voice_avery = next(
            person
            for person in people
            if person["preferred_name"] == "Avery"
            and "voice_references:Avery" in person["member_identities"]
        )
        jordan = next(
            person for person in people if person["preferred_name"] == "Jordan"
        )
        grouped = _request(
            runtime,
            "people_preview",
            source_person_id=voice_avery["person_id"],
            target_person_id=known_avery["person_id"],
        )
        _request(
            runtime,
            "people_merge",
            source_person_id=voice_avery["person_id"],
            target_person_id=known_avery["person_id"],
            preview_digest=grouped["preview_digest"],
            confirmed=True,
        )

        identity_before_reads = identity_path.read_bytes()
        original_sample_id = json.loads(library_path.read_text())["speakers"]["Avery"][
            0
        ]["sample_id"]
        library = SpeakerLibrary.load(library_path)
        added = library.commit(lambda fresh: _admit_ok(fresh, "Avery", 93))
        assert added.ok
        library_before_reads = library_path.read_bytes()
        voice_before_reads = voice_path.read_bytes()

        updated = _request(runtime, "people_list")["people"]
        [avery] = [
            person
            for person in updated
            if person["person_id"] == known_avery["person_id"]
        ]
        assert avery["reference_count"] == 2
        references = {
            (item["source"], item["member_id"]): item for item in avery["references"]
        }
        assert references[("known_speakers", "Avery")]["reference_count"] == 2
        assert references[("voice_references", "Avery")]["reference_count"] == 0
        assert identity_path.read_bytes() == identity_before_reads
        assert library_path.read_bytes() == library_before_reads
        assert voice_path.read_bytes() == voice_before_reads

        preview = _request(
            runtime,
            "people_preview",
            source_person_id=jordan["person_id"],
            target_person_id=avery["person_id"],
        )
        assert preview["target_summary"]["reference_count"] == 2
        assert preview["source_summary"]["reference_count"] == 1
        assert preview["proposed_reference_count"] == 3
        assert identity_path.read_bytes() == identity_before_reads
        assert library_path.read_bytes() == library_before_reads
        assert voice_path.read_bytes() == voice_before_reads

        removed = library.commit(lambda fresh: fresh.evict("Avery", original_sample_id))
        assert removed
        library_before_reads = library_path.read_bytes()
        updated = _request(runtime, "people_list")["people"]
        [avery] = [
            person
            for person in updated
            if person["person_id"] == known_avery["person_id"]
        ]
        assert avery["reference_count"] == 1
        references = {
            (item["source"], item["member_id"]): item for item in avery["references"]
        }
        assert references[("known_speakers", "Avery")]["reference_count"] == 1
        assert references[("known_speakers", "Avery")]["status"] == "evidence_conflict"
        assert identity_path.read_bytes() == identity_before_reads
        assert library_path.read_bytes() == library_before_reads
        assert voice_path.read_bytes() == voice_before_reads
    finally:
        runtime.shutdown()


def test_edit_uses_revision_guard_and_controls_future_suggestions(tmp_path):
    _saved_people_fixture(tmp_path)
    runtime = _new_runtime(tmp_path)
    try:
        [person] = [
            item
            for item in _request(runtime, "people_list")["people"]
            if item["preferred_name"] == "Jordan"
        ]
        edited = _request(
            runtime,
            "people_edit",
            person_id=person["person_id"],
            preferred_name="Jordy",
            aliases=["Jordan", " JORDAN ", "Jordy"],
            suggestions_enabled=False,
            expected_revision=person["revision"],
        )
        assert edited["person"]["preferred_name"] == "Jordy"
        assert edited["person"]["aliases"] == ["Jordan"]
        assert edited["person"]["suggestions_enabled"] is False
        renamed = _request(
            runtime,
            "people_edit",
            person_id=person["person_id"],
            preferred_name="Jordan",
            aliases=[],
            suggestions_enabled=False,
            expected_revision=edited["revision"],
        )
        assert renamed["person"]["aliases"] == ["Jordy"]
    finally:
        runtime.shutdown()

    stale_runtime = _new_runtime(tmp_path)
    try:
        assert (
            stale_runtime.dispatch_operation(
                RuntimeCommand(
                    CommandName.RECORDING_VOICE_REFERENCE,
                    "stale-people-settings-test",
                    {
                        "action": "people_edit",
                        "person_id": person["person_id"],
                        "preferred_name": "Jordan",
                        "aliases": [],
                        "suggestions_enabled": True,
                        "expected_revision": person["revision"],
                    },
                )
            )
            .wait(10)
            .response.ok
            is False
        )
    finally:
        stale_runtime.shutdown()


def test_people_mutations_require_exact_confirmation_and_digest(tmp_path):
    _saved_people_fixture(tmp_path)
    runtime = _new_runtime(tmp_path)
    try:
        people = _request(runtime, "people_list")["people"]
        first, second = people[:2]
        preview = _request(
            runtime,
            "people_preview",
            source_person_id=first["person_id"],
            target_person_id=second["person_id"],
        )
        stale = RuntimeCommand(
            CommandName.RECORDING_VOICE_REFERENCE,
            "stale-preview-test",
            {
                "action": "people_merge",
                "source_person_id": first["person_id"],
                "target_person_id": second["person_id"],
                "preview_digest": "0" * 64,
                "confirmed": True,
            },
        )
        assert runtime.dispatch_operation(stale).wait(10).response.ok is False
        unconfirmed = RuntimeCommand(
            CommandName.RECORDING_VOICE_REFERENCE,
            "unconfirmed-preview-test",
            {
                "action": "people_merge",
                "source_person_id": first["person_id"],
                "target_person_id": second["person_id"],
                "preview_digest": preview["preview_digest"],
                "confirmed": 1,
            },
        )
        assert runtime.dispatch_operation(unconfirmed).wait(10).response.ok is False
    finally:
        runtime.shutdown()
