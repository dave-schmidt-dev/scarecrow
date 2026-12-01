"""
review_speakers_with_decisions: scripted-decision context, accept/skip, and typed-name
overrides.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from scarecrow.diarizer import load_speaker_overrides
from scarecrow.native_runtime import DecisionKind, DecisionResult
from scarecrow.speaker_library import SpeakerLibrary
from scarecrow.speaker_review import (
    prompt_for_speaker_review,
    review_speakers_with_decisions,
)
from tests._speaker_review_support import (
    _admit_sample,
    _CapturedOutput,
    _make_library,
    _make_session_with_emb,
    _make_unit_vec,
    _ScriptedInput,
    _write_emb_sidecar,
    _write_sidecar,
)

# ---------------------------------------------------------------------------
# Typed decision API (native parity with the terminal prompt)
# ---------------------------------------------------------------------------


class _ScriptedDecisions:
    """Replays canned answers in place of the runtime's ``request_decision``."""

    def __init__(self, answers: list[str]) -> None:
        self._answers = list(answers)
        self.contexts: list[dict] = []

    def __call__(
        self,
        kind: str,
        prompt: str,
        *,
        request_id: str,
        options: tuple[str, ...],
        context: dict,
    ) -> DecisionResult:
        self.contexts.append(dict(context))
        return DecisionResult(
            request_id=request_id,
            kind=DecisionKind(kind),
            value=self._answers.pop(0),
        )


def _library_with_mira(tmp_path: Path) -> tuple[Path, np.ndarray]:
    """A saved one-sample library for "Mira" plus that sample's vector."""
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()
    mira_vec = _make_unit_vec(seed=42)
    lib = _make_library(lib_dir)
    _admit_sample(lib, "Mira", mira_vec, duration_s=10.0)
    lib.save()
    return lib_dir / "known_speakers.json", mira_vec


def _one_cluster_session(session_dir: Path, embedding: np.ndarray) -> list[dict]:
    session_dir.mkdir()
    return _make_session_with_emb(
        session_dir,
        labels=["SPEAKER_00"],
        embeddings=[embedding],
        seg1_segments=[{"start": 0.0, "end": 10.0, "speaker": "SPEAKER_00"}],
    )


def test_decision_context_carries_suggestion_and_prefill(tmp_path: Path) -> None:
    """The decision request carries what the prompt would have rendered."""
    lib_path, mira_vec = _library_with_mira(tmp_path)
    session_dir = tmp_path / "2026-06-01_10-00-00"
    events = _one_cluster_session(session_dir, mira_vec.copy())
    events.append({"type": "note", "tag": "SPEAKERS", "text": "sys:Jordan"})

    decisions = _ScriptedDecisions(["skip"])
    ok = review_speakers_with_decisions(
        session_dir,
        1,
        events,
        request_decision=decisions,
        library=SpeakerLibrary.load(lib_path),
    )

    assert ok is False  # a skipped-only pass names nothing
    context = decisions.contexts[0]
    assert context["segment"] == 1 and context["cluster"] == "SPEAKER_00"
    suggestion = context["suggestion"]
    assert suggestion["name"] == "Mira"
    assert suggestion["confidence"] == "looks like"
    assert abs(suggestion["score"] - 1.0) < 1e-6
    # The /sp position-order prefill is carried independently of the library.
    assert context["prefill"] == "Jordan"

    # Same helpers, same numbers: the terminal prompt on this very session
    # renders exactly the suggestion the decision context described.
    rendered = (
        f"{suggestion['confidence']} {suggestion['name']} ({suggestion['score']:.2f})"
    )
    inp = _ScriptedInput([""])
    prompt_for_speaker_review(
        session_dir,
        1,
        events,
        input_fn=inp,
        output_fn=_CapturedOutput(),
        library=SpeakerLibrary.load(lib_path),
    )
    assert any(f"[{rendered}]" in p for p in inp.prompts)


def test_decision_context_is_null_without_library_or_note(tmp_path: Path) -> None:
    """No library match and no /sp note yields explicit null context fields."""
    session_dir = tmp_path / "2026-06-01_12-00-00"
    events = _one_cluster_session(session_dir, _make_unit_vec(seed=7))

    decisions = _ScriptedDecisions(["skip"])
    review_speakers_with_decisions(
        session_dir,
        1,
        events,
        request_decision=decisions,
        library=_make_library(tmp_path),
    )

    assert decisions.contexts[0]["suggestion"] is None
    assert decisions.contexts[0]["prefill"] is None


def test_decision_accept_admits_sample_to_injected_library(tmp_path: Path) -> None:
    """Accepting a non-skip name admits that cluster's own embedding."""
    lib_path, mira_vec = _library_with_mira(tmp_path)
    session_dir = tmp_path / "2026-06-01_11-00-00"
    events = _one_cluster_session(session_dir, mira_vec.copy())

    fresh_lib = SpeakerLibrary.load(lib_path)
    decisions = _ScriptedDecisions(["Mira"])
    ok = review_speakers_with_decisions(
        session_dir,
        1,
        events,
        request_decision=decisions,
        library=fresh_lib,
    )

    assert ok is True
    assert load_speaker_overrides(session_dir) == {"SPEAKER_00": "Mira"}
    assert json.loads(
        (session_dir / "speakers_segments.json").read_text(encoding="utf-8")
    )["segments"]["1"] == {"SPEAKER_00": "Mira"}
    fresh_lib.save()
    reloaded = SpeakerLibrary.load(lib_path)
    assert reloaded.stats()["samples_per_speaker"]["Mira"] == 2


def test_decision_skip_admits_nothing(tmp_path: Path) -> None:
    """A skipped cluster writes no override and admits no library sample."""
    lib_path, mira_vec = _library_with_mira(tmp_path)
    session_dir = tmp_path / "2026-06-01_13-00-00"
    events = _one_cluster_session(session_dir, mira_vec.copy())

    fresh_lib = SpeakerLibrary.load(lib_path)
    ok = review_speakers_with_decisions(
        session_dir,
        1,
        events,
        request_decision=_ScriptedDecisions(["skip"]),
        library=fresh_lib,
    )

    assert ok is False
    assert load_speaker_overrides(session_dir) is None
    assert not (session_dir / "speakers_segments.json").exists()
    fresh_lib.save()
    reloaded = SpeakerLibrary.load(lib_path)
    assert reloaded.stats()["samples_per_speaker"]["Mira"] == 1


def test_decision_typed_name_overrides_suggestion_admits_once(tmp_path: Path) -> None:
    """A high-confidence library suggestion, rejected in favor of a typed name,
    admits exactly once under the typed name -- not the suggestion, and not
    twice.

    ``_admit_all`` is one call over one ``mappings`` dict built from a single
    ``request_decision`` reply per (segment, cluster) pair, so a double-admit
    here would only happen if that invariant regressed.
    """
    lib_path, mira_vec = _library_with_mira(tmp_path)
    session_dir = tmp_path / "2026-06-01_14-00-00"
    events = _one_cluster_session(session_dir, mira_vec.copy())

    fresh_lib = SpeakerLibrary.load(lib_path)
    decisions = _ScriptedDecisions(["Bob"])
    ok = review_speakers_with_decisions(
        session_dir,
        1,
        events,
        request_decision=decisions,
        library=fresh_lib,
    )

    # The suggestion was genuinely offered (and rejected) -- otherwise this
    # collapses into test_admit_typed_name_no_library_suggestion's case.
    suggestion = decisions.contexts[0]["suggestion"]
    assert suggestion is not None and suggestion["name"] == "Mira"

    assert ok is True
    assert load_speaker_overrides(session_dir) == {"SPEAKER_00": "Bob"}
    fresh_lib.save()
    reloaded = SpeakerLibrary.load(lib_path)
    stats = reloaded.stats()["samples_per_speaker"]
    # Mira is untouched (1, from the fixture) and Bob was admitted exactly
    # once (1, not 2) under the typed name.
    assert stats["Mira"] == 1
    assert stats["Bob"] == 1
    bob_meta = reloaded._speakers["Bob"][0]["meta"]
    assert bob_meta["similarity_at_admission"] is None


class _TimingOutDecisions(_ScriptedDecisions):
    """Replays answers; ``None`` stands for a decision nobody answered in time."""

    def __call__(self, kind, prompt, *, request_id, options, context):
        self.contexts.append(dict(context))
        answer = self._answers.pop(0)
        if answer is None:
            return None
        return DecisionResult(
            request_id=request_id, kind=DecisionKind(kind), value=answer
        )


def test_decision_timeout_skips_remaining_clusters_and_keeps_names(
    tmp_path: Path,
) -> None:
    """A timed-out speaker decision never aborts the pipeline (audit R4).

    Names given before the timeout persist; the remaining clusters are skipped
    rather than each waiting out its own timeout.
    """
    session_dir = tmp_path / "2026-06-01_14-00-00"
    session_dir.mkdir()
    labels = ["SPEAKER_00", "SPEAKER_01", "SPEAKER_02"]
    events = _make_session_with_emb(
        session_dir,
        labels=labels,
        embeddings=[_make_unit_vec(seed=seed) for seed in range(3)],
        seg1_segments=[
            {"start": 0.0, "end": 8.0, "speaker": "SPEAKER_00"},
            {"start": 8.0, "end": 15.0, "speaker": "SPEAKER_01"},
            {"start": 15.0, "end": 22.0, "speaker": "SPEAKER_02"},
        ],
    )
    decisions = _TimingOutDecisions(["Alice", None, "Bob"])

    ok = review_speakers_with_decisions(
        session_dir,
        1,
        events,
        request_decision=decisions,
        library=_make_library(tmp_path),
    )

    assert ok is True
    assert len(decisions.contexts) == 2  # the third cluster was never asked
    assert load_speaker_overrides(session_dir) == {"SPEAKER_00": "Alice"}


def test_decision_timeout_on_first_cluster_completes_without_names(
    tmp_path: Path,
) -> None:
    session_dir = tmp_path / "2026-06-01_15-00-00"
    events = _one_cluster_session(session_dir, _make_unit_vec(seed=7))

    ok = review_speakers_with_decisions(
        session_dir,
        1,
        events,
        request_decision=_TimingOutDecisions([None]),
        library=_make_library(tmp_path),
    )

    assert ok is False
    assert load_speaker_overrides(session_dir) is None


def test_stale_two_people_retry_direct_name_never_enrolls_mixed_cluster(
    tmp_path: Path, monkeypatch
) -> None:
    """A stale split can fall back to naming, while its centroid stays excluded."""
    from types import SimpleNamespace

    from scarecrow import speaker_review
    from scarecrow.recording_document_store import RecordingDocumentStore
    from scarecrow.recording_speaker_splits import cluster_is_mixed_excluded

    session_dir = tmp_path / "synthetic"
    session_dir.mkdir()
    event = {
        "type": "transcript",
        "elapsed": 1.0,
        "text": "hello there friend",
        "source": "sys",
        "run_id": "run-1",
        "segment_id": "1",
        "cluster_label": "cluster-a",
        "membership_proven": True,
    }
    transcript = session_dir / "transcript.jsonl"
    transcript.write_text(json.dumps(event) + "\n", encoding="utf-8")
    store = RecordingDocumentStore(tmp_path)
    store.load_document(session_dir.name)
    _write_sidecar(
        session_dir,
        segments=[{"start": 0.0, "end": 8.0, "speaker": "cluster-a"}],
    )
    _write_emb_sidecar(
        session_dir,
        labels=["cluster-a"],
        embeddings=[_make_unit_vec(seed=82).tolist()],
    )
    embedding_path = session_dir / "embeddings_sys.json"
    embedding_sidecar = json.loads(embedding_path.read_text(encoding="utf-8"))
    embedding_sidecar["run_id"] = "run-1"
    embedding_path.write_text(json.dumps(embedding_sidecar), encoding="utf-8")

    library = _make_library(tmp_path)
    vector = _make_unit_vec(seed=82)
    monkeypatch.setattr(
        speaker_review,
        "_get_centroid_embedding",
        lambda *_args, **_kwargs: vector,
    )
    admissions = []
    monkeypatch.setattr(
        speaker_review,
        "_admit_pair",
        lambda **kwargs: admissions.append(kwargs),
    )
    requests = []

    def decision(_kind, _prompt, *, context, **_kwargs):
        requests.append(context)
        if len(requests) == 1:
            current = store.load_document(session_dir.name)
            store.apply_edits(
                session_dir.name,
                edits=[
                    {"entry_id": "late-note", "entry_type": "note", "text": "later"}
                ],
                mutation_id="late-concurrent-edit",
                expected_revision=current.revision,
                expected_source_sha256=current.source_sha256,
            )
            candidate = context["split_candidates"][0]
            value = {
                "action": "two_people",
                "expected_revision": context["expected_revision"],
                "expected_source_sha256": context["expected_source_sha256"],
                "items": [
                    {
                        "entry_id": candidate["entry_id"],
                        "expected_digest": candidate["source_digest"],
                        "at_words": [2],
                        "speakers": ["Mira", "Sam"],
                    }
                ],
            }
        else:
            value = "Mira"
        return SimpleNamespace(accepted=True, value=value)

    assert review_speakers_with_decisions(
        session_dir,
        1,
        [event],
        request_decision=decision,
        library=library,
    )

    assert len(requests) == 2
    assert requests[1]["notice"] == "correction_failed"
    assert requests[1]["expected_revision"] == 2
    assert (
        requests[1]["expected_source_sha256"] == requests[0]["expected_source_sha256"]
    )
    assert [row["entry_id"] for row in requests[1]["split_candidates"]] == [
        row["entry_id"] for row in requests[0]["split_candidates"]
    ]
    assert cluster_is_mixed_excluded(session_dir, "run-1", "1", "sys", "cluster-a")
    assert admissions == []
    library.save()
    assert (
        SpeakerLibrary.load(tmp_path / "known_speakers.json").stats()["total_samples"]
        == 0
    )
