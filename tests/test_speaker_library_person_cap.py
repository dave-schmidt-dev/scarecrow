"""Saved-person admission limits across merged speaker-library members."""

from __future__ import annotations

from pathlib import Path

import numpy as np

from scarecrow.speaker_identities import SpeakerIdentityStore
from scarecrow.speaker_library import EMBEDDING_MODEL_ID, SampleMeta, SpeakerLibrary
from scarecrow.speaker_library.migration import migrate_library
from scarecrow.speaker_library.primitives import MAX_SAMPLES_PER_PERSON


def _vector(seed: int) -> np.ndarray:
    return np.random.default_rng(seed).standard_normal(256)


def _meta(session: str) -> SampleMeta:
    return SampleMeta(session, "2026-10-02", 12.0, None, EMBEDDING_MODEL_ID)


def _migrated_library(tmp_path: Path) -> SpeakerLibrary:
    path = tmp_path / "known_speakers.json"
    library = SpeakerLibrary.load(path)
    assert library.admit("Alice", _vector(1), _meta("alice")).ok
    assert library.admit("Bob", _vector(2), _meta("bob")).ok
    library.save()
    migrate_library(path)
    return SpeakerLibrary.load(path)


def test_schema2_admission_cap_aggregates_merged_member_samples(tmp_path):
    library = _migrated_library(tmp_path)
    alice_id = library.resolve_identity("Alice")
    bob_id = library.resolve_identity("Bob")
    SpeakerIdentityStore(tmp_path).create_person(
        preferred_name="Merged caller",
        members=[
            {"source": "known_speakers", "member_id": alice_id},
            {"source": "known_speakers", "member_id": bob_id},
        ],
    )

    initial = sum(len(library._speakers[key]) for key in (alice_id, bob_id))
    for index in range(MAX_SAMPLES_PER_PERSON - initial):
        assert library.admit(
            alice_id,
            _vector(6100 + index),
            _meta(f"merged-alice-{index}"),
        ).ok
    before = {key: list(rows) for key, rows in library._speakers.items()}
    refused = library.admit(bob_id, _vector(6200), _meta("merged-over-cap"))
    assert refused.reason == "capacity_full"
    assert library._speakers == before


def test_schema2_name_based_commit_admission_uses_saved_person_capacity(tmp_path):
    library = _migrated_library(tmp_path)
    alice_id = library.resolve_identity("Alice")
    SpeakerIdentityStore(tmp_path).create_person(
        preferred_name="Saved Alice",
        members=[{"source": "known_speakers", "member_id": alice_id}],
    )
    for index in range(MAX_SAMPLES_PER_PERSON - 1):
        assert library.admit(
            alice_id,
            _vector(6500 + index),
            _meta(f"saved-alice-{index}"),
        ).ok
    library.save()
    before = (tmp_path / "known_speakers.json").read_bytes()

    result = library.commit(
        lambda fresh: fresh.admit("Saved Alice", _vector(6600), _meta("over-cap"))
    )

    assert result.reason == "capacity_full"
    assert (tmp_path / "known_speakers.json").read_bytes() == before


def test_legacy_admission_commit_counts_all_members_of_saved_person(tmp_path):
    path = tmp_path / "known_speakers.json"
    library = SpeakerLibrary.load(path)
    for index in range(MAX_SAMPLES_PER_PERSON):
        assert library.admit("Alice", _vector(6300 + index), _meta(f"Alice-{index}")).ok
    library.save()
    SpeakerIdentityStore(tmp_path).create_person(
        preferred_name="Merged caller",
        members=[{"source": "known_speakers", "member_id": "Alice"}],
    )

    before = path.read_bytes()
    result = library.commit(
        lambda fresh: fresh.admit("Merged caller", _vector(6400), _meta("over-cap"))
    )
    assert result.reason == "capacity_full"
    assert path.read_bytes() == before


def test_legacy_commit_still_caps_member_after_its_alias_is_removed(tmp_path):
    path = tmp_path / "known_speakers.json"
    library = SpeakerLibrary.load(path)
    for label, offset in (("A", 0), ("B", 100)):
        for index in range(MAX_SAMPLES_PER_PERSON // 2):
            assert library.admit(
                label,
                _vector(6700 + offset + index),
                _meta(f"{label}-{index}"),
            ).ok
    library.save()

    people = SpeakerIdentityStore(tmp_path)
    person_id = people.create_person(
        preferred_name="A",
        aliases=["B"],
        members=[
            {"source": "known_speakers", "member_id": "A"},
            {"source": "known_speakers", "member_id": "B"},
        ],
    )
    people.edit_person(person_id, preferred_name="Person A", aliases=[])
    person = next(
        row for row in people.catalog()["people"] if row["person_id"] == person_id
    )
    assert "B" not in person["aliases"]
    assert any(
        member["source"] == "known_speakers" and member["member_id"] == "B"
        for member in person["members"]
    )

    before = path.read_bytes()
    result = library.commit(
        lambda fresh: fresh.admit("B", _vector(6900), _meta("after-rename"))
    )
    assert result.reason == "capacity_full"
    assert path.read_bytes() == before


def test_cap_pruning_and_rename_reconfirmation(tmp_path):
    library = _migrated_library(tmp_path)
    samples = list(library._speakers[library.resolve_identity("Alice")])
    member_id = library.resolve_identity("Alice")
    assert library.rename_identity(member_id, "Renamed") == member_id
    duplicate = library.admit(
        "Renamed", np.array(samples[0]["embedding"]), _meta("alice")
    )
    assert duplicate.reason == "duplicate"
    for index in range(2, MAX_SAMPLES_PER_PERSON + 1):
        assert library.admit(member_id, _vector(index), _meta(str(index))).ok
    assert len(library._speakers[member_id]) == MAX_SAMPLES_PER_PERSON
    before = list(library._speakers[member_id])
    refused = library.admit(
        member_id, _vector(MAX_SAMPLES_PER_PERSON + 1), _meta("over-cap")
    )
    assert refused.reason == "capacity_full"
    assert library._speakers[member_id] == before
    library.save()
    sample_id = library._speakers[member_id][0]["sample_id"]
    assert library.commit(lambda fresh: fresh.evict(member_id, sample_id))
    assert len(library._speakers[member_id]) == MAX_SAMPLES_PER_PERSON - 1
    assert library.commit(lambda fresh: fresh.prune(member_id)) == (
        MAX_SAMPLES_PER_PERSON - 1
    )
    final = SpeakerLibrary.load(tmp_path / "known_speakers.json")
    assert final._speakers[member_id] == []
    assert all(row["identity_id"] != member_id for row in final._references.values())
