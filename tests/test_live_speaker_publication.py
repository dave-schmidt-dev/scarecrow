"""Live journal speaker publication into the canonical recording document."""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path

from scarecrow import recording_voice_assignments as rva
from scarecrow.capture_executor.postprocessing import PostprocessingMixin
from scarecrow.live_speaker_labels import JOURNAL_FILENAME
from scarecrow.recording_document import MAX_HISTORY_BYTES
from scarecrow.recording_document_history import (
    history_bytes,
    state_at,
)
from scarecrow.recording_document_projection import (
    VOICE_KEY,
    project_recording_document,
    scope_key,
)
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.recording_summary_selection import metadata_correction, publish_metadata

SESSION = "2026-10-09_10-00-00_live-speakers"
N_ENTRIES = 2000


def _event(i: int) -> dict:
    event = {
        "type": "transcript",
        "text": f"synthetic line {i}",
        "speaker": f"orig{i % 3}",
        "source": "mic" if i < 1000 else "sys",
        "elapsed": float(i),
    }
    if i in (1300, 1301):
        event.update(run_id="run-A", segment_id="1", cluster_label="SPEAKER_00")
    return event


def _op(op_id: str, **fields) -> dict:
    return {"op_id": op_id, "ts": 1.0, **fields}


JOURNAL = [
    # Library detect with a name on mic retains automatic provenance.
    _op(
        "d1",
        op="detect",
        entry_id="line_100",
        speaker_id="ls:50",
        confidence=0.9,
        name="Library Lee",
    ),
    # Unnamed detect ends Lee's sticky run; stays a default speaker.
    _op("d2", op="detect", entry_id="line_500", speaker_id="ls:51", confidence=0.8),
    # Unnamed detect merged into an unlabeled speaker: human flag, default name.
    _op("d3", op="detect", entry_id="line_50", speaker_id="ls:80", confidence=0.7),
    _op("m1", op="merge", from_speaker_id="ls:80", into_speaker_id="ls:81"),
    # Library-named detect later reached by a human assign: human provenance.
    _op(
        "d4",
        op="detect",
        entry_id="line_1500",
        speaker_id="ls:70",
        confidence=0.9,
        name="Library Kai",
    ),
    # Human label plus assign on sys.
    _op("l1", op="label", speaker_id="ls:60", name="Human Hana"),
    _op("a1", op="assign", entry_id="line_1200", speaker_id="ls:60", scope="following"),
    _op("a2", op="assign", entry_id="line_1700", speaker_id="ls:70", scope="following"),
]


def _seed(root: Path) -> tuple[RecordingDocumentStore, Path]:
    session = root / SESSION
    session.mkdir()
    (session / "transcript.jsonl").write_text(
        "".join(json.dumps(_event(i)) + "\n" for i in range(N_ENTRIES))
    )
    (session / JOURNAL_FILENAME).write_text(
        "".join(json.dumps(op) + "\n" for op in JOURNAL)
    )
    return RecordingDocumentStore(root), session


def _speakers(store) -> dict[str, str]:
    projection = project_recording_document(store.load_document(SESSION))
    return {v["entry_id"]: v["speaker"] for v in projection["entries"]}


def _human_override(store, entry_id: str, name: str, mutation_id: str):
    doc = store.load_document(SESSION)
    return store.recording_voice_assign(
        SESSION,
        run_id="run-A",
        segment_id="1",
        source="sys",
        cluster_label="SPEAKER_00",
        name=name,
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        mutation_id=mutation_id,
        entry_id=entry_id,
        confirm_whole_entry=True,
    )


def test_publish_after_release_writes_one_bounded_revision(tmp_path):
    store, session = _seed(tmp_path)
    transcript_before = (session / "transcript.jsonl").read_bytes()
    _human_override(store, "line_1300", "Owner Fix", "pre-existing")
    before = store.load_document(SESSION)

    receipt = rva.publish_live_speakers(store, SESSION, session_dir=session)

    after = store.load_document(SESSION)
    assert receipt is not None and after.revision == before.revision + 1
    assert history_bytes(after.history[-1:]) < MAX_HISTORY_BYTES
    names = _speakers(store)
    for i in range(1200, 1500):
        expected = "Owner Fix" if i == 1300 else "Human Hana"
        assert names[f"line_{i}"] == expected
    for i in range(1500, N_ENTRIES):
        assert names[f"line_{i}"] == "Library Kai"
    # Defaults stay unresolved; detected names publish with automatic provenance.
    live_names = rva.live_entry_names(JOURNAL, before.entries)
    for i in range(1200):
        assert (
            names[f"line_{i}"]
            == live_names.get(f"line_{i}", (f"orig{i % 3}", False))[0]
        )
    assert after.entry_voice_overrides["line_100"]["provenance"] == "live_detect"
    overrides = after.entry_voice_overrides
    assert overrides["line_1300"]["name"] == "Owner Fix"
    assert overrides["line_1200"]["provenance"] == "human"
    assert overrides["line_1200"]["action"] == "publish_live_speakers"
    assert overrides["line_1200"]["remember"] is False
    assert (session / "transcript.jsonl").read_bytes() == transcript_before

    again = rva.publish_live_speakers(store, SESSION, session_dir=session)
    assert again.mutation_id == receipt.mutation_id
    assert store.load_document(SESSION).revision == after.revision

    # A later whole-entry human edit still fits the history byte budget.
    _human_override(store, "line_1301", "Later Fix", "post-publish")
    final = store.load_document(SESSION)
    assert final.revision == after.revision + 1
    assert _speakers(store)["line_1301"] == "Later Fix"


def test_publish_while_active_writes_nothing(tmp_path, caplog):
    store, session = _seed(tmp_path)
    (session / ".active").write_text("{}")
    with caplog.at_level(logging.INFO, logger=rva.__name__):
        assert rva.publish_live_speakers(store, SESSION, session_dir=session) is None
    assert store.load_document(SESSION).revision == 0
    rva.publish_live_speakers_after_release(session, store)
    assert store.load_document(SESSION).revision == 0


def test_missing_or_empty_journal_is_noop(tmp_path):
    store, session = _seed(tmp_path)
    (session / JOURNAL_FILENAME).write_text("")
    assert rva.publish_live_speakers(store, SESSION, session_dir=session) is None
    (session / JOURNAL_FILENAME).unlink()
    assert rva.publish_live_speakers(store, SESSION, session_dir=session) is None
    assert store.load_document(SESSION).revision == 0


class _MarkerSession:
    def __init__(self, session_dir: Path) -> None:
        self.session_dir = session_dir
        self.active_marker_path = session_dir / ".active"
        self.active_marker_path.write_text("{}")

    def release_active_marker(self) -> None:
        self.active_marker_path.unlink(missing_ok=True)


class _Owner(PostprocessingMixin):
    def __init__(self, session) -> None:
        self._session = session
        self._runtime = None
        self._lock = threading.RLock()
        self._terminal_condition = threading.Condition()
        self._terminal_error = None
        self._post_processing_pending = True

    @property
    def post_processing_pending(self) -> bool:
        return self._post_processing_pending

    def _check_terminal_commit(self) -> None:
        if self._terminal_error is not None:
            raise self._terminal_error

    def _retain_terminal_failure(self, error) -> None:  # pragma: no cover
        raise AssertionError(f"unexpected terminal failure: {error!r}")


def test_complete_postprocessing_publishes_after_release(tmp_path):
    store, session = _seed(tmp_path)
    owner = _Owner(_MarkerSession(session))
    owner.complete_postprocessing()
    assert not (session / ".active").exists()
    assert store.load_document(SESSION).revision == 1
    assert _speakers(store)["line_1200"] == "Human Hana"


def test_failing_publish_never_blocks_completion(tmp_path, monkeypatch, caplog):
    _store, session = _seed(tmp_path)
    owner = _Owner(_MarkerSession(session))

    def boom(*_args, **_kwargs):
        raise RuntimeError("synthetic publication failure")

    monkeypatch.setattr(rva, "publish_live_speakers", boom)
    with caplog.at_level(logging.WARNING, logger=rva.__name__):
        owner.complete_postprocessing()
    assert not (session / ".active").exists()
    assert owner._terminal_error is None
    assert not owner.post_processing_pending
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1


def test_split_entries_are_not_published(tmp_path):
    store, session = _seed(tmp_path)
    ops = [
        # Effective split on an untouched sys line, then a human assignment to
        # one sub-entry: neither the parent nor any ~k id may be published.
        _op("s", op="split", entry_id="line_1300", at_words=[2]),
        _op(
            "a",
            op="assign",
            entry_id="line_1300~2",
            speaker_id="ls:60",
            scope="turn",
        ),
        _op("l", op="label", speaker_id="ls:60", name="Human Hana"),
        _op(
            "b",
            op="assign",
            entry_id="line_1700",
            speaker_id="ls:60",
            scope="turn",
        ),
    ]
    (session / JOURNAL_FILENAME).write_text("".join(json.dumps(o) + "\n" for o in ops))
    receipt = rva.publish_live_speakers(store, SESSION, session_dir=session)
    assert receipt is not None
    overrides = store.load_document(SESSION).entry_voice_overrides
    assert overrides["line_1700"]["name"] == "Human Hana"
    assert "line_1300" not in overrides
    assert "line_1300~1" not in overrides
    assert "line_1300~2" not in overrides


def test_default_named_speakers_are_not_published(tmp_path):
    store, session = _seed(tmp_path)
    detect = _op("d", op="detect", entry_id="line_5", speaker_id="ls:9", confidence=0.5)
    (session / JOURNAL_FILENAME).write_text(json.dumps(detect) + "\n")
    assert rva.publish_live_speakers(store, SESSION, session_dir=session) is None
    assert store.load_document(SESSION).revision == 0


def test_large_publication_is_undoable_and_later_edits_are_compact(tmp_path):
    store, session = _seed(tmp_path)
    ops = [
        _op("l", op="label", speaker_id="ls:60", name="Human Hana"),
        _op("a", op="assign", entry_id="line_0", speaker_id="ls:60", scope="following"),
        _op(
            "b",
            op="assign",
            entry_id="line_1000",
            speaker_id="ls:60",
            scope="following",
        ),
    ]
    (session / JOURNAL_FILENAME).write_text("".join(json.dumps(o) + "\n" for o in ops))
    receipt = rva.publish_live_speakers(store, SESSION, session_dir=session)
    assert receipt is not None
    doc = RecordingDocumentStore(tmp_path).load_document(SESSION)
    assert len(doc.entry_voice_overrides) > 1000
    _human_override(store, "line_1301", "Later Fix", "post-publish")
    assert (
        len(json.dumps(store.load_document(SESSION).history[-1].to_storage_dict()))
        < 2500
    )
    doc = store.load_document(SESSION)
    store.undo(
        SESSION,
        mutation_id="undo-last",
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
    )
    assert (
        store.load_document(SESSION).entry_voice_overrides["line_1301"]["name"]
        == "Human Hana"
    )
    doc = store.load_document(SESSION)
    store.undo(
        SESSION,
        mutation_id="undo-publication",
        target_revision=0,
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
    )
    assert store.load_document(SESSION).entry_voice_overrides == {}


def test_provisional_named_or_assigned_evidence_is_not_published(tmp_path):
    store, session = _seed(tmp_path)
    ops = [
        _op(
            "d",
            op="detect",
            entry_id="line_100",
            speaker_id="ls:9",
            confidence=0.55,
            provisional=True,
            name="Not confirmed",
        ),
        _op("a", op="assign", entry_id="line_500", speaker_id="ls:9", scope="turn"),
    ]
    (session / JOURNAL_FILENAME).write_text(
        "".join(json.dumps(op) + "\n" for op in ops)
    )
    assert rva.publish_live_speakers(store, SESSION, session_dir=session) is None
    assert store.load_document(SESSION).revision == 0


def test_publication_uses_same_chronological_undo_authority():
    from types import SimpleNamespace

    entries = [SimpleNamespace(entry_id="a", source="mic", entry_type="transcript")]
    detected = _op(
        "d",
        op="detect",
        entry_id="a",
        speaker_id="ls:1",
        confidence=1,
        name="Library Leo",
    )
    assigned = _op("a", op="assign", entry_id="a", speaker_id="ls:1", scope="turn")
    forward = _op("bad", op="undo", target_op_id="a")
    undo = _op("u", op="undo", target_op_id="a")
    restore = _op("r", op="undo", target_op_id="u")
    for ops in ([detected, forward, assigned], [detected, assigned, undo, restore]):
        names, _ = rva._live_publication_names(ops, entries)
        assert names == {"a": "Library Leo"}


def _cluster_seed(root: Path, *, proven: bool) -> tuple[RecordingDocumentStore, Path]:
    """Two sys lines in one cluster, with a human cluster name and no entry rows.

    The cluster decision predates the lines' proof (as after a legacy reprocess),
    so ``recording_voice_assign`` left no per-entry override behind.
    """
    session = root / SESSION
    session.mkdir()
    events = [
        {
            "type": "transcript",
            "text": f"cluster line {i}",
            "speaker": "orig",
            "source": "sys",
            "elapsed": float(i),
            "run_id": "run-A",
            "segment_id": "1",
            "cluster_label": "SPEAKER_00",
            "membership_proven": proven,
        }
        for i in range(2)
    ]
    (session / "transcript.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in events)
    )
    ops = [
        _op("l", op="label", speaker_id="ls:60", name="Live Lena"),
        _op("a", op="assign", entry_id="line_0", speaker_id="ls:60", scope="turn"),
    ]
    (session / JOURNAL_FILENAME).write_text("".join(json.dumps(o) + "\n" for o in ops))
    store = RecordingDocumentStore(root)
    doc = store.load_document(SESSION)
    cluster = {
        "recording_id": SESSION,
        "source_sha256": doc.source_sha256,
        "run_id": "run-A",
        "segment_id": "1",
        "cluster_label": "SPEAKER_00",
        "source": "sys",
        "remember": False,
        "provenance": "human",
        "name": "Cluster Cora",
    }
    corrections = state_at(
        doc.history_checkpoint, doc.base_revision, doc.history, doc.revision
    )
    corrections[VOICE_KEY] = metadata_correction(
        {
            "assignments": {scope_key("run-A", "1", "sys", "SPEAKER_00"): cluster},
            "entries": {},
        }
    )
    publish_metadata(store, session, doc, corrections, "cluster-first", "d", "assign")
    return store, session


def test_live_name_never_shadows_a_human_cluster_name(tmp_path):
    store, session = _cluster_seed(tmp_path, proven=True)
    assert _speakers(store)["line_0"] == "Cluster Cora"
    rva.publish_live_speakers(store, SESSION, session_dir=session)
    assert "line_0" not in store.load_document(SESSION).entry_voice_overrides
    assert _speakers(store)["line_0"] == "Cluster Cora"


def test_live_name_still_publishes_when_the_cluster_name_does_not_apply(tmp_path):
    store, session = _cluster_seed(tmp_path, proven=False)
    rva.publish_live_speakers(store, SESSION, session_dir=session)
    assert _speakers(store)["line_0"] == "Live Lena"


def _mk(root: Path, name: str) -> Path:
    (root / name).mkdir()
    return root / name


def _publish_large(root: Path, encoder_group_size: int | None):
    """Publish the 2000-line journal, optionally with the per-key (old) encoder."""
    from scarecrow import recording_document_voice_deltas as deltas

    store, session = _seed(root)
    ops = [
        _op("l", op="label", speaker_id="ls:60", name="Human Hana"),
        _op("a", op="assign", entry_id="line_0", speaker_id="ls:60", scope="following"),
        _op(
            "b",
            op="assign",
            entry_id="line_1000",
            speaker_id="ls:60",
            scope="following",
        ),
    ]
    (session / JOURNAL_FILENAME).write_text("".join(json.dumps(o) + "\n" for o in ops))
    saved = deltas.MIN_GROUP_SIZE
    if encoder_group_size:
        deltas.MIN_GROUP_SIZE = encoder_group_size
    try:
        assert rva.publish_live_speakers(store, SESSION, session_dir=session)
    finally:
        deltas.MIN_GROUP_SIZE = saved
    return store, session


def test_per_key_history_written_by_older_builds_reads_projects_and_undoes(tmp_path):
    grouped_store, _ = _publish_large(_mk(tmp_path, "new"), None)
    legacy_store, legacy_session = _publish_large(_mk(tmp_path, "old"), 10**9)
    stored = json.loads((legacy_session / "recording_document.json").read_text())
    change = stored["history"][-1]["details"]["delta"][VOICE_KEY]["value"]
    assert change["voice_delta_version"] == 1 and "groups" not in change["voice_delta"]
    new = project_recording_document(grouped_store.load_document(SESSION))
    old = project_recording_document(legacy_store.load_document(SESSION))
    for key in ("input_digest", "mapping_digest", "effective_transcript_digest"):
        assert new[key] == old[key]
    doc = legacy_store.load_document(SESSION)
    legacy_store.undo(
        SESSION,
        mutation_id="undo-old-encoding",
        target_revision=0,
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
    )
    assert legacy_store.load_document(SESSION).entry_voice_overrides == {}
