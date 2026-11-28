"""Tests for SpeakerIdentityStore: transactions, merge, undo, continuity, and bounds."""

import json
from pathlib import Path

import pytest

from scarecrow.speaker_identities import (
    SCHEMA_VERSION,
    ContinuityStatus,
    IncompatibleMetadataError,
    MemberKeyEnrolledError,
    PeopleError,
    SpeakerIdentityStore,
    StalePreviewError,
    StaleRevisionError,
    UndoInvalidatedError,
    fingerprint_member,
)
from scarecrow.speaker_identity_model import check_member_continuity
from scarecrow.speaker_library import SampleMeta, SpeakerLibrary


def _seed_library(root: Path, speakers: dict[str, list[str]]) -> Path:
    """Seed synthetic known_speakers.json with dummy 256-dim embeddings."""
    lib_path = root / "known_speakers.json"
    data = {
        "version": 1,
        "embedding_model": "pyannote/wespeaker-voxceleb-resnet34-LM",
        "thresholds": {"T_high": 0.70, "T_low": 0.55},
        "speakers": {},
    }
    for name, sids in speakers.items():
        data["speakers"][name] = [
            {
                "sample_id": sid,
                "embedding": [1.0] + [0.0] * 255,
                "meta": {
                    "session": "s1",
                    "date": "2026-11-26",
                    "duration_s": 10.0,
                    "similarity_at_admission": None,
                    "embedding_model": "pyannote/wespeaker-voxceleb-resnet34-LM",
                },
            }
            for sid in sids
        ]
    lib_path.write_text(json.dumps(data, indent=2))
    return lib_path


def _seed_voice_references(root: Path, labels: dict[str, str]) -> Path:
    """Seed synthetic voice_references.json."""
    vr_path = root / "voice_references.json"
    data = {"names": {}, "references": {}}
    for label, name in labels.items():
        data["names"][label] = name
        data["references"][label] = {
            "name": name,
            "state": "active",
            "vector": [1.0] + [0.0] * 255,
            "provenance": {
                "artifact_sha256": "a" * 64,
                "source_digest": "b" * 64,
                "source_start_frame": 0,
                "frame_count": 1600,
                "sample_rate": 16000,
                "channels": 1,
                "overlap_policy": "no_overlap",
                "model_id": "m",
                "model_revision": "r1",
                "config_digest": "c1",
                "extraction_kind": "excerpt",
                "preprocessing_rev": "pre1",
                "scoring_rev": "cos1",
                "pcm_spec": "scarecrow.canonical_pcm.v1",
                "calibration_receipt": "receipt-1",
            },
        }
    vr_path.write_text(json.dumps(data, indent=2))
    return vr_path


def test_store_creation_and_file_mode(tmp_path):
    _seed_library(tmp_path, {"Alice": ["sid_1", "sid_2"]})
    store = SpeakerIdentityStore(tmp_path)
    assert store.revision == 0
    assert store.is_empty()

    pid = store.create_person(
        preferred_name="Alice Smith",
        members=[{"source": "known_speakers", "member_id": "Alice"}],
        aliases=["Ali"],
    )
    assert pid is not None
    assert store.revision == 1
    assert store.path.exists()
    assert (store.path.stat().st_mode & 0o777) == 0o600

    # Reload from disk
    store2 = SpeakerIdentityStore(tmp_path)
    assert store2.revision == 1
    p = store2.get_person(pid)
    assert p is not None
    assert p.preferred_name == "Alice Smith"
    assert p.aliases == ["Ali"]
    assert len(p.members) == 1
    assert p.members[0].source_evidence["sample_ids"] == ["sid_1", "sid_2"]


def test_missing_source_member_is_not_linked_to_an_empty_fingerprint(tmp_path):
    store = SpeakerIdentityStore(tmp_path)
    with pytest.raises(PeopleError):
        store.create_person(
            preferred_name="Not present",
            members=[{"source": "known_speakers", "member_id": "missing"}],
        )
    assert store.is_empty()
    assert not store.path.exists()


def test_ensure_members_checks_snapshot_and_is_idempotent(tmp_path):
    _seed_library(
        tmp_path,
        {"Alice": ["sample-1"], "Bob": ["sample-2"], "Carol": ["sample-3"]},
    )
    store = SpeakerIdentityStore(tmp_path)
    rows = [
        {
            "source": "known_speakers",
            "member_id": name,
            "preferred_name": name,
            "expected_evidence": fingerprint_member(tmp_path, "known_speakers", name),
        }
        for name in ("Alice", "Bob")
    ]
    created = store.ensure_members(rows)
    assert len(created) == 2
    assert len(store.list_people()) == 2
    assert store.ensure_members(rows) == []

    stale = [
        {
            "source": "known_speakers",
            "member_id": "Carol",
            "preferred_name": "Carol",
            "expected_evidence": {"sample_ids": ["old"], "sample_count": 1},
        }
    ]
    with pytest.raises(StaleRevisionError):
        store.ensure_members(stale)
    assert len(store.list_people()) == 2


def test_reads_reload_metadata_written_by_another_instance(tmp_path):
    first = SpeakerIdentityStore(tmp_path)
    second = SpeakerIdentityStore(tmp_path)
    first.create_person(preferred_name="One")
    second.create_person(preferred_name="Two")
    assert {person["preferred_name"] for person in first.list_people()} == {
        "One",
        "Two",
    }


def test_reading_an_empty_catalog_does_not_write_files(tmp_path):
    store = SpeakerIdentityStore(tmp_path)
    before = set(tmp_path.iterdir())
    assert store.catalog()["people"] == []
    assert store.list_people() == []
    assert set(tmp_path.iterdir()) == before


def test_capability_and_version_negotiation(tmp_path):
    store = SpeakerIdentityStore(tmp_path)
    store.create_person(preferred_name="Bob")

    # Corrupt version
    raw = json.loads(store.path.read_text())
    raw["version"] = 999
    store.path.write_text(json.dumps(raw))

    with pytest.raises(IncompatibleMetadataError):
        SpeakerIdentityStore(tmp_path)

    # Corrupt feature capability
    raw["version"] = SCHEMA_VERSION
    raw["feature_capability"] = "unknown_capability"
    store.path.write_text(json.dumps(raw))

    with pytest.raises(IncompatibleMetadataError):
        SpeakerIdentityStore(tmp_path)


def test_namespaced_source_keys_and_reject_key_reuse(tmp_path):
    _seed_library(tmp_path, {"Carol": ["sid_c1"]})
    _seed_voice_references(tmp_path, {"S1": "Carol Voice"})
    store = SpeakerIdentityStore(tmp_path)

    p1 = store.create_person(
        preferred_name="Carol One",
        members=[
            {"source": "known_speakers", "member_id": "Carol"},
            {"source": "voice_references", "member_id": "S1"},
        ],
    )
    assert p1 is not None

    # Attempt to enroll Carol in person 2 -> rejected
    with pytest.raises(MemberKeyEnrolledError):
        store.create_person(
            preferred_name="Carol Two",
            members=[{"source": "known_speakers", "member_id": "Carol"}],
        )

    # Attempt to enroll S1 in person 2 -> rejected
    with pytest.raises(MemberKeyEnrolledError):
        store.create_person(
            preferred_name="Carol Two",
            members=[{"source": "voice_references", "member_id": "S1"}],
        )


def test_create_person_rejects_duplicate_member_refs(tmp_path):
    _seed_library(tmp_path, {"Carol": ["sid_c1"]})
    store = SpeakerIdentityStore(tmp_path)
    member = {"source": "known_speakers", "member_id": "Carol"}

    with pytest.raises(PeopleError):
        store.create_person("Carol", [member, member])

    assert store.is_empty()
    assert not store.path.exists()


def test_evidence_continuity_and_same_name_replacement(tmp_path):
    _seed_library(tmp_path, {"Dan": ["sid_d1", "sid_d2"]})
    store = SpeakerIdentityStore(tmp_path)
    pid = store.create_person(
        preferred_name="Dan",
        members=[{"source": "known_speakers", "member_id": "Dan"}],
    )
    p = store.get_person(pid)
    assert check_member_continuity(p.members[0], tmp_path) == ContinuityStatus.VALID

    # Case 1: Library adds new sample -> continuity preserved (overlap exists)
    _seed_library(tmp_path, {"Dan": ["sid_d1", "sid_d2", "sid_d3"]})
    assert check_member_continuity(p.members[0], tmp_path) == ContinuityStatus.VALID

    # Case 2: Speaker disappears from library
    _seed_library(tmp_path, {})
    assert (
        check_member_continuity(p.members[0], tmp_path) == ContinuityStatus.DISAPPEARED
    )

    # A prune and rebuild with new samples is a different identity.
    _seed_library(tmp_path, {"Dan": ["sid_new_99"]})
    assert (
        check_member_continuity(p.members[0], tmp_path)
        == ContinuityStatus.EVIDENCE_CONFLICT
    )


def test_edit_preferred_name_becomes_searchable_alias(tmp_path):
    store = SpeakerIdentityStore(tmp_path)
    pid = store.create_person(preferred_name="Dr. Elizabeth Shaw", aliases=["Liz"])

    store.edit_person(pid, preferred_name="Elizabeth Shaw", aliases=["Liz", "Beth"])
    p = store.get_person(pid)
    assert p.preferred_name == "Elizabeth Shaw"
    # Old preferred name became alias
    assert "Dr. Elizabeth Shaw" in p.aliases
    assert "Liz" in p.aliases
    assert "Beth" in p.aliases

    # Search matches old preferred name through alias
    results = store.search_people("Dr. Elizabeth")
    assert len(results) == 1
    assert results[0]["person_id"] == pid


def test_unicode_normalized_search_and_ambiguous_identities(tmp_path):
    store = SpeakerIdentityStore(tmp_path)
    p1 = store.create_person(preferred_name="Renée", aliases=["Renee"])
    p2 = store.create_person(preferred_name="Renee", aliases=["Ren"])

    # Both match query with different accents/NFKC normalization
    results = store.search_people("renee")
    assert len(results) == 2
    # Distinct identities are surfaced without collapsing
    pids = {r["person_id"] for r in results}
    assert pids == {p1, p2}


def test_stale_revision_rejection(tmp_path):
    store = SpeakerIdentityStore(tmp_path)
    pid = store.create_person(preferred_name="Frank")
    rev = store.revision

    # Concurrently bump revision
    store.edit_person(pid, aliases=["Frankie"])
    assert store.revision > rev

    with pytest.raises(StaleRevisionError):
        store.edit_person(pid, preferred_name="Franklin", expected_revision=rev)


def test_merge_preview_confirm_and_byte_identical_underlying_stores(tmp_path):
    _seed_library(tmp_path, {"Grace": ["sid_g1"], "Grace_Work": ["sid_gw1"]})
    _seed_voice_references(tmp_path, {"S_Grace": "Grace Voice"})

    lib_path = tmp_path / "known_speakers.json"
    vr_path = tmp_path / "voice_references.json"
    lib_bytes_before = lib_path.read_bytes()
    vr_bytes_before = vr_path.read_bytes()

    store = SpeakerIdentityStore(tmp_path)
    p1 = store.create_person(
        preferred_name="Grace Hopper",
        members=[{"source": "known_speakers", "member_id": "Grace"}],
        aliases=["Amazing Grace"],
        suggestions_enabled=True,
    )
    p2 = store.create_person(
        preferred_name="Grace Work",
        members=[
            {"source": "known_speakers", "member_id": "Grace_Work"},
            {"source": "voice_references", "member_id": "S_Grace"},
        ],
        suggestions_enabled=False,  # Disabled member
    )

    preview = store.merge_preview(p1, p2)
    assert preview["merged"]["preferred_name"] == "Grace Hopper"
    assert "Grace Work" in preview["merged"]["aliases"]
    assert "Amazing Grace" in preview["merged"]["aliases"]
    assert preview["merged"]["suggestions_enabled"] is False  # Opt-out preserved!
    assert len(preview["merged"]["members"]) == 3

    # Stale preview check
    with pytest.raises(StalePreviewError):
        store.merge_confirm(p1, p2, preview_digest="stale_digest_123", confirmed=True)

    # Valid confirmation
    merged = store.merge_confirm(
        p1, p2, preview_digest=preview["preview_digest"], confirmed=True
    )
    assert merged["person_id"] == p1
    assert store.get_person(p2) is None
    p_merged = store.get_person(p1)
    assert len(p_merged.members) == 3
    assert p_merged.suggestions_enabled is False

    # Underlying library and voice_references files must remain byte-identical
    assert lib_path.read_bytes() == lib_bytes_before
    assert vr_path.read_bytes() == vr_bytes_before


def test_undo_merge_after_relaunch(tmp_path):
    _seed_library(tmp_path, {"Hank": ["sid_h1"], "Henry": ["sid_h2"]})
    store = SpeakerIdentityStore(tmp_path)
    p1 = store.create_person(
        preferred_name="Hank",
        members=[{"source": "known_speakers", "member_id": "Hank"}],
    )
    p2 = store.create_person(
        preferred_name="Henry",
        members=[{"source": "known_speakers", "member_id": "Henry"}],
        suggestions_enabled=False,
    )

    preview = store.merge_preview(p1, p2)
    store.merge_confirm(p1, p2, preview["preview_digest"], confirmed=True)
    undo_revision = store.revision

    # Simulate application restart: load fresh store instance from disk
    fresh_store = SpeakerIdentityStore(tmp_path)
    assert fresh_store.get_person(p2) is None

    # Undo merge
    restored = fresh_store.undo_merge(p1, undo_revision, confirmed=True)
    assert restored["restored_person_1"]["person_id"] == p1
    assert restored["restored_person_2"]["person_id"] == p2

    p1_restored = fresh_store.get_person(p1)
    p2_restored = fresh_store.get_person(p2)
    assert p1_restored.preferred_name == "Hank"
    assert p1_restored.suggestions_enabled is True
    assert p2_restored.preferred_name == "Henry"
    assert p2_restored.suggestions_enabled is False  # Exact former states returned!


def test_unrelated_people_edits_do_not_block_undo(tmp_path):
    _seed_library(tmp_path, {"A": ["sid_a"], "B": ["sid_b"]})
    store = SpeakerIdentityStore(tmp_path)
    p1 = store.create_person(
        preferred_name="A",
        members=[{"source": "known_speakers", "member_id": "A"}],
    )
    p2 = store.create_person(
        preferred_name="B",
        members=[{"source": "known_speakers", "member_id": "B"}],
    )
    other = store.create_person(preferred_name="Unrelated")

    preview = store.merge_preview(p1, p2)
    store.merge_confirm(p1, p2, preview["preview_digest"], confirmed=True)
    undo_revision = store.revision
    added = store.create_person(preferred_name="Added after merge")
    store.edit_person(other, aliases=["Changed elsewhere"])

    restored = store.undo_merge(p1, undo_revision, confirmed=True)
    assert restored["restored_person_1"]["person_id"] == p1
    assert restored["restored_person_2"]["person_id"] == p2
    assert store.get_person(added).preferred_name == "Added after merge"
    assert store.get_person(other).aliases == ["Changed elsewhere"]


def test_intervening_evidence_change_invalidates_undo(tmp_path):
    _seed_library(tmp_path, {"Ivy": ["sid_i1"], "Iris": ["sid_i2"]})
    store = SpeakerIdentityStore(tmp_path)
    p1 = store.create_person(
        preferred_name="Ivy", members=[{"source": "known_speakers", "member_id": "Ivy"}]
    )
    p2 = store.create_person(
        preferred_name="Iris",
        members=[{"source": "known_speakers", "member_id": "Iris"}],
    )

    preview = store.merge_preview(p1, p2)
    store.merge_confirm(p1, p2, preview["preview_digest"], confirmed=True)
    undo_revision = store.revision

    # Intervening evidence change: new sample admitted to Ivy in known_speakers.json
    _seed_library(tmp_path, {"Ivy": ["sid_i1", "sid_new_evidence"], "Iris": ["sid_i2"]})
    assert store.catalog()["undo"]["available"] is False

    with pytest.raises(UndoInvalidatedError):
        store.undo_merge(p1, undo_revision, confirmed=True)


def test_intervening_suggestions_toggle_invalidates_undo(tmp_path):
    _seed_library(tmp_path, {"Jack": ["sid_j1"], "John": ["sid_j2"]})
    store = SpeakerIdentityStore(tmp_path)
    p1 = store.create_person(preferred_name="Jack", suggestions_enabled=True)
    p2 = store.create_person(preferred_name="John", suggestions_enabled=False)

    preview = store.merge_preview(p1, p2)
    store.merge_confirm(p1, p2, preview["preview_digest"], confirmed=True)
    undo_revision = store.revision

    # Intervening edit: user toggles suggestions on merged person to True
    store.edit_person(p1, suggestions_enabled=True)
    assert store.catalog()["undo"]["available"] is False

    with pytest.raises(UndoInvalidatedError):
        store.undo_merge(p1, undo_revision, confirmed=True)


def test_intervening_alias_change_reports_why_undo_is_unavailable(tmp_path):
    _seed_library(tmp_path, {"Jack": ["sid_j1"], "John": ["sid_j2"]})
    store = SpeakerIdentityStore(tmp_path)
    p1 = store.create_person(
        preferred_name="Jack",
        aliases=["Jackie"],
        members=[{"source": "known_speakers", "member_id": "Jack"}],
    )
    p2 = store.create_person(
        preferred_name="John",
        members=[{"source": "known_speakers", "member_id": "John"}],
    )

    preview = store.merge_preview(p1, p2)
    store.merge_confirm(p1, p2, preview["preview_digest"], confirmed=True)
    undo_revision = store.revision

    # The cleaned alias is a real change to the merged identity.
    store.edit_person(p1, aliases=["Captain"])
    assert store.catalog()["undo"]["available"] is False

    with pytest.raises(UndoInvalidatedError, match="aliases changed since merge"):
        store.undo_merge(p1, undo_revision, confirmed=True)


def test_cr9_admission_to_grouped_profile(tmp_path):
    _seed_library(tmp_path, {"Kate": ["sid_k1"], "Kate_Alt": ["sid_k2"]})
    store = SpeakerIdentityStore(tmp_path)
    store.create_person(
        preferred_name="Katherine",
        members=[
            {"source": "known_speakers", "member_id": "Kate"},
            {"source": "known_speakers", "member_id": "Kate_Alt"},
        ],
    )

    lib = SpeakerLibrary.load(tmp_path / "known_speakers.json")
    meta = SampleMeta(
        session="s2",
        date="2026-11-26",
        duration_s=10.0,
        similarity_at_admission=None,
        embedding_model="pyannote/wespeaker-voxceleb-resnet34-LM",
    )
    import numpy as np

    emb = np.array([1.0] + [0.0] * 255, dtype=np.float64)

    # Ambiguous write to grouped profile without explicit_member_id -> refused
    res = lib.admit("Katherine", emb, meta)
    assert not res.ok
    assert res.reason == "ambiguous_grouped_member"

    # Explicit member write -> accepted
    res_explicit = lib.admit("Katherine", emb, meta, explicit_member_id="Kate")
    assert res_explicit.ok
    assert "Kate" in lib._speakers
    assert any(s["sample_id"] == res_explicit.sample_id for s in lib._speakers["Kate"])
