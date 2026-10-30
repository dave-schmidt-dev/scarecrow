"""Mixed speaker exclusion cache and observability regressions."""

from __future__ import annotations

import json


def test_mixed_exclusion_cache_reuses_then_invalidates_source_document(
    tmp_path, monkeypatch
):
    from scarecrow.recording_document import RECORDING_DOCUMENT_FILENAME
    from scarecrow.recording_document_store import RecordingDocumentStore
    from scarecrow.recording_speaker_splits import (
        MixedClusterExclusionCache,
        cluster_is_mixed_excluded,
    )

    session = tmp_path / "synthetic"
    session.mkdir()
    event = {
        "type": "transcript",
        "text": "synthetic speaker",
        "source": "sys",
        "run_id": "run-1",
        "segment_id": "1",
        "cluster_label": "cluster-a",
        "membership_proven": True,
    }
    (session / "transcript.jsonl").write_text(json.dumps(event) + "\n")
    store = RecordingDocumentStore(tmp_path)
    document = store.load_document(session.name)
    reads = []
    load_document = RecordingDocumentStore.load_document

    def counted_load(self, recording_id):
        reads.append(recording_id)
        return load_document(self, recording_id)

    monkeypatch.setattr(RecordingDocumentStore, "load_document", counted_load)
    cache = MixedClusterExclusionCache()
    assert not cluster_is_mixed_excluded(
        session, "run-1", "1", "sys", "cluster-a", cache=cache
    )
    assert not cluster_is_mixed_excluded(
        session, "run-1", "1", "sys", "cluster-a", cache=cache
    )
    assert reads == ["synthetic"]

    store.exclude_mixed_speaker_cluster(
        session.name,
        run_id="run-1",
        segment_id="1",
        source="sys",
        cluster_label="cluster-a",
        expected_revision=document.revision,
        expected_source_sha256=document.source_sha256,
        mutation_id="mixed-exclusion",
    )
    reads_after_edit = len(reads)
    assert cluster_is_mixed_excluded(
        session, "run-1", "1", "sys", "cluster-a", cache=cache
    )
    assert len(reads) == reads_after_edit + 1
    assert cluster_is_mixed_excluded(
        session, "run-1", "1", "sys", "cluster-a", cache=cache
    )
    assert len(reads) == reads_after_edit + 1

    next_run_cache = MixedClusterExclusionCache()
    reads_before_new_run = len(reads)
    assert cluster_is_mixed_excluded(
        session, "run-1", "1", "sys", "cluster-a", cache=next_run_cache
    )
    assert len(reads) == reads_before_new_run + 1

    event["text"] = "source changed after split"
    (session / "transcript.jsonl").write_text(json.dumps(event) + "\n")
    assert cluster_is_mixed_excluded(
        session, "run-1", "1", "sys", "cluster-a", cache=next_run_cache
    )

    (session / RECORDING_DOCUMENT_FILENAME).write_text("not a valid document")
    assert cluster_is_mixed_excluded(
        session, "run-1", "1", "sys", "cluster-a", cache=next_run_cache
    )
    assert next_run_cache.unverifiable_sessions == {session.absolute()}


def test_calibration_reports_unverifiable_recording_count(
    tmp_path, monkeypatch, capsys
):
    from scarecrow.speaker_bootstrap import calibration as calibration_module

    def collect_unverifiable(_recordings_dir, *, exclusion_cache):
        exclusion_cache.unverifiable_sessions.add(tmp_path / "private-recording-name")
        return [], 0

    monkeypatch.setattr(
        calibration_module.calibration_collect,
        "collect_labeled_embeddings",
        collect_unverifiable,
    )
    report = calibration_module.run_calibration(tmp_path, None, dry_run=True)

    assert any("1 recording" in warning for warning in report.warnings)
    assert any(
        "metadata could not be verified" in warning for warning in report.warnings
    )
    output = capsys.readouterr().out
    assert "skipped speaker data from 1 recording" in output.lower()
    assert "private-recording-name" not in output
