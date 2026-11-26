"""Synthetic checks for grouped speaker suggestions and source bindings."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

from scarecrow.live_speaker_roster_detection import _choose_member
from scarecrow.speaker_identities import SpeakerIdentityStore
from scarecrow.speaker_identity_projection import (
    load_identity_catalog,
    project_saved_names,
    project_speaker_matches,
)
from scarecrow.speaker_library import SpeakerLibrary
from scarecrow.speaker_review import _match_library
from tests._speaker_library_support import _meta, _vec


def _library(root: Path) -> SpeakerLibrary:
    path = root / "known_speakers.json"
    library = SpeakerLibrary.load(path)
    shared = _vec(23)
    for index, (name, vector) in enumerate(
        (
            ("Alice Home", shared),
            ("Alice Work", shared),
            ("Bob", _vec(42)),
            ("Carol", _vec(91)),
        )
    ):

        def admit(current, *, speaker=name, embedding=vector, ordinal=index):
            return current.admit(
                speaker, embedding, _meta(session=f"projection-{ordinal}")
            )

        result = library.commit(admit)
        assert result.ok
    library.save()
    return library


def _catalog(root: Path) -> SpeakerIdentityStore:
    store = SpeakerIdentityStore(root)
    store.create_person(
        preferred_name="Alice Smith",
        aliases=["Alice", "Ally"],
        members=[
            {"source": "known_speakers", "member_id": "Alice Home"},
            {"source": "known_speakers", "member_id": "Alice Work"},
        ],
    )
    store.create_person(
        preferred_name="Bob Jones",
        members=[{"source": "known_speakers", "member_id": "Bob"}],
        suggestions_enabled=False,
    )
    return store


def test_grouped_members_collapse_to_the_best_enabled_person_match(tmp_path):
    library = _library(tmp_path)
    store = _catalog(tmp_path)
    raw = library.match(_vec(23))

    projected = project_speaker_matches(raw, recordings_root=tmp_path)

    assert [candidate.name for candidate in projected] == ["Alice Smith", "Carol"]
    alice = projected[0]
    assert alice.score == 1.0
    assert alice.member_id in {"Alice Home", "Alice Work"}
    assert alice.person_id == store.search_people("ally")[0]["person_id"]
    assert all(candidate.name != "Bob Jones" for candidate in projected)


def test_saved_names_collapse_groups_and_keep_the_source_member(tmp_path):
    _library(tmp_path)
    store = _catalog(tmp_path)
    catalog = store.catalog()

    saved, ambiguous = project_saved_names(
        [("Alice Home", 1), ("Alice Work", 1), ("Bob", 1), ("Carol", 1)],
        recordings_root=tmp_path,
        catalog=catalog,
    )

    assert not ambiguous
    assert [(item["name"], item.get("member_id")) for item in saved] == [
        ("Alice Smith", "Alice Home"),
        ("Carol", "Carol"),
    ]


def test_roster_uses_original_member_binding_for_merged_identity(tmp_path):
    library = _library(tmp_path)
    _catalog(tmp_path)
    pool = [
        {"id": "home", "name": "Alice Home"},
        {"id": "work", "name": "Alice Work"},
        {"id": "bob", "name": "Bob Jones"},
    ]

    selected = _choose_member(pool, Counter(), _vec(23), library)

    assert selected in {"home", "work"}


def test_post_stop_review_uses_canonical_name_and_filters_opted_out_people(tmp_path):
    library = _library(tmp_path)
    store = _catalog(tmp_path)
    pairs = [(0, "SPEAKER_00"), (1, "SPEAKER_01")]
    embeddings = {(0, "SPEAKER_00"): _vec(23), (1, "SPEAKER_01"): _vec(42)}

    matches = _match_library(library, pairs, embeddings)

    assert matches[(0, "SPEAKER_00")][0] == "Alice Smith"
    assert matches[(1, "SPEAKER_01")] is None
    assert store.catalog()["revision"] > 0


def test_manual_name_projection_reports_duplicate_preferred_names(tmp_path):
    _library(tmp_path)
    store = _catalog(tmp_path)
    bob = store.search_people("Bob")[0]
    store.edit_person(
        bob["person_id"],
        preferred_name="Alice Smith",
        suggestions_enabled=True,
        expected_revision=store.catalog()["revision"],
    )
    saved, ambiguous = project_saved_names(
        [("Alice Home", 1), ("Bob", 1)], recordings_root=tmp_path
    )
    assert ambiguous
    assert len(saved) == 1


def test_commit_reuses_one_people_snapshot_for_batched_enrollment(
    tmp_path, monkeypatch
):
    library = _library(tmp_path)
    _catalog(tmp_path)
    calls = 0
    original_catalog = SpeakerIdentityStore.catalog

    def counted_catalog(store):
        nonlocal calls
        calls += 1
        return original_catalog(store)

    monkeypatch.setattr(SpeakerIdentityStore, "catalog", counted_catalog)

    def admit_batch(fresh):
        home = fresh.admit(
            "Ally",
            _vec(15),
            _meta(session="batched-home"),
            explicit_member_id="Alice Home",
        )
        work = fresh.admit(
            "Alice",
            _vec(36),
            _meta(session="batched-work"),
            explicit_member_id="Alice Work",
        )
        return home, work

    home, work = library.commit(admit_batch)

    assert calls == 1
    assert home.ok and work.ok
    assert len(library._speakers["Alice Home"]) == 2
    assert len(library._speakers["Alice Work"]) == 2


def test_projection_catalog_cache_invalidates_after_people_edit(tmp_path, monkeypatch):
    _library(tmp_path)
    store = _catalog(tmp_path)
    calls = 0
    original_catalog = SpeakerIdentityStore.catalog

    def counted_catalog(current):
        nonlocal calls
        calls += 1
        return original_catalog(current)

    monkeypatch.setattr(SpeakerIdentityStore, "catalog", counted_catalog)

    first = load_identity_catalog(tmp_path)
    assert load_identity_catalog(tmp_path) is first
    assert calls == 1

    alice = store.search_people("Alice")[0]
    store.edit_person(
        alice["person_id"],
        preferred_name="Ally Smith",
        expected_revision=first["revision"],
    )
    updated = load_identity_catalog(tmp_path)

    assert calls == 2
    assert updated["revision"] > first["revision"]
    assert (
        next(
            person
            for person in updated["people"]
            if person["person_id"] == alice["person_id"]
        )["preferred_name"]
        == "Ally Smith"
    )
