"""Synthetic-only Stage A identity, qualification and durable migration tests."""

from __future__ import annotations

import base64
import copy
import json
import threading
from dataclasses import asdict, replace
from pathlib import Path

import numpy as np
import pytest

from scarecrow.recording_document_projection import project_recording_document
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.recording_voice_assignments import corrected_origins
from scarecrow.speaker_library import (
    EMBEDDING_MODEL_ID,
    AmbiguousNameError,
    CompatibilityTuple,
    SampleMeta,
    SpeakerLibrary,
    migrate_library,
    rollback_library,
)
from scarecrow.speaker_library.identities import COMPATIBILITY_FIELDS
from scarecrow.speaker_library.migration import digest
from scarecrow.speaker_library.persistence import LibraryUnavailableError


def vector(seed: int = 0) -> np.ndarray:
    return np.random.default_rng(seed).standard_normal(256)


def meta(session: str = "synthetic") -> SampleMeta:
    return SampleMeta(session, "2026-10-02", 12.0, None, EMBEDDING_MODEL_ID)


def compatibility() -> CompatibilityTuple:
    return CompatibilityTuple(
        EMBEDDING_MODEL_ID,
        "synthetic-checkpoint",
        256,
        "synthetic-L2",
        "exact_excerpt",
        "synthetic-preprocess",
        "synthetic-scoring",
        "synthetic-calibration",
    )


def seed(path: Path) -> bytes:
    lib = SpeakerLibrary.load(path)
    assert lib.admit("Alice", vector(), meta()).ok
    assert lib.admit("Bob", vector(1), meta()).ok
    lib.set_thresholds(0.89, 0.72)
    lib.save()
    # Pin lexical numerical evidence, including signed zero and unusual exponent.
    data = json.loads(path.read_bytes())
    data["speakers"]["Alice"][0]["embedding"][0] = -0.0
    raw = json.dumps(data, separators=(",", ":")).encode().replace(b"-0.0", b"-0.00e+0")
    path.write_bytes(raw)
    return raw


def migrated(tmp_path: Path):
    path = tmp_path / "known_speakers.json"
    raw = seed(path)
    receipt = migrate_library(path)
    return path, raw, receipt, SpeakerLibrary.load(path)


def test_migration_restart_exact_numerical_bytes_and_raw_evidence(tmp_path):
    path, raw, receipt, lib = migrated(tmp_path)
    assert receipt.backup_path.read_bytes() == raw
    assert receipt.source_sha256 == digest(raw)
    assert receipt.published_sha256 == digest(path.read_bytes())
    assert lib.schema_version == 2 and lib.available
    source = json.loads(raw)
    data = json.loads(path.read_bytes())
    assert base64.b64decode(data["migration"]["source_bytes_base64"]) == raw
    for name, samples in source["speakers"].items():
        key = lib.resolve_identity(name)
        assert lib._speakers[key] == samples
        assert np.asarray(lib._speakers[key][0]["embedding"]).tobytes() == (
            np.asarray(samples[0]["embedding"]).tobytes()
        )
        for ref in lib._references.values():
            if ref["identity_id"] == key:
                assert ref["raw_evidence"] == samples[0]
                assert ref["status"] == "legacy_ineligible"
                assert ref["thresholds"] is None
                assert ref["compatibility"]["checkpoint_revision"] is None
                assert ref["config_binding"] is None and ref["provenance"] is None
    before = path.read_bytes()
    assert migrate_library(path) == receipt
    lib.save()
    lib.commit(lambda _: None)
    assert path.read_bytes() == before
    assert lib.match(vector()) == []  # No unbound centroid threshold inheritance.
    assert (
        lib.match_references(
            vector(),
            compatibility(),
            config_binding={"synthetic-pipeline": "revision-1"},
        )
        == []
    )


def test_stable_rename_history_and_unique_or_ambiguous_resolution(tmp_path):
    path, _, _, lib = migrated(tmp_path)
    key = lib.resolve_identity("Alice")
    references = copy.deepcopy(lib._references)
    lib.commit(lambda fresh: fresh.rename_identity(key, "Alicia"))
    lib = SpeakerLibrary.load(path)
    assert lib.resolve_identity("Alicia") == key
    assert lib._references == references
    assert lib._identities[key]["name_history"] == ["Alice", "Alicia"]
    with pytest.raises(KeyError):
        lib.resolve_identity("Alice")
    second = lib.create_identity("Alicia", "#123456")
    assert lib.resolve_identity(second) == second
    with pytest.raises(AmbiguousNameError):
        lib.resolve_identity("Alicia")
    with pytest.raises(AmbiguousNameError):
        lib.admit("Alicia", vector(2), meta("other"))
    lib.save()
    assert SpeakerLibrary.load(path)._identities[second]["color"] == "#123456"


def test_frozen_identity_evidence_history_and_compatibility(tmp_path):
    _, _, _, lib = migrated(tmp_path)
    key = lib.resolve_identity("Alice")
    rid = next(r for r, ref in lib._references.items() if ref["identity_id"] == key)
    detached = lib.reference(rid)
    detached["sample_id"] = "changed"
    assert lib.reference(rid)["sample_id"] != "changed"
    with pytest.raises(ValueError, match="centroid"):
        lib.bind_reference(
            rid,
            compatibility(),
            config_binding={"x": 1},
            provenance={"x": 1},
            status="qualified",
            thresholds=(0.8, 0.6),
        )
    lib.bind_reference(
        rid,
        replace(compatibility(), extraction_kind="legacy_centroid"),
        config_binding={"pipeline": "explicit-synthetic"},
        provenance={"session": "synthetic"},
    )
    lib.save()
    with pytest.raises(ValueError, match="immutable"):
        lib.bind_reference(
            rid,
            replace(compatibility(), extraction_kind="legacy_centroid"),
            config_binding={"pipeline": "changed"},
            provenance={},
        )
    lib._identities[key]["name_history"] = ["fabricated", "Alice"]
    with pytest.raises(ValueError, match="append-only"):
        lib.save()


def test_exact_eight_fields_and_matching_requires_qualified_tuple_and_config(tmp_path):
    _, _, _, lib = migrated(tmp_path)
    compat = compatibility()
    assert compat.extraction_kind == "exact_excerpt"
    assert tuple(asdict(compat)) == COMPATIBILITY_FIELDS
    cfg, prov = {"synthetic-pipeline": "revision-1"}, {"synthetic-span": [0, 12]}
    key = lib.resolve_identity("Alice")
    v = vector(2)
    pending = lib.add_reference(
        key,
        v,
        meta("pending"),
        compatibility=compat,
        config_binding=cfg,
        provenance=prov,
    )
    assert lib.reference(pending)["status"] == "pending"
    assert lib.match_references(v, compat, config_binding=cfg) == []
    rid = lib.add_reference(
        key,
        v,
        meta("qualified"),
        compatibility=compat,
        config_binding=cfg,
        provenance=prov,
        status="qualified",
        thresholds=(0.8, 0.6),
    )
    lib.save()
    result = lib.match_references(v, compat, config_binding=cfg)
    assert len(result) == 1 and result[0].reference_id == rid
    assert result[0].identity_id == key and result[0].tier == "high"
    assert lib.match(v) == []
    for field in COMPATIBILITY_FIELDS:
        changed = 128 if field == "dimension" else "incompatible"
        assert (
            lib.match_references(
                v, replace(compat, **{field: changed}), config_binding=cfg
            )
            == []
        )
        assert (
            lib.match_references(
                v, replace(compat, **{field: None}), config_binding=cfg
            )
            == []
        )
    assert lib.match_references(v, compat, config_binding={"different": 1}) == []
    assert lib.match_references(v, compat, config_binding={}) == []
    assert lib.match_references(np.zeros(256), compat, config_binding=cfg) == []
    assert lib.match_references(np.ones(128), compat, config_binding=cfg) == []
    with pytest.raises(ValueError, match="immutable"):
        lib._references[rid]["compatibility"]["checkpoint_revision"] = "changed"
        lib.save()


def test_qualified_schema2_matches_project_through_enabled_people(tmp_path):
    from scarecrow.speaker_identities import SpeakerIdentityStore

    _, _, _, lib = migrated(tmp_path)
    alice_id = lib.resolve_identity("Alice")
    bob_id = lib.resolve_identity("Bob")
    compat = compatibility()
    cfg = {"synthetic-pipeline": "revision-1"}
    query = vector(71)
    q = query / np.linalg.norm(query)
    other = vector(72)
    other = other - np.dot(other, q) * q
    other /= np.linalg.norm(other)
    bob_vector = 0.9 * q + np.sqrt(1 - 0.9**2) * other
    alice_ref = lib.add_reference(
        alice_id,
        q,
        meta("grouped-alice"),
        compatibility=compat,
        config_binding=cfg,
        provenance={"source": "alice"},
        status="qualified",
        thresholds=(0.8, 0.6),
    )
    lib.add_reference(
        bob_id,
        bob_vector,
        meta("grouped-bob"),
        compatibility=compat,
        config_binding=cfg,
        provenance={"source": "bob"},
        status="qualified",
        thresholds=(0.8, 0.6),
    )
    lib.save()

    people = SpeakerIdentityStore(tmp_path)
    person_id = people.create_person(
        preferred_name="Alice Smith",
        aliases=["Ally"],
        members=[
            {"source": "known_speakers", "member_id": alice_id},
            {"source": "known_speakers", "member_id": bob_id},
        ],
    )

    [match] = lib.match_references(q, compat, config_binding=cfg)
    assert (match.person_id, match.member_id, match.name, match.reference_id) == (
        person_id,
        alice_id,
        "Alice Smith",
        alice_ref,
    )
    assert match.tier == "high"

    people.edit_person(
        person_id,
        suggestions_enabled=False,
        expected_revision=people.catalog()["revision"],
    )
    assert lib.match_references(q, compat, config_binding=cfg) == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"provenance": {}},
        {"config_binding": {}},
        {"thresholds": None},
        {"compatibility": replace(compatibility(), checkpoint_revision=None)},
        {"compatibility": replace(compatibility(), extraction_kind="legacy_centroid")},
        {"compatibility": replace(compatibility(), extraction_kind="excerpt")},
    ],
)
def test_rejected_qualification_never_mutates_library(tmp_path, kwargs):
    _, _, _, lib = migrated(tmp_path)
    before = copy.deepcopy((lib._speakers, lib._references))
    options = dict(
        compatibility=compatibility(),
        config_binding={"x": 1},
        provenance={"x": 1},
        status="qualified",
        thresholds=(0.8, 0.6),
    )
    options.update(kwargs)
    with pytest.raises(ValueError):
        lib.add_reference("Alice", vector(2), meta("rejected"), **options)
    assert (lib._speakers, lib._references) == before


@pytest.mark.parametrize(
    "raw",
    [
        b'{"version":99,"speakers":{}}',
        b'{"version":2}',
        b"{",
        b'{"version":1,"version":2}',
        b"null",
    ],
)
def test_unsupported_corrupt_bytes_remain_read_only(tmp_path, raw):
    path = tmp_path / "known_speakers.json"
    path.write_bytes(raw)
    lib = SpeakerLibrary.load(path)
    assert not lib.available
    for operation in (
        lib.save,
        lambda: lib.commit(lambda _: pytest.fail("operation must not run")),
        lambda: migrate_library(path),
    ):
        with pytest.raises(LibraryUnavailableError):
            operation()
        assert path.read_bytes() == raw
    assert not list(tmp_path.glob("*.backup"))


def test_v2_corrupt_links_and_binding_preserved(tmp_path):
    path, _, _, _ = migrated(tmp_path)
    data = json.loads(path.read_bytes())
    ref = next(iter(data["references"].values()))
    for field, value in (
        ("identity_id", "missing"),
        ("raw_evidence", {}),
        ("status", "qualified"),
        ("compatibility", {}),
    ):
        changed = copy.deepcopy(data)
        changed["references"][ref["reference_id"]][field] = value
        raw = json.dumps(changed).encode()
        path.write_bytes(raw)
        assert not SpeakerLibrary.load(path).available
        with pytest.raises(LibraryUnavailableError):
            migrate_library(path)
        assert path.read_bytes() == raw


def test_cooperating_concurrent_migration_commit_preserves_confirmations(tmp_path):
    path = tmp_path / "known_speakers.json"
    seed(path)
    stale = SpeakerLibrary.load(path)
    barrier = threading.Barrier(3)
    errors = []

    def run(op):
        try:
            barrier.wait(timeout=5)
            op()
        except BaseException as exc:
            errors.append(exc)

    operations = [
        lambda: migrate_library(path),
        lambda: migrate_library(path),
        lambda: stale.commit(
            lambda fresh: fresh.admit("Carol", vector(2), meta("confirmation"))
        ),
    ]
    threads = [threading.Thread(target=run, args=(op,)) for op in operations]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()
    assert not errors
    lib = SpeakerLibrary.load(path)
    key = lib.resolve_identity("Carol")
    assert len(lib._speakers[key]) == 1
    assert stale.commit(
        lambda fresh: fresh.admit("Dave", vector(3), meta("later-confirmation"))
    ).ok
    assert stale.schema_version == 2
    assert SpeakerLibrary.load(path).resolve_identity("Dave")


@pytest.mark.parametrize("stage", ["before_publication", "after_publication"])
def test_crash_publication_restart_retains_recoverable_prior_bytes(tmp_path, stage):
    path = tmp_path / "known_speakers.json"
    original = seed(path)

    def crash(point):
        if point == stage:
            raise RuntimeError("synthetic crash")

    with pytest.raises(RuntimeError):
        migrate_library(path, publication_hook=crash)
    lib = SpeakerLibrary.load(path)
    assert lib.available and lib.schema_version == (
        1 if stage.startswith("before") else 2
    )
    backups = list(tmp_path.glob("*.backup"))
    assert len(backups) == 1 and backups[0].read_bytes() == original
    receipt = migrate_library(path)
    assert receipt.backup_path == backups[0]
    assert SpeakerLibrary.load(path).schema_version == 2
    rollback_library(path, receipt.backup_path)
    assert path.read_bytes() == original
    assert SpeakerLibrary.load(path).schema_version == 1


def test_rollback_later_confirmation_guard_and_both_schema_restoration(tmp_path):
    path, original, receipt, lib = migrated(tmp_path)
    lib.commit(lambda fresh: fresh.admit("Carol", vector(2), meta("later")))
    current = path.read_bytes()
    with pytest.raises(ValueError, match="later confirmations"):
        rollback_library(path, receipt.backup_path)
    with pytest.raises(ValueError, match="later confirmations"):
        rollback_library(
            path, receipt.backup_path, expected_current_sha256=digest(current)
        )
    with pytest.raises(ValueError, match="hash guard"):
        rollback_library(
            path,
            receipt.backup_path,
            expected_current_sha256="wrong",
            allow_later_confirmations=True,
        )
    assert path.read_bytes() == current
    recovery = rollback_library(
        path,
        receipt.backup_path,
        expected_current_sha256=digest(current),
        allow_later_confirmations=True,
    )
    assert recovery.read_bytes() == current and path.read_bytes() == original
    rollback_library(
        path,
        recovery,
        expected_current_sha256=digest(original),
        allow_later_confirmations=True,
    )
    assert path.read_bytes() == current
    assert SpeakerLibrary.load(path).resolve_identity("Carol")


def test_backup_corruption_refuses_restoration(tmp_path):
    path, _, receipt, _ = migrated(tmp_path)
    current = path.read_bytes()
    receipt.backup_path.write_bytes(b"corrupt")
    with pytest.raises(LibraryUnavailableError):
        rollback_library(path, receipt.backup_path)
    assert path.read_bytes() == current
    with pytest.raises(ValueError, match="collision"):
        migrate_library(path)
    assert path.read_bytes() == current


def test_stale_v1_writer_and_v2_save_cannot_erase_confirmations(tmp_path):
    path = tmp_path / "known_speakers.json"
    seed(path)
    v1 = SpeakerLibrary.load(path)
    migrate_library(path)
    with pytest.raises(LibraryUnavailableError):
        v1.save()
    stale = SpeakerLibrary.load(path)
    current = SpeakerLibrary.load(path)
    assert current.commit(lambda fresh: fresh.admit("Carol", vector(2), meta())).ok
    before = path.read_bytes()
    stale.rename_identity("Alice", "stale rename")
    with pytest.raises(LibraryUnavailableError, match="stale"):
        stale.save()
    assert path.read_bytes() == before


def test_rebuild_v2_refuses_before_scanning(tmp_path, monkeypatch):
    from scarecrow.speaker_bootstrap import calibration_collect
    from scarecrow.speaker_bootstrap.cmd_rebuild import _cmd_rebuild

    path, _, _, _ = migrated(tmp_path)
    before = path.read_bytes()
    monkeypatch.setattr(
        calibration_collect,
        "collect_labeled_embeddings",
        lambda _: pytest.fail("v2 must not scan before Stage B"),
    )
    assert _cmd_rebuild(["--recordings-dir", str(tmp_path)]) == 1
    assert _cmd_rebuild(["--recordings-dir", str(tmp_path), "--dry-run"]) == 1
    assert path.read_bytes() == before


@pytest.mark.parametrize("stage", ["before_publication", "after_publication"])
def test_actual_process_exit_recovers_migration_and_rollback(tmp_path, stage):
    """Abrupt exits bypass finally blocks, exercising disk-only restart recovery."""
    import subprocess
    import sys

    path = tmp_path / "known_speakers.json"
    original = seed(path)
    program = """
import os, sys
from pathlib import Path
from scarecrow.speaker_library import migrate_library, rollback_library
path, stage, operation = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
def crash(point):
    if point == stage:
        os._exit(73)
if operation == "migrate":
    migrate_library(path, publication_hook=crash)
else:
    backups = [p for p in path.parent.glob("*.backup")
               if b'"version":1' in p.read_bytes()]
    rollback_library(path, backups[0], publication_hook=crash)
"""
    args = [sys.executable, "-c", program, str(path), stage]
    run = subprocess.run([*args, "migrate"], capture_output=True, timeout=15)
    assert run.returncode == 73, run.stderr.decode()
    receipt = migrate_library(path)
    assert receipt.backup_path.read_bytes() == original
    run = subprocess.run([*args, "rollback"], capture_output=True, timeout=15)
    assert run.returncode == 73, run.stderr.decode()
    lib = SpeakerLibrary.load(path)
    assert lib.available
    if stage == "before_publication":
        assert lib.schema_version == 2
        rollback_library(path, receipt.backup_path)
    assert path.read_bytes() == original


def test_reference_eviction_pruning_and_rename_reconfirmation(tmp_path):
    path, raw, _, lib = migrated(tmp_path)
    samples = json.loads(raw)["speakers"]["Alice"]
    key = lib.resolve_identity("Alice")
    assert lib.rename_identity(key, "Renamed") == key
    result = lib.admit("Renamed", np.array(samples[0]["embedding"]), meta())
    assert result.reason == "duplicate" and len(lib._speakers[key]) == 1
    from scarecrow.speaker_library.primitives import MAX_SAMPLES_PER_PERSON

    for n in range(2, MAX_SAMPLES_PER_PERSON + 3):
        assert lib.admit(key, vector(n), meta(str(n))).ok
    assert len(lib._speakers[key]) == MAX_SAMPLES_PER_PERSON
    lib.save()
    sample_id = lib._speakers[key][0]["sample_id"]
    assert lib.commit(lambda fresh: fresh.evict(key, sample_id))
    assert len(lib._speakers[key]) == MAX_SAMPLES_PER_PERSON - 1
    assert lib.commit(lambda fresh: fresh.prune(key)) == MAX_SAMPLES_PER_PERSON - 1
    assert lib.resolve_identity("Renamed") == key  # Identity outlives its references.
    final = SpeakerLibrary.load(path)
    assert final._speakers[key] == []
    assert all(r["identity_id"] != key for r in final._references.values())


def test_cli_v2_unique_names_ids_and_ambiguity(tmp_path, capsys):
    from scarecrow.speaker_bootstrap.cmd_library import _cmd_list, _cmd_prune, _cmd_show

    path, _, _, lib = migrated(tmp_path)
    directory = ["--recordings-dir", str(tmp_path)]
    assert _cmd_show(["Alice", *directory]) == 0
    assert _cmd_list(directory) == 0
    key = lib.resolve_identity("Bob")
    lib.rename_identity(key, "Alice")
    lib.save()
    before = path.read_bytes()
    assert _cmd_show(["Alice", *directory]) == 1
    assert _cmd_prune(["Alice", "--yes", *directory]) == 1
    assert "Ambiguous name" in capsys.readouterr().err
    assert path.read_bytes() == before
    assert _cmd_show([key, *directory]) == 0
    assert _cmd_prune([key, "--yes", *directory]) == 0
    assert SpeakerLibrary.load(path)._speakers[key] == []


def test_direct_save_flock_contends_with_migration(tmp_path):
    """A modern direct v1 save cannot publish while migration holds the flock."""
    path = tmp_path / "known_speakers.json"
    seed(path)
    writer = SpeakerLibrary.load(path)
    assert writer.admit("Carol", vector(2), meta("direct-save")).ok
    locked = threading.Event()
    release = threading.Event()
    started = threading.Event()
    errors = []

    def hook(point):
        if point == "before_publication":
            locked.set()
            assert release.wait(timeout=5)

    def migration():
        try:
            migrate_library(path, publication_hook=hook)
        except BaseException as exc:
            errors.append(exc)

    def save():
        try:
            started.set()
            writer.save()
        except BaseException as exc:
            errors.append(exc)

    first = threading.Thread(target=migration)
    second = threading.Thread(target=save)
    first.start()
    assert locked.wait(timeout=5)
    second.start()
    assert started.wait(timeout=5)
    release.set()
    first.join(timeout=10)
    second.join(timeout=10)
    assert not first.is_alive() and not second.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], LibraryUnavailableError)
    # The refused direct write can explicitly replay its confirmation via commit.
    assert writer.commit(
        lambda fresh: fresh.admit("Carol", vector(2), meta("direct-save"))
    ).ok
    assert SpeakerLibrary.load(path).resolve_identity("Carol")


def test_legacy_route_and_signed_zero_evidence_cannot_be_rewritten(tmp_path):
    path, _, _, lib = migrated(tmp_path)
    key = lib.resolve_identity("Alice")
    rid = next(r for r, ref in lib._references.items() if ref["identity_id"] == key)
    before = path.read_bytes()
    lib._references[rid].update(
        compatibility=asdict(compatibility()),
        config_binding={"x": 1},
        provenance={"x": 1},
        status="qualified",
        thresholds=[0.8, 0.6],
    )
    with pytest.raises(ValueError, match="immutable"):
        lib.save()
    assert path.read_bytes() == before
    lib = SpeakerLibrary.load(path)
    lib._speakers[key][0]["embedding"][0] = 0.0
    lib._references[rid]["raw_evidence"]["embedding"][0] = 0.0
    with pytest.raises(ValueError, match="numerical evidence"):
        lib.save()
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "session_name, excluded", [("recording", True), ("other-recording", False)]
)
def test_canonical_correction_quarantines_raw_reference_without_mutation(
    tmp_path, session_name, excluded
):
    path, _, _, lib = migrated(tmp_path)
    session = tmp_path / "recording"
    session.mkdir()
    event = {
        "type": "transcript",
        "text": "synthetic",
        "speaker": "Alice",
        "run_id": "run-A",
        "segment_id": "1",
        "source": "sys",
        "cluster_label": "SPEAKER_00",
        "membership_proven": True,
    }
    transcript = (json.dumps(event) + "\n").encode()
    (session / "transcript.jsonl").write_bytes(transcript)
    store = RecordingDocumentStore(tmp_path)
    doc = store.load_document("recording")
    compat, cfg = compatibility(), {"synthetic-pipeline": "revision-1"}
    v = vector(2)
    rid = lib.add_reference(
        "Alice",
        v,
        meta(session_name),
        compatibility=compat,
        config_binding=cfg,
        provenance={"synthetic-span": [0, 12]},
        status="qualified",
        thresholds=(0.8, 0.6),
    )
    lib.save()
    before_bytes = path.read_bytes()
    before_state = copy.deepcopy((lib._identities, lib._references, lib._speakers))
    initial = corrected_origins(project_recording_document(doc))
    assert initial == []
    assert [
        m.reference_id
        for m in lib.match_references(
            v, compat, config_binding=cfg, corrected_origins=initial
        )
    ] == [rid]
    store.recording_voice_assign(
        "recording",
        run_id="run-A",
        segment_id="1",
        source="sys",
        cluster_label="SPEAKER_00",
        name="Corrected",
        remember=False,
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        mutation_id="synthetic-correction",
    )
    origins = corrected_origins(
        project_recording_document(
            RecordingDocumentStore(tmp_path).load_document("recording")
        )
    )
    assert len(origins) == 2
    assert {origin["entry_id"] for origin in origins} == {None, "line_0"}
    for origin in origins:
        assert origin["provenance"] == "human"
        assert (
            origin["recording_id"],
            origin["run_id"],
            origin["segment_id"],
            origin["source"],
            origin["cluster_label"],
            origin["source_sha256"],
        ) == ("recording", "run-A", "1", "sys", "SPEAKER_00", doc.source_sha256)
        assert [
            match.reference_id
            for match in lib.match_references(
                v, compat, config_binding=cfg, corrected_origins=[origin]
            )
        ] == ([] if excluded else [rid])
    anchored = next(origin for origin in origins if origin["entry_id"] == "line_0")
    assert anchored["confirm_whole_entry"] is True
    matches = lib.match_references(
        v, compat, config_binding=cfg, corrected_origins=origins
    )
    assert [m.reference_id for m in matches] == ([] if excluded else [rid])
    assert [
        m.reference_id for m in lib.match_references(v, compat, config_binding=cfg)
    ] == [rid]
    assert (lib._identities, lib._references, lib._speakers) == before_state
    lib.save()
    assert path.read_bytes() == before_bytes
    assert (session / "transcript.jsonl").read_bytes() == transcript
    restarted = SpeakerLibrary.load(path)
    assert restarted.reference(rid) == lib.reference(rid)
    assert (
        restarted.match_references(
            v, compat, config_binding=cfg, corrected_origins=origins
        )
        == matches
    )


@pytest.mark.parametrize("field", ["run_id", "segment_id", "source", "cluster_label"])
def test_exact_raw_origin_scope_filters_synthetic_candidate(tmp_path, field):
    _, _, _, lib = migrated(tmp_path)
    compat, cfg = compatibility(), {"synthetic-pipeline": "revision-1"}
    v = vector(2)
    rid = lib.add_reference(
        "Alice",
        v,
        meta("recording"),
        compatibility=compat,
        config_binding=cfg,
        provenance={"synthetic-span": [0, 12]},
        status="qualified",
        thresholds=(0.8, 0.6),
    )
    origin = {
        "recording_id": "recording",
        "run_id": "run-A",
        "segment_id": "1",
        "source": "sys",
        "cluster_label": "SPEAKER_00",
    }
    # In-memory candidate only: the frozen writer does not support scoped metadata.
    # Do not claim this synthetic evidence is a durable producer receipt.
    raw = lib._references[rid]["raw_evidence"]
    raw["meta"].update(origin)
    before = copy.deepcopy((lib._identities, lib._references, lib._speakers))
    assert (
        lib.match_references(v, compat, config_binding=cfg, corrected_origins=[origin])
        == []
    )
    assert (lib._identities, lib._references, lib._speakers) == before
    raw["meta"][field] = "other-scope"
    before = copy.deepcopy((lib._identities, lib._references, lib._speakers))
    assert [
        m.reference_id
        for m in lib.match_references(
            v, compat, config_binding=cfg, corrected_origins=[origin]
        )
    ] == [rid]
    assert (lib._identities, lib._references, lib._speakers) == before
