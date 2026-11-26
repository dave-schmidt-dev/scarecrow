"""Source-lock race tests for identity enrollment, merge, and undo."""

import json
import threading
from pathlib import Path

import pytest

import scarecrow.speaker_identities as identities_module
from scarecrow.speaker_identities import (
    PeopleError,
    SpeakerIdentityStore,
    UndoInvalidatedError,
    fingerprint_member,
)
from scarecrow.speaker_library.primitives import _library_lock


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
