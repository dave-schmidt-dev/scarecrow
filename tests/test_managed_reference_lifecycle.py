"""Synthetic tests for coordinated speaker reference lifecycle changes."""

from __future__ import annotations

import hashlib
from pathlib import Path

import numpy as np
import pytest

from scarecrow.speaker_identities import get_identity_store
from scarecrow.speaker_library import (
    EMBEDDING_DIM,
    EMBEDDING_MODEL_ID,
    SampleMeta,
    SpeakerLibrary,
)
from scarecrow.voice_reference_lifecycle import ReferenceLifecycle
from scarecrow.voice_reference_lifecycle_model import (
    UndoUnavailableError,
    _managed_reference_id,
)
from scarecrow.voice_reference_lifecycle_storage import (
    JOURNAL_FILENAME,
    LifecycleStorageError,
)
from scarecrow.voice_reference_store import VoiceReferenceStore


def _vector(seed: int) -> np.ndarray:
    vector = np.random.default_rng(seed).standard_normal(EMBEDDING_DIM)
    return vector / np.linalg.norm(vector)


def _meta(session: str) -> SampleMeta:
    return SampleMeta(
        session=session,
        date="2026-11-27",
        duration_s=10.0,
        similarity_at_admission=None,
        embedding_model=EMBEDDING_MODEL_ID,
    )


def _seed_people(root: Path) -> tuple[dict[str, str], dict[str, np.ndarray]]:
    library = SpeakerLibrary.load(root / "known_speakers.json")
    vectors = {"member-a": _vector(1), "member-b": _vector(2)}
    for member_id, vector in vectors.items():
        result = library.admit(member_id, vector, _meta(f"historical-{member_id}"))
        assert result.ok
    library.save()

    voice = VoiceReferenceStore(root / "voice_references.json")
    voice.record_name("VOICE_A", "Person A")
    identities = get_identity_store(root)
    people = {
        "a": identities.create_person(
            "Person A",
            members=[
                {"source": "known_speakers", "member_id": "member-a"},
                {"source": "voice_references", "member_id": "VOICE_A"},
            ],
        ),
        "b": identities.create_person("Person B", members=[{"member_id": "member-b"}]),
    }
    return people, vectors


def _apply(
    lifecycle: ReferenceLifecycle, person_id: str, operation: str, reference_id=None
):
    preview = lifecycle.preview(person_id, operation, reference_id)
    return lifecycle.apply(
        person_id,
        operation,
        preview["preview_digest"],
        confirmed=True,
        reference_id=reference_id,
    )


def test_undo_for_deleted_person_survives_other_person_edit_delete_and_forget(
    tmp_path: Path,
) -> None:
    people, _vectors = _seed_people(tmp_path)
    lifecycle = ReferenceLifecycle(tmp_path)

    _apply(lifecycle, people["a"], "delete_person")
    assert next(
        row for row in lifecycle.deleted_people() if row["person_id"] == people["a"]
    )["undo_available"]

    b_reference = lifecycle.references(people["b"])["references"][0]["reference_id"]
    _apply(lifecycle, people["b"], "remove_reference", b_reference)
    _apply(lifecycle, people["b"], "delete_person")
    _apply(lifecycle, people["b"], "forget")

    restarted = ReferenceLifecycle(tmp_path)
    deleted = {row["person_id"]: row for row in restarted.deleted_people()}
    assert deleted[people["a"]]["undo_available"] is True
    assert people["b"] not in deleted

    _apply(restarted, people["a"], "undo")
    assert restarted.references(people["a"])["legacy_count"] == 1
    assert restarted.deleted_people() == []
    library = SpeakerLibrary.load(tmp_path / "known_speakers.json")
    assert "member-a" in library._speakers
    assert "member-b" not in library._speakers


@pytest.mark.parametrize(
    "fail_after",
    [
        "known_speakers.json",
        "voice_references.json",
        "speaker_identities.json",
        "voice_reference_lifecycle.json",
    ],
)
def test_preloaded_readers_recover_partial_delete_at_each_file_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_after: str
) -> None:
    people, vectors = _seed_people(tmp_path)
    original_audio = tmp_path / "synthetic-original.wav"
    original_audio.write_bytes(b"owner audio remains untouched")
    original_audio_sha = hashlib.sha256(original_audio.read_bytes()).hexdigest()

    preloaded_library = SpeakerLibrary.load(tmp_path / "known_speakers.json")
    preloaded_identities = get_identity_store(tmp_path)
    preloaded_voice = VoiceReferenceStore(tmp_path / "voice_references.json")
    assert any(
        match.name == "member-a"
        for match in preloaded_library.match(vectors["member-a"])
    )
    assert "VOICE_A" in preloaded_voice.names()

    lifecycle = ReferenceLifecycle(tmp_path)
    preview = lifecycle.preview(people["a"], "delete_person")
    import scarecrow.voice_reference_lifecycle_storage as storage

    atomic_write = storage.atomic_write_bytes
    injected = False

    def fail_after_target(path, data, **kwargs):
        nonlocal injected
        result = atomic_write(path, data, **kwargs)
        if Path(path).name == fail_after and not injected:
            injected = True
            raise OSError("synthetic crash after one target replacement")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(storage, "atomic_write_bytes", fail_after_target)
        with pytest.raises(OSError, match="synthetic crash"):
            lifecycle.apply(
                people["a"],
                "delete_person",
                preview["preview_digest"],
                confirmed=True,
            )

    assert injected
    assert (tmp_path / JOURNAL_FILENAME).exists()

    # Each long-lived reader must recover the entire transaction before using
    # its preloaded cache, and newly created readers must see the same result.
    assert preloaded_library.stats()["total_samples"] == 1
    matches = preloaded_library.match(vectors["member-a"])
    assert all(match.name != "member-a" for match in matches)
    assert all(match.tier not in {"high", "low"} for match in matches)
    assert any(match.name == "member-b" for match in matches)
    assert "VOICE_A" not in preloaded_voice.names()
    assert all(
        row["person_id"] != people["a"]
        for row in preloaded_identities.catalog()["people"]
    )
    assert (
        SpeakerLibrary.load(tmp_path / "known_speakers.json").stats()["total_samples"]
        == 1
    )
    assert not (tmp_path / JOURNAL_FILENAME).exists()
    assert hashlib.sha256(original_audio.read_bytes()).hexdigest() == original_audio_sha
    assert next(
        row
        for row in ReferenceLifecycle(tmp_path).deleted_people()
        if row["person_id"] == people["a"]
    )["undo_available"]


def test_torn_journal_conflict_stays_unreadable(tmp_path: Path, monkeypatch) -> None:
    people, _vectors = _seed_people(tmp_path)
    lifecycle = ReferenceLifecycle(tmp_path)
    preview = lifecycle.preview(people["a"], "delete_person")

    import scarecrow.voice_reference_lifecycle_storage as storage

    atomic_write = storage.atomic_write_bytes

    def fail_after_identity(path, data, **kwargs):
        result = atomic_write(path, data, **kwargs)
        if Path(path).name == "speaker_identities.json":
            raise OSError("synthetic crash")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(storage, "atomic_write_bytes", fail_after_identity)
        with pytest.raises(OSError, match="synthetic crash"):
            lifecycle.apply(
                people["a"],
                "delete_person",
                preview["preview_digest"],
                confirmed=True,
            )

    # A non-cooperating replacement is neither overwritten nor served as a
    # recovered snapshot when it conflicts with the durable redo journal.
    path = tmp_path / "known_speakers.json"
    path.write_bytes(b"external replacement")
    with pytest.raises(LifecycleStorageError, match="conflicts with newer data"):
        SpeakerLibrary.load(path)
    assert path.read_bytes() == b"external replacement"


def test_recovery_preflights_late_conflict_before_replacing_any_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    people, _vectors = _seed_people(tmp_path)
    lifecycle = ReferenceLifecycle(tmp_path)
    preview = lifecycle.preview(people["a"], "delete_person")
    known_path = tmp_path / "known_speakers.json"
    voice_path = tmp_path / "voice_references.json"
    identity_path = tmp_path / "speaker_identities.json"
    known_before = known_path.read_bytes()
    voice_before = voice_path.read_bytes()

    import scarecrow.voice_reference_lifecycle_storage as storage

    atomic_write = storage.atomic_write_bytes

    def crash_before_first_target(path, data, **kwargs):
        if Path(path).name == "known_speakers.json":
            raise OSError("synthetic crash before first target")
        return atomic_write(path, data, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(storage, "atomic_write_bytes", crash_before_first_target)
        with pytest.raises(OSError, match="before first target"):
            lifecycle.apply(
                people["a"],
                "delete_person",
                preview["preview_digest"],
                confirmed=True,
            )

    # Simulate a later external edit to a journal target. Recovery must detect
    # this conflict before replacing the earlier, still-before target files.
    identity_path.write_bytes(identity_path.read_bytes() + b" ")
    identity_conflict = identity_path.read_bytes()
    with pytest.raises(LifecycleStorageError, match="conflicts with newer data"):
        SpeakerLibrary.load(known_path)
    assert known_path.read_bytes() == known_before
    assert voice_path.read_bytes() == voice_before
    assert identity_path.read_bytes() == identity_conflict
    assert (tmp_path / JOURNAL_FILENAME).exists()


def test_schema2_delete_preserves_other_identity_evidence(tmp_path: Path) -> None:
    from scarecrow.speaker_library import migrate_library
    from scarecrow.speaker_library.persistence import read_library_data

    path = tmp_path / "known_speakers.json"
    library = SpeakerLibrary.load(path)
    for member_id, seeds in (("member-a", (11,)), ("member-b", (12, 13))):
        for seed in seeds:
            result = library.admit(member_id, _vector(seed), _meta(f"v1-{seed}"))
            assert result.ok
    library.save()
    migrate_library(path)

    canonical = read_library_data(path)
    member_a = next(
        identity_id
        for identity_id, row in canonical["identities"].items()
        if row["name"] == "member-a"
    )
    member_b = next(
        identity_id
        for identity_id, row in canonical["identities"].items()
        if row["name"] == "member-b"
    )
    references_for_b = {
        reference_id: row
        for reference_id, row in canonical["references"].items()
        if row["identity_id"] == member_b
    }
    assert len(references_for_b) == 2
    identities = get_identity_store(tmp_path)
    person_a = identities.create_person("Person A", members=[{"member_id": member_a}])
    identities.create_person("Person B", members=[{"member_id": member_b}])

    lifecycle = ReferenceLifecycle(tmp_path)
    _apply(lifecycle, person_a, "delete_person")
    after_delete = read_library_data(path)
    assert after_delete["speakers"][member_a] == []
    assert after_delete["references"] == references_for_b
    assert len(after_delete["speakers"][member_b]) == 2

    _apply(ReferenceLifecycle(tmp_path), person_a, "undo")
    after_undo = read_library_data(path)
    assert len(after_undo["speakers"][member_a]) == 1
    assert after_undo["references"] == canonical["references"]
    assert len(after_undo["speakers"][member_b]) == 2


def test_reference_undo_refuses_after_person_membership_changes(
    tmp_path: Path,
) -> None:
    people, _vectors = _seed_people(tmp_path)
    library = SpeakerLibrary.load(tmp_path / "known_speakers.json")
    added = library.admit("member-a", _vector(21), _meta("historical-a-2"))
    assert added.ok
    library.save()

    lifecycle = ReferenceLifecycle(tmp_path)
    rows = lifecycle.references(people["a"])["references"]
    assert len(rows) == 2
    reference_id = _managed_reference_id(
        people["a"], "known_speakers", "member-a", added.sample_id
    )
    assert reference_id in {row["reference_id"] for row in rows}
    _apply(lifecycle, people["a"], "remove_reference", reference_id)

    identities = get_identity_store(tmp_path)
    merge = identities.merge_preview(people["a"], people["b"])
    identities.merge_confirm(
        people["a"], people["b"], merge["preview_digest"], confirmed=True
    )
    with pytest.raises(UndoUnavailableError, match="saved evidence changed"):
        lifecycle.preview(people["a"], "undo")

    current = SpeakerLibrary.load(tmp_path / "known_speakers.json")
    assert len(current._speakers["member-a"]) == 1
