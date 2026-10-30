"""Read-only saved-voice suggestions for the live speaker popover.

Synthetic 256-dim vectors and temporary sessions only: no recording audio,
private meeting data or model inference is involved.
"""

from __future__ import annotations

import queue
from pathlib import Path

import numpy as np
import pytest

from scarecrow.capture_executor import RuntimeCommandError
from scarecrow.live_source_entries import current_source_entries
from scarecrow.live_speaker_detection import LiveSpeakerDetector, _Session
from scarecrow.live_speaker_labels import append_op, read_ops, speaker_entries
from scarecrow.live_speaker_open_set import _Cluster
from scarecrow.live_speaker_roster import roster_op_from_names
from scarecrow.live_speaker_roster_detection import (
    ROSTER_CHANGE,
    ROSTER_JOIN,
    RosterState,
)
from scarecrow.live_speaker_suggestions import (
    MAX_SUGGESTIONS,
    SUGGESTION_AMBIGUOUS,
    SUGGESTION_DETECTION_UNAVAILABLE,
    SUGGESTION_LIBRARY_UNAVAILABLE,
    SUGGESTION_MODEL_MISMATCH,
    SUGGESTION_NO_EVIDENCE,
    SUGGESTION_OK,
    SUGGESTION_STALE,
)
from scarecrow.runtime_protocol import RuntimeErrorCode
from scarecrow.speaker_library import (
    EMBEDDING_DIM,
    EMBEDDING_MODEL_ID,
    SampleMeta,
    SpeakerLibrary,
)
from tests.test_native_runtime_live_speakers import _setup_live_session

JOURNAL = "speaker_ops.jsonl"


def _vector(seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    vector = rng.standard_normal(EMBEDDING_DIM).astype(np.float64)
    return vector / np.linalg.norm(vector)


def _near(base: np.ndarray, weight: float, seed: int) -> np.ndarray:
    """A unit vector at a chosen cosine from ``base``."""
    other = _vector(seed)
    other = other - np.dot(other, base) * base
    other = other / np.linalg.norm(other)
    return weight * base + np.sqrt(1.0 - weight * weight) * other


def _library(path: Path, samples: dict[str, np.ndarray]) -> SpeakerLibrary:
    library = SpeakerLibrary.load(path)
    for name, vector in samples.items():
        result = library.admit(
            name,
            vector,
            SampleMeta(
                session="synthetic",
                date="2026-10-30",
                duration_s=10.0,
                similarity_at_admission=None,
                embedding_model=EMBEDDING_MODEL_ID,
            ),
        )
        assert result.ok, result.reason
    library.save()
    return library


def _detector(session_dir: Path, source: str, centroid: np.ndarray | None, loader):
    state = _Session(session_dir, queue.Queue())
    state.entry_sources = {"line_1": source}
    if centroid is not None:
        state.entry_clusters["line_1"] = _Cluster(centroid, anchor_entry_id="line_1")
    detector = LiveSpeakerDetector(library_loader=loader)
    detector._session = state
    return detector, state


def _library_loader(path: Path):
    return lambda: SpeakerLibrary.load(path)


def _binding(reply):
    return {
        "session_id": reply["session_id"],
        "entry_id": reply["entry_id"],
        "source": reply["source"],
        "cluster_key": reply["cluster_key"],
        "library_fingerprint": reply["library_fingerprint"],
    }


def test_matching_cluster_returns_bounded_candidates_and_separate_saved_names(
    tmp_path,
):
    session_dir, coordinator = _setup_live_session(tmp_path, entry_count=3)
    centroid = _vector(1)
    library_path = tmp_path / "known_speakers.json"
    _library(
        library_path,
        {
            "Ada": centroid,
            "Bo": _near(centroid, 0.60, 2),
            "Cleo": _vector(3),
        },
    )
    detector, _state = _detector(
        session_dir, "sys", centroid, _library_loader(library_path)
    )
    coordinator.live_speaker_detector = detector
    try:
        reply = coordinator.handle_live_speaker_op(
            {
                "op": "suggestions",
                "entry_id": "line_1",
                "source": "sys",
                "refresh": True,
            }
        )
    finally:
        coordinator.shutdown()

    assert reply["status"] == SUGGESTION_OK
    assert reply["session_id"] == str(session_dir)
    assert reply["entry_id"] == "line_1"
    assert reply["source"] == "sys"
    assert reply["cluster_key"]
    assert reply["library_fingerprint"]
    names = [item["name"] for item in reply["suggestions"]]
    assert names == ["Ada", "Bo"]
    assert len(names) <= MAX_SUGGESTIONS
    assert reply["suggestions"][0]["tier"] == "high"
    assert reply["suggestions"][0]["score"] == pytest.approx(1.0)
    assert reply["suggestions"][1]["tier"] == "low"
    assert reply["suggestions"][1]["score"] == pytest.approx(0.60)
    saved = [item["name"] for item in reply["saved_names"]]
    assert saved == ["Cleo"]
    assert not set(names) & set(saved)


def test_no_cluster_shows_only_manual_saved_names(tmp_path):
    session_dir, coordinator = _setup_live_session(tmp_path, entry_count=3)
    library_path = tmp_path / "known_speakers.json"
    _library(library_path, {"Ada": _vector(1), "Cleo": _vector(3)})
    detector, _state = _detector(
        session_dir, "sys", None, _library_loader(library_path)
    )
    coordinator.live_speaker_detector = detector
    try:
        reply = coordinator.handle_live_speaker_op(
            {"op": "suggestions", "entry_id": "line_1", "source": "sys"}
        )
    finally:
        coordinator.shutdown()

    assert reply["status"] == SUGGESTION_NO_EVIDENCE
    assert reply["suggestions"] == []
    assert [item["name"] for item in reply["saved_names"]] == ["Ada", "Cleo"]
    assert reply["cluster_key"] is None


def test_provisional_voice_centroid_can_offer_saved_matches(tmp_path):
    session_dir, coordinator = _setup_live_session(tmp_path, entry_count=3)
    centroid = _vector(1)
    library_path = tmp_path / "known_speakers.json"
    _library(library_path, {"Ada": centroid})
    detector, state = _detector(session_dir, "sys", None, _library_loader(library_path))
    state.provisional.observe("sys", "line_1", "line_1", centroid)
    coordinator.live_speaker_detector = detector
    try:
        reply = coordinator.handle_live_speaker_op(
            {"op": "suggestions", "entry_id": "line_1", "source": "sys"}
        )
    finally:
        coordinator.shutdown()

    assert reply["status"] == SUGGESTION_OK
    assert [item["name"] for item in reply["suggestions"]] == ["Ada"]
    assert reply["cluster_key"]


def test_model_mismatch_keeps_manual_names_but_unavailable_library_cannot(tmp_path):
    session_dir, coordinator = _setup_live_session(tmp_path, entry_count=3)
    centroid = _vector(1)
    library_path = tmp_path / "known_speakers.json"
    _library(library_path, {"Ada": centroid})
    detector, _state = _detector(
        session_dir,
        "sys",
        centroid,
        lambda: SpeakerLibrary.load(library_path, current_model="different-model"),
    )
    coordinator.live_speaker_detector = detector
    try:
        mismatch = coordinator.handle_live_speaker_op(
            {"op": "suggestions", "entry_id": "line_1", "source": "sys"}
        )
    finally:
        coordinator.shutdown()
    assert mismatch["status"] == SUGGESTION_MODEL_MISMATCH
    assert mismatch["suggestions"] == []
    assert [item["name"] for item in mismatch["saved_names"]] == ["Ada"]

    other_dir, other = _setup_live_session(tmp_path, "unavailable_session")
    corrupt = tmp_path / "corrupt_speakers.json"
    corrupt.write_text("{not json", encoding="utf-8")
    broken, _state = _detector(other_dir, "sys", centroid, _library_loader(corrupt))
    other.live_speaker_detector = broken
    try:
        unavailable = other.handle_live_speaker_op(
            {"op": "suggestions", "entry_id": "line_1", "source": "sys"}
        )
    finally:
        other.shutdown()
    assert unavailable["status"] == SUGGESTION_LIBRARY_UNAVAILABLE
    assert unavailable["suggestions"] == []
    assert unavailable["saved_names"] == []


def test_unknown_or_changed_turn_is_stale(tmp_path):
    session_dir, coordinator = _setup_live_session(tmp_path, entry_count=3)
    centroid = _vector(1)
    library_path = tmp_path / "known_speakers.json"
    _library(library_path, {"Ada": centroid})
    detector, _state = _detector(
        session_dir, "sys", centroid, _library_loader(library_path)
    )
    coordinator.live_speaker_detector = detector
    try:
        unknown = coordinator.handle_live_speaker_op(
            {"op": "suggestions", "entry_id": "missing", "source": "sys"}
        )
        changed = coordinator.handle_live_speaker_op(
            {"op": "suggestions", "entry_id": "line_1", "source": "mic"}
        )
    finally:
        coordinator.shutdown()

    assert unknown["status"] == SUGGESTION_STALE
    assert changed["status"] == SUGGESTION_STALE
    assert changed["reason"] == "source_changed"
    assert unknown["suggestions"] == [] and unknown["saved_names"] == []


def test_changed_library_metadata_reloads_and_invalidates_the_latch(tmp_path):
    session_dir, coordinator = _setup_live_session(tmp_path, entry_count=3)
    centroid = _vector(1)
    library_path = tmp_path / "known_speakers.json"
    _library(library_path, {"Ada": centroid})
    detector, state = _detector(
        session_dir, "sys", centroid, _library_loader(library_path)
    )
    coordinator.live_speaker_detector = detector
    try:
        first = coordinator.handle_live_speaker_op(
            {"op": "suggestions", "entry_id": "line_1", "source": "sys"}
        )
        updated = SpeakerLibrary.load(library_path)
        assert updated.admit(
            "Bo",
            _near(centroid, 0.62, 2),
            SampleMeta(
                session="synthetic-2",
                date="2026-10-30",
                duration_s=10.0,
                similarity_at_admission=None,
                embedding_model=EMBEDDING_MODEL_ID,
            ),
        ).ok
        updated.save()
        second = coordinator.handle_live_speaker_op(
            {"op": "suggestions", "entry_id": "line_1", "source": "sys"}
        )
    finally:
        coordinator.shutdown()

    assert [item["name"] for item in first["suggestions"]] == ["Ada"]
    assert [item["name"] for item in second["suggestions"]] == ["Ada", "Bo"]
    assert first["library_fingerprint"] != second["library_fingerprint"]
    assert state.library_loaded is True and state.library_status == SUGGESTION_OK


def test_first_popup_refreshes_a_library_changed_after_automatic_load(tmp_path):
    session_dir, coordinator = _setup_live_session(tmp_path, entry_count=3)
    centroid = _vector(1)
    library_path = tmp_path / "known_speakers.json"
    _library(library_path, {"Ada": centroid})
    detector, state = _detector(
        session_dir, "sys", centroid, _library_loader(library_path)
    )
    coordinator.live_speaker_detector = detector
    # The normal detector may have loaded its automatic-name latch before the
    # owner opens this first suggestion popup.
    assert detector._usable_library(state) is not None
    original = state.library_fingerprint
    updated = SpeakerLibrary.load(library_path)
    assert updated.admit(
        "Bo",
        _near(centroid, 0.62, 2),
        SampleMeta(
            session="synthetic-2",
            date="2026-10-30",
            duration_s=10.0,
            similarity_at_admission=None,
            embedding_model=EMBEDDING_MODEL_ID,
        ),
    ).ok
    updated.save()
    try:
        reply = coordinator.handle_live_speaker_op(
            {"op": "suggestions", "entry_id": "line_1", "source": "sys"}
        )
    finally:
        coordinator.shutdown()

    assert reply["library_fingerprint"] != original
    assert [item["name"] for item in reply["suggestions"]] == ["Ada", "Bo"]


def test_old_library_fingerprint_is_stale_until_explicit_refresh(tmp_path):
    session_dir, coordinator = _setup_live_session(tmp_path, entry_count=3)
    centroid = _vector(1)
    library_path = tmp_path / "known_speakers.json"
    _library(library_path, {"Ada": centroid})
    detector, _state = _detector(
        session_dir, "sys", centroid, _library_loader(library_path)
    )
    coordinator.live_speaker_detector = detector
    try:
        first = coordinator.handle_live_speaker_op(
            {"op": "suggestions", "entry_id": "line_1", "source": "sys"}
        )
        updated = SpeakerLibrary.load(library_path)
        assert updated.admit(
            "Bo",
            _near(centroid, 0.62, 2),
            SampleMeta(
                session="synthetic-2",
                date="2026-10-30",
                duration_s=10.0,
                similarity_at_admission=None,
                embedding_model=EMBEDDING_MODEL_ID,
            ),
        ).ok
        updated.save()
        request = {
            "op": "suggestions",
            "entry_id": "line_1",
            "source": "sys",
            "cluster_key": first["cluster_key"],
            "library_fingerprint": first["library_fingerprint"],
        }
        stale = coordinator.handle_live_speaker_op(request)
        fresh = coordinator.handle_live_speaker_op({**request, "refresh": True})
    finally:
        coordinator.shutdown()

    assert stale["status"] == SUGGESTION_STALE
    assert stale["suggestions"] == [] and stale["saved_names"] == []
    assert fresh["status"] == SUGGESTION_OK
    assert [item["name"] for item in fresh["suggestions"]] == ["Ada", "Bo"]
    assert fresh["library_fingerprint"] != first["library_fingerprint"]


def test_old_cluster_binding_is_stale_until_explicit_refresh(tmp_path):
    session_dir, coordinator = _setup_live_session(tmp_path, entry_count=3)
    centroid = _vector(1)
    library_path = tmp_path / "known_speakers.json"
    _library(library_path, {"Ada": centroid})
    detector, state = _detector(
        session_dir, "sys", centroid, _library_loader(library_path)
    )
    coordinator.live_speaker_detector = detector
    try:
        first = coordinator.handle_live_speaker_op(
            {"op": "suggestions", "entry_id": "line_1", "source": "sys"}
        )
        state.entry_clusters["line_1"] = _Cluster(_vector(9), anchor_entry_id="line_9")
        request = {
            "op": "suggestions",
            "entry_id": "line_1",
            "source": "sys",
            "cluster_key": first["cluster_key"],
            "library_fingerprint": first["library_fingerprint"],
        }
        stale = coordinator.handle_live_speaker_op(request)
        fresh = coordinator.handle_live_speaker_op({**request, "refresh": True})
    finally:
        coordinator.shutdown()

    assert stale["status"] == SUGGESTION_STALE
    assert stale["suggestions"] == [] and stale["saved_names"] == []
    assert fresh["status"] == SUGGESTION_OK
    assert fresh["cluster_key"] != first["cluster_key"]


def test_cluster_binding_survives_centroid_adaptation_for_same_membership(tmp_path):
    session_dir, coordinator = _setup_live_session(tmp_path, entry_count=3)
    centroid = _vector(1)
    library_path = tmp_path / "known_speakers.json"
    _library(library_path, {"Ada": centroid})
    detector, state = _detector(
        session_dir, "sys", centroid, _library_loader(library_path)
    )
    coordinator.live_speaker_detector = detector
    cluster = state.entry_clusters["line_1"]
    state.clusters["sys"] = [cluster]
    try:
        first = coordinator.handle_live_speaker_op(
            {"op": "suggestions", "entry_id": "line_1", "source": "sys"}
        )
        matched, _score = detector._assign(state, "sys", _near(centroid, 0.95, 2))
        assert matched is cluster
        state.entry_sources["line_2"] = "sys"
        state.entry_clusters["line_2"] = cluster
        current = coordinator.handle_live_speaker_op(
            {
                "op": "suggestions",
                "entry_id": "line_1",
                "source": "sys",
                "cluster_key": first["cluster_key"],
                "library_fingerprint": first["library_fingerprint"],
            }
        )
    finally:
        coordinator.shutdown()

    assert current["status"] == SUGGESTION_OK
    assert current["cluster_key"] == first["cluster_key"]


def test_query_is_read_only_and_never_enrolls_or_merges(tmp_path):
    session_dir, coordinator = _setup_live_session(tmp_path, entry_count=3)
    centroid = _vector(1)
    library_path = tmp_path / "known_speakers.json"
    _library(library_path, {"Ada": centroid})
    detector, _state = _detector(
        session_dir, "sys", centroid, _library_loader(library_path)
    )
    coordinator.live_speaker_detector = detector
    journal = session_dir / JOURNAL
    journal.write_text("", encoding="utf-8")
    try:
        coordinator.handle_live_speaker_op(
            {"op": "suggestions", "entry_id": "line_1", "source": "sys"}
        )
    finally:
        coordinator.shutdown()

    assert journal.read_bytes() == b""
    assert read_ops(session_dir)[0] == []
    assert library_path.read_bytes().count(b'"embedding"') == 1
    assert b'"merge"' not in journal.read_bytes()


def test_existing_human_identity_is_reused_not_duplicated(tmp_path):
    session_dir, coordinator = _setup_live_session(tmp_path, entry_count=3)
    entries = speaker_entries(current_source_entries(session_dir))
    created = append_op(
        session_dir,
        {"op": "detect", "entry_id": "line_0", "confidence": 0.99},
        entries=entries,
        create_new=True,
    )
    append_op(
        session_dir,
        {"op": "label", "speaker_id": created["speaker_id"], "name": "Ada"},
        entries=entries,
    )
    centroid = _vector(1)
    library_path = tmp_path / "known_speakers.json"
    _library(library_path, {"Ada": centroid})
    detector, _state = _detector(
        session_dir, "sys", centroid, _library_loader(library_path)
    )
    coordinator.live_speaker_detector = detector
    try:
        reply = coordinator.handle_live_speaker_op(
            {"op": "suggestions", "entry_id": "line_1", "source": "sys"}
        )
    finally:
        coordinator.shutdown()

    assert [item["speaker_id"] for item in reply["suggestions"]] == [
        created["speaker_id"]
    ]
    assert reply["saved_names"] == []


def test_ambiguous_close_matches_are_visible_but_bounded(tmp_path):
    session_dir, coordinator = _setup_live_session(tmp_path, entry_count=3)
    centroid = _vector(1)
    library_path = tmp_path / "known_speakers.json"
    _library(library_path, {"Ada": centroid, "Bo": centroid})
    detector, _state = _detector(
        session_dir, "sys", centroid, _library_loader(library_path)
    )
    coordinator.live_speaker_detector = detector
    try:
        reply = coordinator.handle_live_speaker_op(
            {"op": "suggestions", "entry_id": "line_1", "source": "sys"}
        )
    finally:
        coordinator.shutdown()

    assert reply["status"] == SUGGESTION_AMBIGUOUS
    assert [item["name"] for item in reply["suggestions"]] == ["Ada", "Bo"]
    assert all(item["score"] == pytest.approx(1.0) for item in reply["suggestions"])
    assert reply["saved_names"] == []


def test_below_threshold_name_does_not_make_one_candidate_ambiguous(tmp_path):
    session_dir, coordinator = _setup_live_session(tmp_path, entry_count=3)
    centroid = _vector(1)
    library_path = tmp_path / "known_speakers.json"
    _library(
        library_path,
        {
            "Ada": _near(centroid, 0.5500004, 2),
            "Below threshold": _near(centroid, 0.5499999, 3),
        },
    )
    detector, _state = _detector(
        session_dir, "sys", centroid, _library_loader(library_path)
    )
    coordinator.live_speaker_detector = detector
    try:
        reply = coordinator.handle_live_speaker_op(
            {"op": "suggestions", "entry_id": "line_1", "source": "sys"}
        )
    finally:
        coordinator.shutdown()

    assert reply["status"] == SUGGESTION_OK
    assert [item["name"] for item in reply["suggestions"]] == ["Ada"]
    assert [item["name"] for item in reply["saved_names"]] == ["Below threshold"]


def test_missing_detector_keeps_manual_choices_only(tmp_path):
    _session_dir, coordinator = _setup_live_session(tmp_path, entry_count=3)
    coordinator.live_speaker_detector = None
    try:
        reply = coordinator.handle_live_speaker_op(
            {"op": "suggestions", "entry_id": "line_1", "source": "sys"}
        )
    finally:
        coordinator.shutdown()

    assert reply["status"] == SUGGESTION_DETECTION_UNAVAILABLE
    assert reply["suggestions"] == [] and reply["saved_names"] == []
    assert reply["session_id"]


def test_guarded_saved_name_reuses_identity_after_read_only_prevalidation(tmp_path):
    session_dir, coordinator = _setup_live_session(tmp_path, entry_count=3)
    centroid = _vector(1)
    entries = current_source_entries(session_dir)
    spoken = speaker_entries(entries)
    created = append_op(
        session_dir,
        {"op": "detect", "entry_id": "line_0", "confidence": 0.99},
        entries=spoken,
        create_new=True,
    )
    append_op(
        session_dir,
        {"op": "label", "speaker_id": created["speaker_id"], "name": "Ada"},
        entries=spoken,
    )
    library_path = tmp_path / "known_speakers.json"
    _library(library_path, {"Ada": centroid})
    detector, state = _detector(
        session_dir, "sys", centroid, _library_loader(library_path)
    )
    coordinator.live_speaker_detector = detector
    before = read_ops(session_dir)[0]
    try:
        reply = coordinator.handle_live_speaker_op(
            {"op": "suggestions", "entry_id": "line_1", "source": "sys"}
        )
        assert reply["suggestions"][0]["speaker_id"] == created["speaker_id"]
        binding = _binding(reply)
        validated = coordinator.handle_live_speaker_op(
            {"op": "validate_suggestion_binding", **binding}
        )
        assert validated["session_id"] == str(session_dir)
        assert read_ops(session_dir)[0] == before
        assigned = coordinator.handle_live_speaker_op(
            {
                "op": "assign_saved_name",
                **binding,
                "speaker_id": created["speaker_id"],
                "create_new": False,
            }
        )
    finally:
        coordinator.shutdown()

    assert assigned["assignments"]["line_1"] == created["speaker_id"]
    assert state.entry_sources["line_1"] == "sys"


@pytest.mark.parametrize("stale_part", ["session", "source", "cluster", "library"])
def test_guarded_saved_name_rejects_stale_runtime_binding(tmp_path, stale_part):
    session_dir, coordinator = _setup_live_session(tmp_path, entry_count=3)
    centroid = _vector(1)
    library_path = tmp_path / "known_speakers.json"
    _library(library_path, {"Ada": centroid})
    detector, state = _detector(
        session_dir, "sys", centroid, _library_loader(library_path)
    )
    coordinator.live_speaker_detector = detector
    other_coordinator = None
    try:
        reply = coordinator.handle_live_speaker_op(
            {"op": "suggestions", "entry_id": "line_1", "source": "sys"}
        )
        binding = _binding(reply)
        before = read_ops(session_dir)[0]
        if stale_part == "session":
            other_dir, other_coordinator = _setup_live_session(
                tmp_path, "next_session", 3
            )
            coordinator.capture.session_id = str(other_dir)
        elif stale_part == "source":
            state.entry_sources["line_1"] = "mic"
        elif stale_part == "cluster":
            state.entry_clusters["line_1"] = _Cluster(
                _vector(44), anchor_entry_id="line_44"
            )
        else:
            _library(library_path, {"Ada": _vector(45)})
        with pytest.raises(RuntimeCommandError) as caught:
            coordinator.handle_live_speaker_op(
                {
                    "op": "assign_saved_name",
                    **binding,
                    "name": "Ada",
                    "create_new": True,
                }
            )
    finally:
        coordinator.shutdown()
        if other_coordinator is not None:
            other_coordinator.shutdown()

    assert caught.value.code is RuntimeErrorCode.INVALID_COMMAND
    assert read_ops(session_dir)[0] == before


def test_roster_dispatcher_suggestions_use_production_cluster_evidence(tmp_path):
    session_dir, coordinator = _setup_live_session(tmp_path, entry_count=3)
    centroid = _vector(17)
    library_path = tmp_path / "known_speakers.json"
    _library(library_path, {"Ada": centroid})
    entries = current_source_entries(session_dir)
    spoken = speaker_entries(entries)
    ops, _ = read_ops(session_dir)
    append_op(
        session_dir,
        roster_op_from_names([("Ada", "sys")], ops),
        entries=spoken,
    )
    state = _Session(
        session_dir, queue.Queue(), roster=RosterState(ROSTER_JOIN, ROSTER_CHANGE)
    )
    detector = LiveSpeakerDetector(library_loader=_library_loader(library_path))
    detector._session = state
    coordinator.live_speaker_detector = detector
    try:
        assert detector._emit_roster(state, "line_1", "sys", centroid, False)
        assert state.entry_sources["line_1"] == "sys"
        cached = state.roster.vectors["line_1"]
        assert cached.source == "sys" and cached.reliable
        reply = coordinator.handle_live_speaker_op(
            {"op": "suggestions", "entry_id": "line_1", "source": "sys"}
        )
    finally:
        coordinator.shutdown()

    assert reply["status"] == SUGGESTION_OK
    assert [item["name"] for item in reply["suggestions"]] == ["Ada"]
    assert reply["cluster_key"]


def test_duplicate_normalized_match_names_are_ambiguous_and_deduplicated(tmp_path):
    from types import SimpleNamespace

    session_dir, coordinator = _setup_live_session(tmp_path, entry_count=3)
    centroid = _vector(61)
    library_path = tmp_path / "known_speakers.json"
    library_path.write_text("duplicate test library", encoding="utf-8")

    class DuplicateLibrary:
        _path = library_path
        available = True
        embedding_model = EMBEDDING_MODEL_ID

        def model_matches(self):
            return True

        def stats(self):
            return {"samples_per_speaker": {"Dave": 1, "dave": 1}}

        def match(self, _vector):
            return [
                SimpleNamespace(name="Dave", tier="high", score=0.9),
                SimpleNamespace(name="dave", tier="low", score=0.8),
            ]

    detector, _state = _detector(
        session_dir, "sys", centroid, lambda: DuplicateLibrary()
    )
    coordinator.live_speaker_detector = detector
    try:
        reply = coordinator.handle_live_speaker_op(
            {"op": "suggestions", "entry_id": "line_1", "source": "sys"}
        )
    finally:
        coordinator.shutdown()

    assert reply["status"] == SUGGESTION_AMBIGUOUS
    assert [item["name"] for item in reply["suggestions"]] == ["Dave"]
    assert reply["saved_names"] == []


@pytest.mark.parametrize(
    "payload",
    [
        {"op": "suggestions"},
        {"op": "suggestions", "entry_id": ""},
        {"op": "suggestions", "entry_id": "line_1", "refresh": "yes"},
        {"op": "suggestions", "entry_id": "line_1", "cluster_key": ""},
        {"op": "suggestions", "entry_id": "line_1", "library_fingerprint": ""},
        {"op": "suggestions", "entry_id": "line_1", "unknown": 1},
    ],
)
def test_malformed_suggestion_queries_are_refused(tmp_path, payload):
    _session_dir, coordinator = _setup_live_session(tmp_path, entry_count=3)
    try:
        with pytest.raises(RuntimeCommandError) as caught:
            coordinator.handle_live_speaker_op(payload)
    finally:
        coordinator.shutdown()
    assert caught.value.code is RuntimeErrorCode.INVALID_COMMAND


def test_native_suggestion_contract_matches_the_runtime():
    """The Swift status/request literals are the wire contract tested here."""
    swift = (
        Path(__file__).parents[1]
        / "native/ScarecrowMac/Models/ScarecrowLiveSpeakerTypes.swift"
    ).read_text(encoding="utf-8")
    literals = {
        SUGGESTION_OK: "case ok",
        SUGGESTION_NO_EVIDENCE: '= "no_evidence"',
        SUGGESTION_AMBIGUOUS: "case ambiguous",
        SUGGESTION_LIBRARY_UNAVAILABLE: '= "library_unavailable"',
        SUGGESTION_MODEL_MISMATCH: '= "model_mismatch"',
        SUGGESTION_DETECTION_UNAVAILABLE: '= "detection_unavailable"',
        SUGGESTION_STALE: "case stale",
    }
    for status, literal in literals.items():
        assert literal in swift, status
    for key in ("entry_id", "source", "refresh", "cluster_key", "library_fingerprint"):
        assert f'"{key}"' in swift
    assert '"suggestions"' in swift and '"saved_names"' in swift
