"""Exercise the Mac bridge against a real temporary recognition library."""

from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.runtime_protocol import CommandName, RuntimeCommand
from scarecrow.speaker_library import SpeakerLibrary
from scarecrow.speaker_review import _match_library
from tests._speaker_library_support import _admit_ok, _vec


def request(runtime, action, **fields):
    command = RuntimeCommand(
        CommandName.RECORDING_VOICE_REFERENCE,
        "people-journey",
        {"action": action, **fields},
    )
    reply = runtime.dispatch_operation(command).wait(10).response
    assert reply.ok, (action, reply)
    return reply.payload


def test_merge_reopen_find_both_names_disable_and_undo(tmp_path):
    path = tmp_path / "known_speakers.json"
    library = SpeakerLibrary.load(path)
    for name, seed in (("North", 19), ("Nora", 35)):
        _admit_ok(library, name, seed)
    library.save()
    original = path.read_bytes()
    archive = tmp_path / "prior-call"
    archive.mkdir()
    transcript = archive / "transcript.jsonl"
    transcript.write_text(
        '{"type":"transcript","text":"Synthetic greeting","speaker":"North",'
        '"source":"sys","elapsed":1.0}\n'
    )
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        initial = request(runtime, "people_list")["people"]
        by_name = {p["preferred_name"]: p for p in initial}
        assert set(by_name) == {"North", "Nora"}
        source, target = by_name["North"]["person_id"], by_name["Nora"]["person_id"]
        fields = {"source_person_id": source, "target_person_id": target}
        preview = request(runtime, "people_preview", **fields)
        assert preview["source_summary"]["preferred_name"] == "North"
        assert preview["target_summary"]["preferred_name"] == "Nora"
        assert preview["proposed_preferred_name"] == "Nora"
        assert preview["proposed_reference_count"] == 2
        request(
            runtime,
            "people_merge",
            **fields,
            preview_digest=preview["preview_digest"],
            confirmed=True,
        )
    finally:
        runtime.shutdown()

    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        [merged] = request(runtime, "people_list")["people"]
        assert {merged["preferred_name"], *merged["aliases"]} >= {"Nora", "North"}
        assert merged["person_id"] == target
        assert merged["preferred_name"] == "Nora"
        assert merged["reference_count"] == 2
        prior_call = runtime.document_store.load_document("prior-call")
        assert [line.speaker for line in prior_call.entries] == ["North"]
        request(
            runtime,
            "people_undo",
            person_id=merged["person_id"],
            undo_revision=merged["undo_revision"],
            confirmed=True,
        )
        restored = request(runtime, "people_list")["people"]
        assert {p["person_id"] for p in restored} == {source, target}
        assert all(p["reference_count"] == 1 for p in restored)
        assert path.read_bytes() == original
        for enabled in (False, True):
            revision = request(runtime, "people_list")["revision"]
            request(
                runtime,
                "people_edit",
                person_id=target,
                preferred_name="Nora",
                aliases=["Noor"],
                suggestions_enabled=enabled,
                expected_revision=revision,
            )
            pair = (0, "SPEAKER_00")
            suggestion = _match_library(
                SpeakerLibrary.load(path), [pair], {pair: _vec(35)}
            )[pair]
            assert (suggestion is not None and suggestion[0] == "Nora") == enabled
        assert path.read_bytes() == original
    finally:
        runtime.shutdown()


def test_editing_merged_person_removes_undo_from_settings_after_reopen(tmp_path):
    library = SpeakerLibrary.load(tmp_path / "known_speakers.json")
    for name, seed in (("Elm", 3), ("Ash", 8)):
        _admit_ok(library, name, seed)
    library.save()
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        source, target = request(runtime, "people_list")["people"]
        pair = {
            "source_person_id": source["person_id"],
            "target_person_id": target["person_id"],
        }
        digest = request(runtime, "people_preview", **pair)["preview_digest"]
        merged = request(
            runtime, "people_merge", **pair, preview_digest=digest, confirmed=True
        )
        assert merged["person"]["can_undo"]
        changed = request(
            runtime,
            "people_edit",
            person_id=target["person_id"],
            preferred_name="Chosen",
            aliases=["Another"],
            suggestions_enabled=False,
            expected_revision=merged["revision"],
        )
        assert not changed["person"]["can_undo"]
        assert target["preferred_name"] in changed["person"]["aliases"]
    finally:
        runtime.shutdown()
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        catalog = request(runtime, "people_list")
        assert not catalog["undo_available"]
        assert catalog["undo_person_id"] is None
        [person] = catalog["people"]
        assert person["undo_revision"] is None
    finally:
        runtime.shutdown()
