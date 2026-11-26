"""Pending-reference policy: persistence, single pending, frozen compatibility."""

from dataclasses import replace

import pytest

from scarecrow.diarizer.excerpt_embeddings import ExcerptEmbedding, ExcerptProvenance
from scarecrow.voice_reference_store import ReferenceError, VoiceReferenceStore

RECEIPT = "receipt-32.1-route-a"


def prov(**kw) -> ExcerptProvenance:
    base = dict(
        artifact_sha256="a" * 64,
        source_digest="b" * 64,
        source_start_frame=100,
        frame_count=1600,
        sample_rate=16000,
        channels=1,
        overlap_policy="no_overlap",
        model_id="m",
        model_revision="r1",
        config_digest="c1",
        extraction_kind="excerpt",
        preprocessing_rev="pre1",
        scoring_rev="cos1",
        pcm_spec="scarecrow.canonical_pcm.v1",
    )
    base.update(kw)
    return ExcerptProvenance(**base)


def emb(vec=(1.0, 0.0), **kw) -> ExcerptEmbedding:
    return ExcerptEmbedding(tuple(vec), prov(**kw))


@pytest.fixture
def store(tmp_path):
    return VoiceReferenceStore(tmp_path / "refs" / "store.json")


def test_names_persist_when_artifact_missing_and_admission_unavailable(store):
    result = store.remember(
        "S1", "Ada", remember_on=True, confirmed=True, embedding=None
    )
    assert (result.status, result.reason) == ("unavailable", "missing_artifact")
    assert result.name_persisted and not result.reference_created
    assert VoiceReferenceStore(store.path).names() == {"S1": "Ada"}
    assert store.pending_count() == 0


def test_remember_off_or_unconfirmed_persists_name_only(store):
    for on, ok in ((False, True), (True, False), (False, False)):
        r = store.remember("S1", "Ada", remember_on=on, confirmed=ok, embedding=emb())
        assert r.status == "names_only" and not r.reference_created
    assert store.pending_count() == 0 and store.names() == {"S1": "Ada"}


def test_at_most_one_pending_across_retry_and_reload(store):
    first = store.remember(
        "S1", "Ada", remember_on=True, confirmed=True, embedding=emb()
    )
    assert first.reference_created
    for _ in range(3):  # retries after failure/crash
        again = VoiceReferenceStore(store.path).remember(
            "S1", "Ada", remember_on=True, confirmed=True, embedding=emb()
        )
        assert again.status == "pending" and not again.reference_created
    assert VoiceReferenceStore(store.path).pending_count("S1") == 1
    with pytest.raises(ReferenceError):  # different artifact must not add a second
        store.remember(
            "S1",
            "Ada",
            remember_on=True,
            confirmed=True,
            embedding=emb(artifact_sha256="d" * 64),
        )
    assert store.pending_count() == 1


def test_pending_and_unqualified_never_match(store):
    store.remember("S1", "Ada", remember_on=True, confirmed=True, embedding=emb())
    query = emb(artifact_sha256="e" * 64, source_start_frame=5)
    assert store.suggest(query) == []  # pending
    assert store.matchable(replace(query.provenance, calibration_receipt=RECEIPT)) == {}
    store.activate("S1", prov(calibration_receipt=RECEIPT))
    assert store.suggest(query) == []  # active but query has no receipt


def test_activation_enables_exact_route_only(store):
    store.remember("S1", "Ada", remember_on=True, confirmed=True, embedding=emb())
    store.activate("S1", prov(calibration_receipt=RECEIPT))
    ok = ExcerptEmbedding(
        (1.0, 0.0), prov(artifact_sha256="e" * 64, calibration_receipt=RECEIPT)
    )
    assert store.suggest(ok)[0][0] == "S1"
    wrong_receipt = replace(ok.provenance, calibration_receipt="other")
    assert store.matchable(wrong_receipt) == {}
    for field, value in (
        ("extraction_kind", "centroid"),  # cross-kind
        ("model_revision", "r2"),
        ("config_digest", "c2"),
        ("preprocessing_rev", "pre2"),
        ("scoring_rev", "cos2"),
        ("sample_rate", 48000),
        ("overlap_policy", "overlap"),
    ):
        assert store.matchable(replace(ok.provenance, **{field: value})) == {}, field


def test_person_projection_groups_strongest_qualified_reference_and_honors_opt_out(
    tmp_path,
):
    from scarecrow.speaker_identities import SpeakerIdentityStore

    path = tmp_path / "voice_references.json"
    store = VoiceReferenceStore(path)
    store.remember("S1", "Old Alice", remember_on=True, confirmed=True, embedding=emb())
    store.remember(
        "S2",
        "Alice Work",
        remember_on=True,
        confirmed=True,
        embedding=emb((0.8, 0.6), artifact_sha256="d" * 64),
    )
    store.activate("S1", prov(calibration_receipt=RECEIPT))
    store.activate("S2", prov(calibration_receipt=RECEIPT, artifact_sha256="d" * 64))
    query = emb(
        artifact_sha256="e" * 64,
        calibration_receipt=RECEIPT,
    )
    people = SpeakerIdentityStore(tmp_path)
    person_id = people.create_person(
        preferred_name="Alice Smith",
        aliases=["Ally"],
        members=[
            {"source": "voice_references", "member_id": "S1"},
            {"source": "voice_references", "member_id": "S2"},
        ],
    )

    [match] = store.suggest_projected(query)
    assert (match.name, match.person_id, match.member_id) == (
        "Alice Smith",
        person_id,
        "S1",
    )
    assert store.suggest(query) == [("Alice Smith", 1.0)]
    assert len(store.matchable(query.provenance)) == 2  # qualification is unchanged

    people.edit_person(
        person_id,
        suggestions_enabled=False,
        expected_revision=people.catalog()["revision"],
    )
    assert store.suggest(query) == []
    assert len(store.matchable(query.provenance)) == 2


def test_identity_catalog_cache_invalidates_after_voice_reference_change(
    tmp_path, monkeypatch
):
    from scarecrow.speaker_identities import SpeakerIdentityStore
    from scarecrow.speaker_identity_projection import load_identity_catalog

    store = VoiceReferenceStore(tmp_path / "voice_references.json")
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

    store.record_name("S1", "Ada")
    refreshed = load_identity_catalog(tmp_path)
    assert calls == 2
    assert refreshed is not first


@pytest.mark.parametrize(
    "field,value",
    [
        ("source_start_frame", 101),
        ("frame_count", 1601),
        ("artifact_sha256", "f" * 64),
        ("source_digest", "f" * 64),
        ("overlap_policy", "overlap"),
        ("sample_rate", 48000),
        ("channels", 2),
        ("model_id", "other"),
        ("model_revision", "r2"),
        ("config_digest", "c2"),
        ("extraction_kind", "centroid"),
        ("preprocessing_rev", "pre2"),
        ("scoring_rev", "cos2"),
    ],
)
def test_any_frozen_mismatch_rejects_activation(store, field, value):
    store.remember("S1", "Ada", remember_on=True, confirmed=True, embedding=emb())
    with pytest.raises(ReferenceError) as err:
        store.activate("S1", prov(calibration_receipt=RECEIPT, **{field: value}))
    assert field in err.value.mismatches
    assert store.reference("S1")["state"] == "pending"


def test_missing_calibration_receipt_rejects_activation(store):
    store.remember("S1", "Ada", remember_on=True, confirmed=True, embedding=emb())
    with pytest.raises(ReferenceError) as err:
        store.activate("S1", prov())
    assert "calibration_receipt" in err.value.mismatches
    store.activate("S1", prov(calibration_receipt=RECEIPT))
    with pytest.raises(ReferenceError):  # no re-activation from a different receipt
        store.activate("S1", prov(calibration_receipt="other"))


def test_centroid_extraction_never_admitted(store):
    with pytest.raises(ReferenceError):
        store.remember(
            "S1",
            "Ada",
            remember_on=True,
            confirmed=True,
            embedding=emb(extraction_kind="centroid"),
        )
    assert store.pending_count() == 0 and store.names() == {"S1": "Ada"}


# -- Voices management ----------------------------------------------------
def _seeded(store):
    store.remember("S1", "Ada", remember_on=True, confirmed=True, embedding=emb())
    store.remember(
        "S2",
        "Bo",
        remember_on=True,
        confirmed=True,
        embedding=emb(artifact_sha256="d" * 64),
    )


def test_remember_default_on_explicit_off_persists(store):
    assert store.remember_on() is True
    store.set_remember_on(False)
    assert VoiceReferenceStore(store.path).remember_on() is False
    with pytest.raises(ReferenceError):
        store.set_remember_on("off")


def test_legacy_file_without_management_keys_loads(store):
    _seeded(store)
    raw = store.path.read_text()
    assert VoiceReferenceStore(store.path).pending_count() == 2 and raw


def test_removal_requires_confirmation_and_stops_suggestions_only(store):
    _seeded(store)
    store.activate("S1", prov(calibration_receipt=RECEIPT))
    query = emb(calibration_receipt=RECEIPT)
    assert [lbl for lbl, _ in store.suggest(query)] == ["S1"]
    with pytest.raises(ReferenceError):
        store.remove("S1", confirmed=False)
    assert store.suggest(query)
    store.remove("S1", confirmed=True)
    assert store.suggest(query) == []
    assert store.names()["S1"] == "Ada"
    assert store.removed()["S1"]["prior_state"] == "active"
    assert store.reference("S2") is not None


def test_reassign_rejects_occupied_target_and_missing_confirmation(store):
    _seeded(store)
    store.record_name("S3", "Cy")
    for kw, to in (({"confirmed": False}, "S3"), ({"confirmed": True}, "S2")):
        with pytest.raises(ReferenceError):
            store.reassign("S1", to, **kw)
    store.reassign("S1", "S3", confirmed=True)
    assert store.reference("S3")["name"] == "Cy" and store.reference("S1") is None


def test_concurrent_confirms_create_exactly_one_pending_reference(tmp_path):
    import threading

    path = tmp_path / "shared" / "store.json"
    stores = [
        VoiceReferenceStore(path) for _ in range(8)
    ]  # stale views, like processes
    results, barrier = [], threading.Barrier(len(stores))

    def confirm(s):
        barrier.wait()
        try:
            results.append(
                s.remember(
                    "S1", "Ada", remember_on=True, confirmed=True, embedding=emb()
                )
            )
        except (
            ReferenceError
        ) as exc:  # pragma: no cover - same provenance never conflicts
            results.append(exc)

    threads = [threading.Thread(target=confirm, args=(s,)) for s in stores]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(getattr(r, "reference_created", False) for r in results) == 1
    fresh = VoiceReferenceStore(path)
    assert fresh.pending_count() == 1
    assert fresh.reference("S1")["provenance"] == prov().as_dict()


def test_management_mutations_do_not_clobber_concurrent_writers(tmp_path):
    path = tmp_path / "store.json"
    a, b = VoiceReferenceStore(path), VoiceReferenceStore(path)
    a.record_name("S1", "Ada")
    b.set_remember_on(False)  # b never saw S1 in memory
    assert VoiceReferenceStore(path).names() == {"S1": "Ada"}
    assert VoiceReferenceStore(path).remember_on() is False
