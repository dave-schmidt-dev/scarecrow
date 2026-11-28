"""Document proof must stay current for every page of a saved clip."""

from scarecrow.managed_voice_evidence import ManagedVoiceEvidence
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.runtime_protocol import CommandName, RuntimeErrorCode
from tests._managed_voice_evidence_fixture import seed_voice_evidence_recording
from tests.test_voice_clip_transport import fixture_runtime, response, send


def _edit_passage(runtime, recording_id, entry_id, mutation_id):
    document = runtime.document_store.load_document(recording_id)
    entry = next(row for row in document.entries if row.entry_id == entry_id)
    runtime.document_store.apply_edits(
        recording_id,
        mutation_id=mutation_id,
        expected_revision=document.revision,
        expected_source_sha256=document.source_sha256,
        edits=[
            {
                "entry_id": entry.entry_id,
                "expected_digest": entry.source_digest,
                "text": "changed after clip open",
            }
        ],
    )


def _first_page(runtime, request_id, opened):
    return response(
        send(
            runtime,
            CommandName.VOICE_CLIP_PAGE,
            {
                "clip_request_id": request_id,
                "offset": 0,
                "cursor": opened.payload["cursor"],
            },
            f"{request_id}-page-after-edit",
        )
    )


def test_document_edit_after_open_revokes_legacy_clip_pages(tmp_path):
    runtime, payload, _span, _calls = fixture_runtime(tmp_path)
    try:
        opened = response(send(runtime, CommandName.VOICE_CLIP_OPEN, payload))
        assert opened.ok

        _edit_passage(
            runtime,
            payload["recording_id"],
            payload["entry_id"],
            "edit-after-open",
        )
        stale = _first_page(runtime, "open", opened)
        assert stale.error_code == RuntimeErrorCode.STALE
        assert runtime._default_voice_clip_owner._producer is None
    finally:
        runtime.shutdown()


def test_saved_reference_page_rejects_changed_document_proof(tmp_path):
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    _store, _seed_evidence, person_id, recording_id, entry_id = (
        seed_voice_evidence_recording(tmp_path, recording_id="clip-proof-stale")
    )
    evidence = ManagedVoiceEvidence(runtime.document_store)
    document = runtime.document_store.load_document(recording_id)
    evidence.bind_passage(
        recording_id,
        entry_id,
        person_id,
        expected_revision=document.revision,
        confirmed=True,
    )
    resolved = evidence.resolve(recording_id, entry_id)
    reference_id = "synthetic-reference"

    class SavedReference:
        def has_person(self, candidate):
            return candidate == person_id

        def locator_binding(self, candidate_person, candidate_reference):
            if candidate_person == person_id and candidate_reference == reference_id:
                return resolved.locator
            return None

        def reference_owns_locator(
            self, candidate_person, candidate_reference, locator
        ):
            return (
                candidate_person == person_id
                and candidate_reference == reference_id
                and locator == resolved.locator
            )

    runtime._voice_reference_lifecycle = SavedReference()
    runtime._managed_voice_evidence = evidence
    try:
        opened = response(
            send(
                runtime,
                CommandName.VOICE_CLIP_OPEN,
                {"person_id": person_id, "reference_id": reference_id},
                "reference-open",
            )
        )
        assert opened.ok

        _edit_passage(runtime, recording_id, entry_id, "edit-after-reference-open")
        stale = _first_page(runtime, "reference-open", opened)
        assert stale.error_code == RuntimeErrorCode.STALE
        assert runtime._default_voice_clip_owner._producer is None
    finally:
        runtime.shutdown()
