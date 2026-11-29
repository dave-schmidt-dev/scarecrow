"""Source-lock race tests for identity enrollment, merge, and undo."""

import json
import threading
from pathlib import Path

import pytest

import scarecrow.speaker_identities as identities_module
from scarecrow.speaker_identities import (
    PeopleError,
    SpeakerIdentityStore,
    StalePreviewError,
    UndoInvalidatedError,
    fingerprint_member,
)
from scarecrow.speaker_library.primitives import MAX_SAMPLES_PER_PERSON, _library_lock


def _seed_library(root: Path, speakers: dict[str, list[str]]) -> None:
    data = {
        "version": 1,
        "embedding_model": "pyannote/wespeaker-voxceleb-resnet34-LM",
        "thresholds": {"T_high": 0.70, "T_low": 0.55},
        "speakers": {
            name: [{"sample_id": sample_id} for sample_id in sample_ids]
            for name, sample_ids in speakers.items()
        },
    }
    (root / "known_speakers.json").write_text(json.dumps(data))


def _sample_count_merge_case(
    root: Path,
    first_count: int,
    second_count: int,
    second_voice_reference_count: int = 0,
):
    first_samples = [f"first-{index}" for index in range(first_count)]
    second_samples = [f"second-{index}" for index in range(second_count)]
    _seed_library(root, {"First": first_samples, "Second": second_samples})
    voice_ids = [f"voice-{index}" for index in range(second_voice_reference_count)]
    (root / "voice_references.json").write_text(
        json.dumps(
            {
                "names": {},
                "references": {
                    voice_id: {"name": voice_id, "state": "active", "provenance": {}}
                    for voice_id in voice_ids
                },
            }
        )
    )
    store = SpeakerIdentityStore(root)
    first = store.create_person(
        "First", [{"source": "known_speakers", "member_id": "First"}]
    )
    second_members = []
    if second_samples:
        second_members.append({"source": "known_speakers", "member_id": "Second"})
    second_members.extend(
        {"source": "voice_references", "member_id": voice_id} for voice_id in voice_ids
    )
    second = store.create_person("Second", second_members)
    return store, first, second, first_samples, second_samples


def _pause_first_call(monkeypatch, name: str, original):
    entered = threading.Event()
    release = threading.Event()

    def paused(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            if not release.wait(5):
                raise TimeoutError("paused source transaction timed out")
        return original(*args, **kwargs)

    monkeypatch.setattr(identities_module, name, paused)
    return entered, release


def _start_writer(root: Path, speakers: dict[str, list[str]]):
    started = threading.Event()
    acquired = threading.Event()
    failures = []

    def write():
        started.set()
        try:
            with _library_lock(root / "known_speakers.json"):
                acquired.set()
                _seed_library(root, speakers)
        except BaseException as exc:  # surfaced in the test thread
            failures.append(exc)

    thread = threading.Thread(target=write)
    thread.start()
    return thread, started, acquired, failures


def _start_operation(operation):
    result = []
    failures = []

    def run():
        try:
            result.append(operation())
        except BaseException as exc:  # surfaced in the test thread
            failures.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    return thread, result, failures


def test_bootstrap_holds_source_lock_through_metadata_publish(tmp_path, monkeypatch):
    _seed_library(tmp_path, {"A": ["sid_a"]})
    store = SpeakerIdentityStore(tmp_path)
    rows = [
        {
            "source": "known_speakers",
            "member_id": "A",
            "preferred_name": "A",
            "expected_evidence": fingerprint_member(tmp_path, "known_speakers", "A"),
        }
    ]
    entered, release = _pause_first_call(
        monkeypatch, "fingerprint_members", identities_module.fingerprint_members
    )
    operation, created, failures = _start_operation(lambda: store.ensure_members(rows))
    assert entered.wait(2)

    writer, started, acquired, writer_failures = _start_writer(
        tmp_path, {"A": ["sid_a", "sid_new"]}
    )
    assert started.wait(2)
    assert not acquired.wait(0.1)
    release.set()
    operation.join(2)
    writer.join(2)

    assert not operation.is_alive() and not writer.is_alive()
    assert failures == [] and writer_failures == []
    assert len(created[0]) == 1
    assert acquired.is_set()


def test_merge_holds_source_lock_through_publish(tmp_path, monkeypatch):
    _seed_library(tmp_path, {"A": ["sid_a"], "B": ["sid_b"]})
    store = SpeakerIdentityStore(tmp_path)
    p1 = store.create_person("A", [{"source": "known_speakers", "member_id": "A"}])
    p2 = store.create_person("B", [{"source": "known_speakers", "member_id": "B"}])
    preview = store.merge_preview(p1, p2)
    entered, release = _pause_first_call(
        monkeypatch, "fingerprint_member", identities_module.fingerprint_member
    )
    operation, merged, failures = _start_operation(
        lambda: store.merge_confirm(p1, p2, preview["preview_digest"], True)
    )
    assert entered.wait(2)

    writer, started, acquired, writer_failures = _start_writer(
        tmp_path, {"A": ["sid_a", "sid_new"], "B": ["sid_b"]}
    )
    assert started.wait(2)
    assert not acquired.wait(0.1)
    release.set()
    operation.join(2)
    writer.join(2)

    assert not operation.is_alive() and not writer.is_alive()
    assert failures == [] and writer_failures == []
    assert merged[0]["person_id"] == p1
    assert acquired.is_set()
    with pytest.raises(UndoInvalidatedError):
        store.undo_merge(p1, store.revision, confirmed=True)


def test_undo_holds_source_lock_through_evidence_check_and_publish(
    tmp_path, monkeypatch
):
    _seed_library(tmp_path, {"A": ["sid_a"], "B": ["sid_b"]})
    store = SpeakerIdentityStore(tmp_path)
    p1 = store.create_person("A", [{"source": "known_speakers", "member_id": "A"}])
    p2 = store.create_person("B", [{"source": "known_speakers", "member_id": "B"}])
    preview = store.merge_preview(p1, p2)
    store.merge_confirm(p1, p2, preview["preview_digest"], True)
    undo_revision = store.revision
    entered, release = _pause_first_call(
        monkeypatch, "fingerprint_members", identities_module.fingerprint_members
    )
    operation, restored, failures = _start_operation(
        lambda: store.undo_merge(p1, undo_revision, True)
    )
    assert entered.wait(2)

    writer, started, acquired, writer_failures = _start_writer(
        tmp_path, {"A": ["sid_a", "sid_new"], "B": ["sid_b"]}
    )
    assert started.wait(2)
    assert not acquired.wait(0.1)
    release.set()
    operation.join(2)
    writer.join(2)

    assert not operation.is_alive() and not writer.is_alive()
    assert failures == [] and writer_failures == []
    assert restored[0]["restored_person_1"]["person_id"] == p1
    assert acquired.is_set()


def test_merge_rejects_member_count_overflow(tmp_path):
    speakers = {
        **{f"A{index}": [f"sid_a{index}"] for index in range(50)},
        **{f"B{index}": [f"sid_b{index}"] for index in range(51)},
    }
    _seed_library(tmp_path, speakers)
    store = SpeakerIdentityStore(tmp_path)
    first = store.create_person(
        "First",
        [{"source": "known_speakers", "member_id": f"A{index}"} for index in range(50)],
    )
    second = store.create_person(
        "Second",
        [{"source": "known_speakers", "member_id": f"B{index}"} for index in range(51)],
    )

    with pytest.raises(PeopleError):
        store.merge_preview(first, second)
    assert store.get_person(first) is not None
    assert store.get_person(second) is not None


def test_merge_allows_exact_canonical_sample_limit_and_preserves_undo(tmp_path):
    first_count = MAX_SAMPLES_PER_PERSON // 2
    second_count = MAX_SAMPLES_PER_PERSON - first_count - 1
    store, first, second, _, _ = _sample_count_merge_case(
        tmp_path, first_count, second_count, second_voice_reference_count=1
    )
    known_path = tmp_path / "known_speakers.json"
    voice_path = tmp_path / "voice_references.json"
    known_before = known_path.read_bytes()
    voice_before = voice_path.read_bytes()

    preview = store.merge_preview(first, second)
    merged = store.merge_confirm(first, second, preview["preview_digest"], True)

    assert merged["person_id"] == first
    assert len(merged["members"]) == 3
    assert store.get_person(second) is None
    undo_revision = store.revision
    restored = store.undo_merge(first, undo_revision, confirmed=True)
    assert restored["restored_person_2"]["person_id"] == second
    assert known_path.read_bytes() == known_before
    assert voice_path.read_bytes() == voice_before


def test_merge_preview_refuses_combined_samples_over_limit(tmp_path):
    store, first, second, _, _ = _sample_count_merge_case(
        tmp_path, MAX_SAMPLES_PER_PERSON // 2 + 1, MAX_SAMPLES_PER_PERSON // 2
    )
    known_path = tmp_path / "known_speakers.json"
    known_before = known_path.read_bytes()

    with pytest.raises(
        PeopleError,
        match=(
            f"{MAX_SAMPLES_PER_PERSON + 1} existing voice samples combined; "
            f"a person can have at most {MAX_SAMPLES_PER_PERSON}"
        ),
    ):
        store.merge_preview(first, second)

    assert store.get_person(first) is not None
    assert store.get_person(second) is not None
    assert store.catalog()["undo"]["available"] is False
    assert known_path.read_bytes() == known_before


def test_merge_confirmation_rechecks_sample_limit_after_preview(tmp_path):
    store, first, second, first_samples, second_samples = _sample_count_merge_case(
        tmp_path, MAX_SAMPLES_PER_PERSON // 2, MAX_SAMPLES_PER_PERSON // 2
    )
    preview = store.merge_preview(first, second)
    _seed_library(
        tmp_path,
        {"First": [*first_samples, "first-new"], "Second": second_samples},
    )

    with pytest.raises(PeopleError, match="existing voice samples combined"):
        store.merge_confirm(first, second, preview["preview_digest"], True)

    assert store.get_person(first) is not None
    assert store.get_person(second) is not None
    assert store.catalog()["undo"]["available"] is False


def test_stale_merge_preview_is_rejected_when_sample_evidence_changes(tmp_path):
    store, first, second, first_samples, second_samples = _sample_count_merge_case(
        tmp_path, MAX_SAMPLES_PER_PERSON // 2 - 1, MAX_SAMPLES_PER_PERSON // 2
    )
    preview = store.merge_preview(first, second)
    _seed_library(
        tmp_path,
        {"First": [*first_samples, "first-new"], "Second": second_samples},
    )

    with pytest.raises(StalePreviewError, match="merge preview is stale"):
        store.merge_confirm(first, second, preview["preview_digest"], True)

    assert store.get_person(first) is not None
    assert store.get_person(second) is not None
    assert store.catalog()["undo"]["available"] is False


def test_preexisting_over_limit_profile_remains_readable(tmp_path):
    _, first, _, _, _ = _sample_count_merge_case(
        tmp_path, MAX_SAMPLES_PER_PERSON + 1, 0
    )

    reopened = SpeakerIdentityStore(tmp_path)
    person = reopened.get_person(first)

    assert person is not None
    assert len(person.members[0].source_evidence["sample_ids"]) == (
        MAX_SAMPLES_PER_PERSON + 1
    )


def test_alias_only_edit_hides_undo_after_reopen(tmp_path):
    store = SpeakerIdentityStore(tmp_path)
    first = store.create_person("First")
    second = store.create_person("Second")
    preview = store.merge_preview(first, second)
    store.merge_confirm(first, second, preview["preview_digest"], True)
    undo_revision = store.revision
    assert store.catalog()["undo"]["available"] is True

    store.edit_person(first, aliases=["Edited alias"])
    assert store.catalog()["undo"]["available"] is False
    reopened = SpeakerIdentityStore(tmp_path)
    assert reopened.catalog()["undo"]["available"] is False
    with pytest.raises(UndoInvalidatedError):
        reopened.undo_merge(first, undo_revision, confirmed=True)
