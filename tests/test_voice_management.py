"""Voices Settings management through the runtime command seam (synthetic data)."""

import hashlib

import pytest

from scarecrow.diarizer.excerpt_embeddings import ExcerptEmbedding, ExcerptProvenance
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.runtime_protocol import CommandName, RuntimeCommand
from scarecrow.voice_reference_store import VoiceReferenceStore


def _prov(artifact: str) -> ExcerptProvenance:
    return ExcerptProvenance(
        artifact_sha256=artifact * 64,
        source_digest="b" * 64,
        source_start_frame=0,
        frame_count=160000,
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


@pytest.fixture
def runtime(tmp_path):
    store = VoiceReferenceStore(tmp_path / "voice_references.json")
    for label, name, art in (("S1", "Ada", "a"), ("S2", "Bo", "d")):
        store.remember(
            label,
            name,
            remember_on=True,
            confirmed=True,
            embedding=ExcerptEmbedding((1.0, 0.0), _prov(art)),
        )
    store.record_name("S3", "Cy")  # name-only identity
    rt = RuntimeCoordinator(recordings_root=tmp_path)
    yield rt, store
    rt.shutdown()


def send(rt, **payload):
    cmd = RuntimeCommand(CommandName.RECORDING_VOICE_REFERENCE, "r", payload)
    return rt.dispatch_operation(cmd).wait(10).response


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_library_snapshot_defaults_and_pending_visible(runtime):
    rt, _ = runtime
    snap = send(rt, action="library").payload
    assert snap["schema"] == "voice_library_v1" and snap["enabled"] is True
    assert snap["remember_on"] is True  # default ON
    assert {k: v["state"] for k, v in snap["references"].items()} == {
        "S1": "pending",
        "S2": "pending",
    }
    assert "vector" not in snap["references"]["S1"]


def test_remember_preference_default_on_and_explicit_off_persists(runtime):
    rt, store = runtime
    assert send(rt, action="set_remember", remember_on=False).ok
    assert VoiceReferenceStore(store.path).remember_on() is False
    assert send(rt, action="set_remember", remember_on=True).payload["remember_on"]
    assert not send(rt, action="set_remember", remember_on="no").ok


def test_rename_and_color_change_only_the_selected_identity(runtime):
    rt, store = runtime
    before = store.reference("S2")
    assert send(rt, action="rename", label="S1", name="Ada L.").ok
    assert send(rt, action="set_color", label="S1", color="#3a7bd5").ok
    fresh = VoiceReferenceStore(store.path)
    assert fresh.names() == {"S1": "Ada L.", "S2": "Bo", "S3": "Cy"}
    assert fresh.colors() == {"S1": "#3a7bd5"}
    assert fresh.reference("S2") == before
    assert fresh.reference("S1")["provenance"]["artifact_sha256"] == "a" * 64
    assert not send(rt, action="set_color", label="S1", color="red").ok
    assert not send(rt, action="rename", label="nope", name="X").ok


def test_unconfirmed_removal_rejects_and_leaves_bytes(runtime):
    rt, store = runtime
    before = sha(store.path)
    for confirmed in (False, "yes", None):
        assert not send(rt, action="remove", label="S1", confirmed=confirmed).ok
    assert not send(rt, action="remove", label="S1").ok  # missing guard field
    assert sha(store.path) == before


def test_confirmed_removal_keeps_names_and_other_references(runtime):
    rt, store = runtime
    other = store.reference("S2")
    res = send(rt, action="remove", label="S1", confirmed=True)
    assert res.ok and "S1" not in res.payload["references"]
    fresh = VoiceReferenceStore(store.path)
    assert fresh.names() == {"S1": "Ada", "S2": "Bo", "S3": "Cy"}  # history intact
    assert fresh.reference("S2") == other
    tomb = fresh.removed()["S1"]
    assert tomb["prior_state"] == "pending" and tomb["revision"] > 0
    assert len(tomb["provenance_sha256"]) == 64


def test_reassign_moves_only_the_selected_reference(runtime):
    rt, store = runtime
    other = store.reference("S2")
    assert not send(
        rt, action="reassign", label="S1", to_label="S3", confirmed=False
    ).ok
    assert not send(rt, action="reassign", label="S1", to_label="S2", confirmed=True).ok
    assert send(rt, action="reassign", label="S1", to_label="S3", confirmed=True).ok
    fresh = VoiceReferenceStore(store.path)
    assert fresh.reference("S1") is None
    moved = fresh.reference("S3")
    assert moved["name"] == "Cy" and moved["provenance"]["artifact_sha256"] == "a" * 64
    assert fresh.reference("S2") == other and fresh.names()["S1"] == "Ada"


def test_historical_import_previews_without_writing_then_confirms(runtime):
    rt, store = runtime
    entries = [
        {"label": "H1", "name": "Dee"},
        {"label": "S1", "name": "Ada"},
        {"label": "S2", "name": "Different"},
    ]
    before = sha(store.path)
    prev = send(rt, action="import_preview", entries=entries).payload
    assert sha(store.path) == before  # preview is read-only
    assert [e["label"] for e in prev["add"]] == ["H1"]
    assert [e["label"] for e in prev["unchanged"]] == ["S1"]
    assert [e["label"] for e in prev["conflicts"]] == ["S2"]
    base = dict(action="import_confirm", entries=entries, preview_digest=prev["digest"])
    assert not send(rt, confirmed=False, **base).ok
    assert not send(rt, confirmed=True, **{**base, "preview_digest": "0" * 64}).ok
    assert sha(store.path) == before
    assert send(rt, confirmed=True, **base).payload["applied"] == 1
    names = VoiceReferenceStore(store.path).names()
    assert names["H1"] == "Dee" and names["S2"] == "Bo"  # conflict never overwrites
    assert VoiceReferenceStore(store.path).pending_count() == 2  # no references made


def test_rollback_disabled_voices_leaves_library_bytes_and_removal_metadata(runtime):
    rt, store = runtime
    assert send(rt, action="remove", label="S1", confirmed=True).ok
    frozen = store.path.read_bytes()
    rt._vi_voices_enabled = False  # rollback: Voices disabled
    for body in (
        dict(action="rename", label="S2", name="X"),
        dict(action="set_remember", remember_on=False),
        dict(action="remove", label="S2", confirmed=True),
        dict(action="import_preview", entries=[{"label": "H", "name": "Q"}]),
    ):
        res = send(rt, **body)
        assert not res.ok and res.error_code.value == "unavailable"
    assert store.path.read_bytes() == frozen
    snap = send(rt, action="library").payload
    assert snap["enabled"] is False and snap["removed"]["S1"]["revision"] > 0


def test_unknown_or_extra_fields_are_rejected(runtime):
    rt, _ = runtime
    assert not send(rt, action="rename", label="S1", name="X", extra=1).ok
    assert not send(rt, action="library", label="S1").ok


@pytest.mark.parametrize(
    "action", [None, "bogus", ["library"], {}, 1, pytest.param("x" * 4096, id="long")]
)
@pytest.mark.parametrize("enabled", [True, False])
def test_unknown_or_unhashable_action_is_a_bounded_refusal(runtime, action, enabled):
    from scarecrow.native_runtime.voice_management import manage_reference
    from scarecrow.voice_reference_store import ReferenceError

    _, store = runtime
    before = sha(store.path)
    for payload in ({"action": action}, {"action": action, "label": "S1"}, {}):
        with pytest.raises(ReferenceError) as caught:
            manage_reference(store, payload, enabled=enabled)
        assert str(caught.value) == "unknown voice management action"
    assert sha(store.path) == before
