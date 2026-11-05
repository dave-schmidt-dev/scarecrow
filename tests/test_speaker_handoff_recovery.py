"""Speaker publication, durable release recovery, and failure retention."""

from __future__ import annotations

import json

import pytest

from scarecrow import recording_voice_assignments as publisher
from scarecrow.live_speaker_labels import JOURNAL_FILENAME
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.recording_effective_snapshot import effective_snapshot_for_document
from scarecrow.recording_live_publication import SelectedSummaryReleaseProof
from scarecrow.runtime_protocol import CommandName, RuntimeCommand
from tests._speaker_handoff_support import _selected_live_split_recording
from tests.test_summary_release_currency import _ReleaseOwner


@pytest.mark.parametrize(
    ("undo_exclusion", "second_turn_visible"), [(False, False), (True, True)]
)
def test_deletion_and_undo_survive_release_and_cold_reload(
    tmp_path, undo_exclusion, second_turn_visible
):
    store, session, marker, _worker, _admission, source, journal, _parent_id = (
        _selected_live_split_recording(
            tmp_path,
            exclude_second_turn=True,
            undo_exclusion=undo_exclusion,
        )
    )
    audio = (session / "audio.wav").read_bytes()

    _ReleaseOwner(marker, store).complete_postprocessing()

    current = RecordingDocumentStore(tmp_path).load_document(session.name)
    effective = effective_snapshot_for_document(current, session).to_dict()
    visible = any(
        row.get("text") == "The second turn has its own speaker."
        for row in effective["effective_transcript"]
    )
    assert visible is second_turn_visible
    assert not effective["selected_summary_stale"]
    assert (session / "transcript.jsonl").read_bytes() == source
    assert (session / JOURNAL_FILENAME).read_bytes() == journal
    assert (session / "audio.wav").read_bytes() == audio


def test_active_marker_helper_accepts_session_object_without_marker_property(
    tmp_path,
):
    from types import SimpleNamespace

    from scarecrow.recording_live_publication import active_marker_present

    session = tmp_path / "session"
    session.mkdir()
    (session / ".active").write_text("owned")
    assert active_marker_present(SimpleNamespace(session_dir=session))


def test_currency_resolver_failure_does_not_rollback_live_assignments(
    tmp_path, monkeypatch
):
    import scarecrow.recording_effective_snapshot as effective

    store, session, marker, _owner, _admission, source, journal, _parent = (
        _selected_live_split_recording(tmp_path)
    )
    original_resolve = effective._resolve_archive_transcript

    def fail_currency_resolution(*_args, **_kwargs):
        raise OSError("synthetic currency comparison failure")

    def inject_after_proof():
        monkeypatch.setattr(
            effective, "_resolve_archive_transcript", fail_currency_resolution
        )

    marker.before_release = inject_after_proof
    _ReleaseOwner(marker, store).complete_postprocessing()
    monkeypatch.setattr(effective, "_resolve_archive_transcript", original_resolve)

    current = store.load_document(session.name)
    assert current.history[-1].action == "publish_live_speakers"
    assert any(
        value.get("provenance") in {"live_detect", "human"}
        for value in current.entry_voice_overrides.values()
    )
    snapshot = effective_snapshot_for_document(current, session).to_dict()
    assert snapshot["selected_summary_stale"]
    assert (session / "transcript.jsonl").read_bytes() == source
    assert (session / JOURNAL_FILENAME).read_bytes() == journal


def test_release_without_summary_still_publishes_local_names(tmp_path):
    from tests.test_summary_release_currency import _MarkerSession
    from tests.test_summary_requests import synthetic

    store, session, _job = synthetic(tmp_path)
    source = (session / "transcript.jsonl").read_bytes()
    doc = store.load_document(session.name)
    journal = session / JOURNAL_FILENAME
    journal.write_text(
        json.dumps(
            {
                "op": "detect",
                "op_id": "no-summary-name",
                "ts": 1.0,
                "entry_id": doc.entries[0].entry_id,
                "speaker_id": "ls:1",
                "name": "Library Lee",
                "confidence": 0.9,
            }
        )
        + "\n"
    )
    journal_bytes = journal.read_bytes()

    _ReleaseOwner(_MarkerSession(session), store).complete_postprocessing()

    current = store.load_document(session.name)
    assert current.history[-1].action == "publish_live_speakers"
    assert any(
        value.get("name") == "Library Lee"
        for value in current.entry_voice_overrides.values()
    )
    assert current.summary_selection == {}
    assert (session / "transcript.jsonl").read_bytes() == source
    assert journal.read_bytes() == journal_bytes


def test_no_journal_configured_default_stays_current_without_persisting_name(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from scarecrow.native_runtime.summary_versions import prepare_pipeline_admission
    from scarecrow.recording_summary_selection import processing_summary_lease
    from scarecrow.summarizer.generation import generate_summary_version
    from tests.test_summary_release_currency import _MarkerSession
    from tests.test_summary_requests import (
        ExistingOwner,
        FakeCompletion,
        fake_pdf,
        synthetic,
    )

    store, session, job = synthetic(tmp_path)
    events = [
        {"type": "session_start", "mic_speaker_default_identity": "Configured Mic"},
        {
            "type": "transcript",
            "text": "Synthetic configured microphone line.",
            "source": "mic",
            "elapsed": 1.0,
        },
    ]
    source = "".join(json.dumps(event) + "\n" for event in events).encode()
    (session / "transcript.jsonl").write_bytes(source)
    marker = _MarkerSession(session)
    admission = prepare_pipeline_admission(
        store,
        SimpleNamespace(session_dir=session),
        job,
        context_budget=4096,
    )
    owner = ExistingOwner(FakeCompletion())
    with processing_summary_lease(SimpleNamespace(session_dir=session)):
        result = generate_summary_version(
            store,
            admission,
            owner=owner,
            select=True,
            pdf_adapter=fake_pdf,
        )
    assert result.selection == "selected"
    original = publisher.publish_live_speakers
    calls = []

    def observe(*args, **kwargs):
        calls.append(kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(publisher, "publish_live_speakers", observe)
    _ReleaseOwner(marker, store).complete_postprocessing()

    current = store.load_document(session.name)
    effective = effective_snapshot_for_document(current, session).to_dict()
    assert calls and calls[0]["require_release_proof"] is True
    assert current.entry_voice_overrides == {}
    assert effective["selected_summary_stale"] is False
    assert not (session / JOURNAL_FILENAME).exists()
    assert (session / "transcript.jsonl").read_bytes() == source


def test_cold_runtime_read_recovers_pending_release_without_regeneration(
    tmp_path, monkeypatch
):
    store, session, marker, worker, _admission, source, journal, _parent = (
        _selected_live_split_recording(tmp_path)
    )
    audio = (session / "audio.wav").read_bytes()
    initial = store.load_document(session.name)
    original_publish = publisher.publish_live_speakers
    attempts = []

    def interrupt_once(*args, **kwargs):
        attempts.append(None)
        if len(attempts) == 1:
            raise OSError("synthetic publication interruption")
        return original_publish(*args, **kwargs)

    monkeypatch.setattr(publisher, "publish_live_speakers", interrupt_once)
    _ReleaseOwner(marker, store).complete_postprocessing()
    assert not marker.active_marker_path.exists()
    assert store.load_document(session.name).revision == initial.revision
    checkpoint = json.loads((session / ".native-pipeline.json").read_text())
    assert (
        SelectedSummaryReleaseProof.from_payload(
            checkpoint.get("selected_summary_release_proof")
        )
        is not None
    )
    calls = len(worker.llm.calls)
    refresh_requests = []
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    runtime.speaker_summary_refresh.request = lambda *args: refresh_requests.append(
        args
    )
    try:
        response = runtime.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_READ,
                "cold-release-recovery",
                {"session_id": session.name},
            )
        )
        assert response.ok, response
        assert response.payload["selected_summary_stale"] is False
        current = runtime.document_store.load_document(session.name)
        assert current.revision == initial.revision + 1
        assert current.history[-1].action == "publish_live_speakers"
        assert current.entry_voice_overrides
        assert len(attempts) == 2
        assert runtime.speaker_summary_refresh.release_recovery_inflight == set()
        assert len(worker.llm.calls) == calls
        assert refresh_requests == []
        checkpoint = json.loads((session / ".native-pipeline.json").read_text())
        assert "selected_summary_release_proof" not in checkpoint
        assert (session / "transcript.jsonl").read_bytes() == source
        assert (session / JOURNAL_FILENAME).read_bytes() == journal
        assert (session / "audio.wav").read_bytes() == audio
    finally:
        runtime.shutdown()


def test_missing_release_receipt_does_not_retry_publication_or_refresh(
    tmp_path, monkeypatch
):
    store, session, marker, _worker, _admission, _source, _journal, _parent = (
        _selected_live_split_recording(tmp_path)
    )
    original_after_release = publisher.publish_live_speakers_after_release
    monkeypatch.setattr(
        publisher, "publish_live_speakers_after_release", lambda *_a, **_k: False
    )
    _ReleaseOwner(marker, store).complete_postprocessing()
    checkpoint_path = session / ".native-pipeline.json"
    checkpoint = json.loads(checkpoint_path.read_text())
    checkpoint.pop("selected_summary_release_proof", None)
    checkpoint_path.write_text(json.dumps(checkpoint))
    revision = store.load_document(session.name).revision
    monkeypatch.setattr(
        publisher,
        "publish_live_speakers_after_release",
        original_after_release,
    )
    calls = []
    original = publisher.publish_live_speakers
    monkeypatch.setattr(
        publisher,
        "publish_live_speakers",
        lambda *a, **k: (calls.append(None), original(*a, **k))[1],
    )
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    refresh_requests = []
    runtime.speaker_summary_refresh.request = lambda *args: refresh_requests.append(
        args
    )
    try:
        response = runtime.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_READ,
                "missing-proof",
                {"session_id": session.name},
            )
        )
        assert response.ok, response
        assert calls == []
        assert runtime.document_store.load_document(session.name).revision == revision
        assert refresh_requests == []
    finally:
        runtime.shutdown()


def test_foreign_receipt_cannot_rebase_but_local_names_still_publish(
    tmp_path, monkeypatch
):
    store, session, marker, _worker, _admission, source, journal, _parent = (
        _selected_live_split_recording(tmp_path)
    )
    original_after_release = publisher.publish_live_speakers_after_release
    monkeypatch.setattr(
        publisher, "publish_live_speakers_after_release", lambda *_a, **_k: False
    )
    _ReleaseOwner(marker, store).complete_postprocessing()
    checkpoint_path = session / ".native-pipeline.json"
    checkpoint = json.loads(checkpoint_path.read_text())
    proof = SelectedSummaryReleaseProof.from_payload(
        checkpoint["selected_summary_release_proof"]
    )
    assert proof is not None
    payload = proof.to_payload()
    payload["recording_id"] = "foreign-recording"
    from scarecrow.recording_document import compute_entry_digest

    payload["proof_digest"] = compute_entry_digest(
        {key: value for key, value in payload.items() if key != "proof_digest"}
    )
    checkpoint["selected_summary_release_proof"] = payload
    checkpoint_path.write_text(json.dumps(checkpoint))
    monkeypatch.setattr(
        publisher, "publish_live_speakers_after_release", original_after_release
    )
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        response = runtime.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_READ,
                "foreign-proof",
                {"session_id": session.name},
            )
        )
        assert response.ok, response
        current = runtime.document_store.load_document(session.name)
        effective = effective_snapshot_for_document(current, session).to_dict()
        assert current.history[-1].action == "publish_live_speakers"
        assert current.entry_voice_overrides
        assert effective["selected_summary_stale"] is True
        assert (session / "transcript.jsonl").read_bytes() == source
        assert (session / JOURNAL_FILENAME).read_bytes() == journal
    finally:
        runtime.shutdown()


def test_pending_receipt_does_not_rebase_after_newer_revision(tmp_path, monkeypatch):
    store, session, marker, _worker, _admission, _source, _journal, _parent = (
        _selected_live_split_recording(tmp_path)
    )
    original_after_release = publisher.publish_live_speakers_after_release
    monkeypatch.setattr(
        publisher, "publish_live_speakers_after_release", lambda *_a, **_k: False
    )
    _ReleaseOwner(marker, store).complete_postprocessing()
    checkpoint_path = session / ".native-pipeline.json"
    checkpoint = json.loads(checkpoint_path.read_text())
    selection = checkpoint["selected_summary_release_proof"]
    doc = store.load_document(session.name)
    store.select_summary_version(
        session.name,
        doc.summary_selection["version_id"],
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        mutation_id="newer-summary-selection",
    )
    newer = store.load_document(session.name)
    selection_before = dict(newer.summary_selection)
    checkpoint["selected_summary_release_proof"] = selection
    checkpoint_path.write_text(json.dumps(checkpoint))
    monkeypatch.setattr(
        publisher,
        "publish_live_speakers_after_release",
        original_after_release,
    )
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        response = runtime.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_READ, "stale-proof", {"session_id": session.name}
            )
        )
        assert response.ok, response
        current = runtime.document_store.load_document(session.name)
        assert current.revision == newer.revision + 1  # local journal names may publish
        assert current.summary_selection == selection_before
        assert response.payload["selected_summary_stale"] is True
    finally:
        runtime.shutdown()


def test_replayed_receipt_cannot_bless_newer_text_edit(tmp_path):
    from scarecrow.recording_document import RecordingEntryEdit

    store, session, marker, _worker, _admission, source, journal, _parent = (
        _selected_live_split_recording(tmp_path)
    )
    audio = (session / "audio.wav").read_bytes()
    checkpoint_path = session / ".native-pipeline.json"
    captured = {}

    def capture_proof_before_release():
        checkpoint = json.loads(checkpoint_path.read_text())
        captured["proof"] = checkpoint["selected_summary_release_proof"]

    marker.before_release = capture_proof_before_release
    _ReleaseOwner(marker, store).complete_postprocessing()
    assert "proof" in captured
    published = store.load_document(session.name)
    assert not effective_snapshot_for_document(published, session).to_dict()[
        "selected_summary_stale"
    ]

    store.apply_edits(
        session.name,
        mutation_id="newer-human-text",
        expected_revision=published.revision,
        expected_source_sha256=published.source_sha256,
        edits=[
            RecordingEntryEdit(
                published.entries[0].entry_id,
                expected_digest=published.entries[0].source_digest,
                text="Changed by the owner after release.",
            )
        ],
    )
    edited = store.load_document(session.name)
    selected_currency = edited.summary_selection["current_input_digest"]
    checkpoint = json.loads(checkpoint_path.read_text())
    checkpoint["selected_summary_release_proof"] = captured["proof"]
    checkpoint_path.write_text(json.dumps(checkpoint))

    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        response = runtime.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_READ,
                "replayed-proof-after-edit",
                {"session_id": session.name},
            )
        )
        assert response.ok, response
        current = runtime.document_store.load_document(session.name)
        assert current.revision == edited.revision
        assert current.summary_selection["current_input_digest"] == selected_currency
        assert response.payload["selected_summary_stale"] is True
        assert current.entries[0].text == "Changed by the owner after release."
        assert "selected_summary_release_proof" not in json.loads(
            checkpoint_path.read_text()
        )
        assert (session / "transcript.jsonl").read_bytes() == source
        assert (session / JOURNAL_FILENAME).read_bytes() == journal
        assert (session / "audio.wav").read_bytes() == audio
    finally:
        runtime.shutdown()


def test_late_unavailable_journal_keeps_receipt_for_later_public_read(
    tmp_path, monkeypatch
):
    from scarecrow import live_speaker_journal_reads as journal_reads
    from scarecrow import recording_live_publication as release
    from scarecrow.live_speaker_journal_reads import JournalUnavailable

    store, session, marker, worker, _admission, _source, _journal, _parent = (
        _selected_live_split_recording(tmp_path)
    )
    initial = store.load_document(session.name)
    original_reader = journal_reads.read_journal_strict
    original_inputs = release._handoff_inputs
    reader_calls = []
    failed_reads = []

    def inject_second_read_failure():
        proof = release.load_selected_summary_release_proof(session)
        assert proof is not None

        def fail_second_read(path, validate):
            reader_calls.append(None)
            if len(reader_calls) == 2:
                failed_reads.append(None)
                raise JournalUnavailable("synthetic second-read interruption")
            return original_reader(path, validate)

        monkeypatch.setattr(journal_reads, "read_journal_strict", fail_second_read)
        monkeypatch.setattr(
            release,
            "_handoff_inputs",
            lambda _session: (
                proof.journal_present,
                proof.journal_digest,
                proof.configured_default_identity,
            ),
        )

    marker.before_release = inject_second_read_failure
    _ReleaseOwner(marker, store).complete_postprocessing()
    assert len(reader_calls) >= 2
    assert len(failed_reads) == 1
    assert store.load_document(session.name).revision == initial.revision
    checkpoint = json.loads((session / ".native-pipeline.json").read_text())
    assert (
        SelectedSummaryReleaseProof.from_payload(
            checkpoint.get("selected_summary_release_proof")
        )
        is not None
    )

    monkeypatch.setattr(journal_reads, "read_journal_strict", original_reader)
    monkeypatch.setattr(release, "_handoff_inputs", original_inputs)
    original_publish = publisher.publish_live_speakers
    recovery_attempts = []

    def interrupt_first_recovery(*args, **kwargs):
        recovery_attempts.append(None)
        if len(recovery_attempts) == 1:
            raise OSError("synthetic transient recovery interruption")
        return original_publish(*args, **kwargs)

    monkeypatch.setattr(publisher, "publish_live_speakers", interrupt_first_recovery)
    calls = len(worker.llm.calls)
    refresh_requests = []
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    runtime.speaker_summary_refresh.request = lambda *args: refresh_requests.append(
        args
    )
    try:
        first = runtime.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_READ,
                "transient-recovery-failure",
                {"session_id": session.name},
            )
        )
        assert first.ok, first
        assert (
            runtime.document_store.load_document(session.name).revision
            == initial.revision
        )
        checkpoint = json.loads((session / ".native-pipeline.json").read_text())
        assert "selected_summary_release_proof" in checkpoint

        second = runtime.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_READ,
                "recovery-retry",
                {"session_id": session.name},
            )
        )
        assert second.ok, second
        current = runtime.document_store.load_document(session.name)
        assert current.revision == initial.revision + 1
        assert current.history[-1].action == "publish_live_speakers"
        assert second.payload["selected_summary_stale"] is False
        assert len(recovery_attempts) == 2
        assert len(worker.llm.calls) == calls
        assert refresh_requests == []
        checkpoint = json.loads((session / ".native-pipeline.json").read_text())
        assert "selected_summary_release_proof" not in checkpoint
    finally:
        runtime.shutdown()


def test_release_proof_persistence_failure_retains_terminal_ownership(
    tmp_path, monkeypatch
):
    from scarecrow import recording_live_publication as release

    store, session, marker, _worker, _admission, _source, _journal, _parent = (
        _selected_live_split_recording(tmp_path)
    )
    owner = _ReleaseOwner(marker, store)
    original_publish = publisher.publish_live_speakers_after_release
    publication_calls = []

    def observe_publication(*args, **kwargs):
        publication_calls.append(None)
        return original_publish(*args, **kwargs)

    def fail_persistence(*_args, **_kwargs):
        raise OSError("synthetic durable proof write failure")

    monkeypatch.setattr(
        release, "persist_selected_summary_release_proof", fail_persistence
    )
    monkeypatch.setattr(
        publisher, "publish_live_speakers_after_release", observe_publication
    )

    with pytest.raises(AssertionError, match="unexpected terminal failure"):
        owner.complete_postprocessing()

    assert isinstance(owner._terminal_error, OSError)
    assert owner.post_processing_pending
    assert marker.active_marker_path.exists()
    assert publication_calls == []
    assert (
        store.load_document(session.name).history[-1].action != "publish_live_speakers"
    )


@pytest.mark.parametrize("kind", ["malformed", "symlink", "cleanup-failure"])
def test_summaryless_release_preserves_unusable_optional_checkpoint(
    tmp_path, monkeypatch, kind
):
    from scarecrow.native_runtime import summary_admission
    from tests.test_summary_release_currency import _MarkerSession
    from tests.test_summary_requests import synthetic

    store, session, _job = synthetic(tmp_path)
    doc = store.load_document(session.name)
    journal = session / JOURNAL_FILENAME
    journal.write_text(
        json.dumps(
            {
                "op": "detect",
                "op_id": "optional-checkpoint-name",
                "ts": 1.0,
                "entry_id": doc.entries[0].entry_id,
                "speaker_id": "ls:1",
                "name": "Library Lee",
                "confidence": 0.9,
            }
        )
        + "\n"
    )
    checkpoint = session / ".native-pipeline.json"
    original = b"{malformed optional checkpoint"
    if kind == "symlink":
        target = session / "original-checkpoint"
        target.write_bytes(original)
        checkpoint.symlink_to(target)
    else:
        if kind == "cleanup-failure":
            original = json.dumps(
                {"version": 2, "selected_summary_release_proof": {"old": "receipt"}}
            ).encode()

            def refuse_cleanup(*_args, **_kwargs):
                raise OSError("synthetic optional cleanup failure")

            monkeypatch.setattr(summary_admission, "atomic_json", refuse_cleanup)
        checkpoint.write_bytes(original)
    marker = _MarkerSession(session)

    _ReleaseOwner(marker, store).complete_postprocessing()

    assert not marker.active_marker_path.exists()
    assert checkpoint.read_bytes() == original
    assert checkpoint.is_symlink() is (kind == "symlink")
    current = store.load_document(session.name)
    assert current.summary_selection == {}
    assert any(
        value.get("name") == "Library Lee"
        for value in current.entry_voice_overrides.values()
    )
