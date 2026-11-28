"""Synthetic-only runtime/cache/cursor cancellation and identity regressions."""

import base64
import hashlib
import json
import threading
from dataclasses import replace

import numpy as np
import pytest
import soundfile as sf

from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.native_runtime.voices import SyntheticSourceSpan
from scarecrow.runtime_protocol import CommandName, RuntimeCommand, RuntimeErrorCode
from scarecrow.voice_clip_transport import PageManifest, PCMPage, PCMPageAssembler
from scarecrow.voice_excerpt_audio import PCMMetadata


def fixture_runtime(tmp_path, *, provider_hook=None, clock=None):
    """Generate synthetic tone/span fixtures, never open user recordings."""
    session = tmp_path / "fixture"
    session.mkdir()
    (session / "transcript.jsonl").write_text(
        json.dumps({"type": "transcript", "text": "synthetic"}) + "\n"
    )
    path = tmp_path / "synthetic.flac"
    frames = np.linspace(-0.1, 0.1, 24000, dtype=np.float32)
    sf.write(path, np.column_stack((frames, -frames)), 16000, format="FLAC")
    span = SyntheticSourceSpan(
        path, hashlib.sha256(path.read_bytes()).hexdigest(), 17, 20000
    )
    calls = []

    def provider(snapshot, entry):
        calls.append((snapshot, entry))
        return provider_hook(span) if provider_hook else span

    kwargs = {"recordings_root": tmp_path, "voice_clip_test_provider": provider}
    if clock:
        kwargs["voice_clip_clock"] = clock
    runtime = RuntimeCoordinator(**kwargs)
    doc = runtime.document_store.load_document(session.name)
    snapshot = runtime.document_store.snapshot_for_job(session.name, doc.revision)
    payload = {
        "recording_id": session.name,
        "entry_id": doc.entries[0].entry_id,
        "expected_revision": doc.revision,
        "expected_source_sha256": doc.source_sha256,
        "snapshot_digest": snapshot.projection_digest,
    }
    return runtime, payload, span, calls


def send(runtime, name, payload, request="open", **kwargs):
    return runtime.dispatch_operation(RuntimeCommand(name, request, payload), **kwargs)


def response(handle):
    return handle.wait(2).response


def test_runtime_exact_pages_and_manifest_bindings(tmp_path):
    runtime, payload, span, calls = fixture_runtime(tmp_path)
    try:
        opened = response(send(runtime, CommandName.VOICE_CLIP_OPEN, payload))
        assert opened.ok and opened.request_id == "open"
        value = opened.payload["manifest"]
        manifest = PageManifest(PCMMetadata(**value.pop("pcm")), **value)
        assert manifest.source_digest == span.artifact_sha256
        assert manifest.snapshot_digest == payload["snapshot_digest"]
        assert manifest.request_id == "open" and len(manifest.request_digest) == 64
        assembler = PCMPageAssembler(manifest)
        cursor, offset = opened.payload["cursor"], 0
        while offset < manifest.pcm.total_bytes:
            page_response = response(
                send(
                    runtime,
                    CommandName.VOICE_CLIP_PAGE,
                    {"clip_request_id": "open", "offset": offset, "cursor": cursor},
                    "page",
                )
            )
            assert page_response.ok
            value = dict(page_response.payload)
            complete = value.pop("complete")
            value.pop("clip_request_id")
            value["data"] = base64.b64decode(value["data"], validate=True)
            page = PCMPage(**value)
            assert len(page.data) <= 65536 and len(page.data) % 8 == 0
            assembler.accept(page)
            offset += len(page.data)
            cursor = page.next_cursor
            assert complete == (offset == manifest.pcm.total_bytes)
        pcm = assembler.finish()
        from scarecrow.voice_excerpt_audio import decode_source_span

        assert pcm == decode_source_span(span.path, start_frame=17, frame_count=20000)
        assert len(calls) == 1 and runtime.lifecycle.active is None
        assert (
            response(
                send(runtime, CommandName.VOICE_CLIP_OPEN, payload, "busy")
            ).error_code
            == RuntimeErrorCode.BUSY
        )
        for changes in (
            {"request_id": "other"},
            {"source_digest": "0" * 64},
            {"snapshot_digest": "0" * 64},
            {"request_digest": "0" * 64},
        ):
            assert replace(manifest, **changes).cursor(0) != manifest.cursor(0)
    finally:
        runtime.shutdown()


def test_cancel_pending_open_is_direct_terminal_and_late_decode_discarded(tmp_path):
    entered, release = threading.Event(), threading.Event()

    def block(span):
        entered.set()
        assert release.wait(2)
        return span

    runtime, payload, _, _ = fixture_runtime(tmp_path, provider_hook=block)
    owner = runtime.create_voice_clip_owner()
    try:
        handle = send(
            runtime, CommandName.VOICE_CLIP_OPEN, payload, voice_clip_owner=owner
        )
        assert entered.wait(1)
        assert not handle.done and runtime.lifecycle.active is None
        busy = response(
            send(
                runtime,
                CommandName.VOICE_CLIP_OPEN,
                payload,
                "busy",
                voice_clip_owner=owner,
            )
        )
        assert busy.error_code == RuntimeErrorCode.BUSY
        cancelled = send(
            runtime,
            CommandName.VOICE_CLIP_CANCEL,
            {"clip_request_id": "open"},
            "cancel",
            voice_clip_owner=owner,
        )
        assert cancelled.done and response(cancelled).payload["cancelled"]
        assert handle.done and response(handle).error_code == RuntimeErrorCode.STALE
        assert (
            response(
                send(
                    runtime,
                    CommandName.VOICE_CLIP_CANCEL,
                    {"clip_request_id": "open"},
                    "again",
                    voice_clip_owner=owner,
                )
            ).payload["cancelled"]
            is False
        )
        release.set()
        runtime._archive_executor.submit(lambda: None).result(2)
        assert owner._producer is None
        runtime._voice_clip_test_provider = lambda snapshot, entry: fixture_span
        fixture_span = fixture_runtime_span(runtime, tmp_path)
        newer = response(
            send(
                runtime,
                CommandName.VOICE_CLIP_OPEN,
                payload,
                "new",
                voice_clip_owner=owner,
            )
        )
        assert newer.ok
        assert (
            response(
                send(
                    runtime,
                    CommandName.VOICE_CLIP_PAGE,
                    {
                        "clip_request_id": "open",
                        "offset": 0,
                        "cursor": newer.payload["cursor"],
                    },
                    "old",
                    voice_clip_owner=owner,
                )
            ).error_code
            == RuntimeErrorCode.STALE
        )
    finally:
        release.set()
        runtime.release_voice_clip_owner(owner)
        runtime.shutdown()


def fixture_runtime_span(runtime, tmp_path):
    """Return the same explicitly generated synthetic artifact span."""
    path = tmp_path / "synthetic.flac"
    return SyntheticSourceSpan(
        path, hashlib.sha256(path.read_bytes()).hexdigest(), 17, 20000
    )


def test_deadline_releases_pending_and_cached_bytes(tmp_path):
    now = [100.0]
    entered, release = threading.Event(), threading.Event()

    def block(span):
        entered.set()
        assert release.wait(2)
        return span

    runtime, payload, span, _ = fixture_runtime(
        tmp_path, provider_hook=block, clock=lambda: now[0]
    )
    owner = runtime.create_voice_clip_owner()
    try:
        handle = send(
            runtime,
            CommandName.VOICE_CLIP_OPEN,
            payload,
            # The open re-checks its deadline just before the provider, so a
            # deadline shorter than worker startup under load never enters it.
            deadline=0.5,
            voice_clip_owner=owner,
        )
        assert entered.wait(5)
        assert response(handle).error_code == RuntimeErrorCode.TIMEOUT
        release.set()
        runtime._voice_clip_test_provider = lambda snapshot, entry: span
        opened = response(
            send(
                runtime,
                CommandName.VOICE_CLIP_OPEN,
                payload,
                "new",
                voice_clip_owner=owner,
            )
        )
        assert opened.ok
        now[0] += 31
        expired = response(
            send(
                runtime,
                CommandName.VOICE_CLIP_PAGE,
                {
                    "clip_request_id": "new",
                    "offset": 0,
                    "cursor": opened.payload["cursor"],
                },
                "page",
                voice_clip_owner=owner,
            )
        )
        assert (
            expired.error_code == RuntimeErrorCode.TIMEOUT and owner._producer is None
        )
    finally:
        release.set()
        runtime.release_voice_clip_owner(owner)
        runtime.shutdown()


@pytest.mark.parametrize(
    "change",
    [
        {"expected_revision": True},
        {"expected_source_sha256": "bad"},
        {"snapshot_digest": "bad"},
        {"path": "private.wav"},
        {"start_frame": 1},
        {"production": True},
        {"recording_id": "x" * 129},
    ],
)
def test_open_rejects_malformed_or_caller_source_activation(tmp_path, change):
    runtime, payload, _, calls = fixture_runtime(tmp_path)
    try:
        result = response(
            send(runtime, CommandName.VOICE_CLIP_OPEN, {**payload, **change})
        )
        assert result.error_code == RuntimeErrorCode.DOCUMENT_VALIDATION
        assert not calls and runtime._default_voice_clip_owner._producer is None
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("field", ["expected_source_sha256", "snapshot_digest"])
def test_stale_guard_refuses_before_provider(tmp_path, field):
    runtime, payload, _, calls = fixture_runtime(tmp_path)
    try:
        result = response(
            send(runtime, CommandName.VOICE_CLIP_OPEN, {**payload, field: "0" * 64})
        )
        assert result.error_code == RuntimeErrorCode.STALE and not calls
    finally:
        runtime.shutdown()


def test_production_unavailable_and_shutdown_owner_cleanup(tmp_path):
    runtime, payload, _, calls = fixture_runtime(tmp_path)
    runtime._voice_clip_test_provider = None
    try:
        result = response(send(runtime, CommandName.VOICE_CLIP_OPEN, payload))
        assert result.error_code == RuntimeErrorCode.UNAVAILABLE and not calls
        assert runtime._default_voice_clip_owner._ticket is None
        owner = runtime.create_voice_clip_owner()
        runtime.shutdown_voice_clips()
        assert owner._closed and owner._producer is None
    finally:
        runtime.shutdown()


def test_runtime_reuses_one_reference_lifecycle_and_evidence_service(tmp_path):
    runtime, _payload, _span, _calls = fixture_runtime(tmp_path)
    try:
        lifecycle = runtime._get_reference_lifecycle()
        evidence = runtime._get_managed_voice_evidence()
        assert runtime._get_reference_lifecycle() is lifecycle
        assert runtime._get_managed_voice_evidence() is evidence
        assert evidence.lifecycle is lifecycle
        assert lifecycle._evidence is evidence
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("field", ["person_id", "reference_id"])
def test_reference_open_rejects_invalid_utf8_identity(tmp_path, field):
    runtime, _payload, _span, calls = fixture_runtime(tmp_path)
    try:
        intent = {"person_id": "person", "reference_id": "reference"}
        intent[field] = "\ud800"
        result = response(send(runtime, CommandName.VOICE_CLIP_OPEN, intent))
        assert result.error_code == RuntimeErrorCode.DOCUMENT_VALIDATION
        assert not calls
    finally:
        runtime.shutdown()


def test_connection_owners_cursors_and_cancel_are_isolated(tmp_path):
    runtime, payload, _, _ = fixture_runtime(tmp_path)
    left, right = runtime.create_voice_clip_owner(), runtime.create_voice_clip_owner()
    try:
        a = response(
            send(
                runtime,
                CommandName.VOICE_CLIP_OPEN,
                payload,
                "left",
                voice_clip_owner=left,
            )
        )
        b = response(
            send(
                runtime,
                CommandName.VOICE_CLIP_OPEN,
                payload,
                "right",
                voice_clip_owner=right,
            )
        )
        assert a.ok and b.ok and a.payload["cursor"] != b.payload["cursor"]
        wrong = response(
            send(
                runtime,
                CommandName.VOICE_CLIP_PAGE,
                {
                    "clip_request_id": "right",
                    "offset": 0,
                    "cursor": a.payload["cursor"],
                },
                "page",
                voice_clip_owner=right,
            )
        )
        assert wrong.error_code == RuntimeErrorCode.DOCUMENT_VALIDATION
        assert (
            response(
                send(
                    runtime,
                    CommandName.VOICE_CLIP_CANCEL,
                    {"clip_request_id": "left"},
                    "cancel",
                    voice_clip_owner=right,
                )
            ).payload["cancelled"]
            is False
        )
        runtime.release_voice_clip_owner(left)
        assert left._producer is None and right._producer is not None
    finally:
        runtime.release_voice_clip_owner(left)
        runtime.release_voice_clip_owner(right)
        runtime.shutdown()


def test_source_artifact_mutation_refuses_publication(tmp_path):
    runtime, payload, span, _ = fixture_runtime(tmp_path)
    span.path.write_bytes(span.path.read_bytes() + b"changed")
    try:
        result = response(send(runtime, CommandName.VOICE_CLIP_OPEN, payload))
        assert result.error_code == RuntimeErrorCode.STALE
        assert runtime._default_voice_clip_owner._producer is None
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("fault", ["offset", "cursor", "request", "type"])
def test_invalid_page_preserves_cache_for_exact_retry(tmp_path, fault):
    runtime, payload, _, _ = fixture_runtime(tmp_path)
    try:
        opened = response(send(runtime, CommandName.VOICE_CLIP_OPEN, payload))
        valid = {
            "clip_request_id": "open",
            "offset": 0,
            "cursor": opened.payload["cursor"],
        }
        changes = {
            "offset": {"offset": 8},
            "cursor": {"cursor": "0" * 64},
            "request": {"clip_request_id": "other"},
            "type": {"offset": True},
        }
        bad = response(
            send(
                runtime, CommandName.VOICE_CLIP_PAGE, {**valid, **changes[fault]}, "bad"
            )
        )
        assert not bad.ok
        assert response(send(runtime, CommandName.VOICE_CLIP_PAGE, valid, "good")).ok
    finally:
        runtime.shutdown()


def test_archive_queue_refusal_releases_open_reservation(tmp_path):
    runtime, payload, _, calls = fixture_runtime(tmp_path)
    original = runtime._archive_executor

    class FullExecutor:
        def submit(self, _run):
            raise RuntimeError("archive executor queue full")

    try:
        runtime._archive_executor = FullExecutor()
        refused = response(send(runtime, CommandName.VOICE_CLIP_OPEN, payload))
        assert refused.error_code == RuntimeErrorCode.BUSY and not calls
        assert runtime._default_voice_clip_owner._ticket is None
        runtime._archive_executor = original
        assert response(send(runtime, CommandName.VOICE_CLIP_OPEN, payload, "retry")).ok
    finally:
        runtime._archive_executor = original
        runtime.shutdown()


def test_edit_during_decode_fences_snapshot_publication(tmp_path):
    entered, release = threading.Event(), threading.Event()

    def block(span):
        entered.set()
        assert release.wait(2)
        return span

    runtime, payload, _, _ = fixture_runtime(tmp_path, provider_hook=block)
    try:
        handle = send(runtime, CommandName.VOICE_CLIP_OPEN, payload)
        assert entered.wait(1)
        doc = runtime.document_store.load_document("fixture")
        entry = doc.entries[0]
        runtime.document_store.apply_edits(
            "fixture",
            mutation_id="edit",
            expected_revision=doc.revision,
            expected_source_sha256=doc.source_sha256,
            edits=[
                {
                    "entry_id": entry.entry_id,
                    "expected_digest": entry.source_digest,
                    "text": "changed",
                }
            ],
        )
        release.set()
        assert response(handle).error_code == RuntimeErrorCode.STALE
        assert runtime._default_voice_clip_owner._producer is None
    finally:
        release.set()
        runtime.shutdown()


def test_reused_request_id_is_fenced_by_connection_and_generation(tmp_path):
    runtime, payload, _, _ = fixture_runtime(tmp_path)
    left, right = runtime.create_voice_clip_owner(), runtime.create_voice_clip_owner()
    try:
        first = response(
            send(runtime, CommandName.VOICE_CLIP_OPEN, payload, voice_clip_owner=left)
        )
        peer = response(
            send(runtime, CommandName.VOICE_CLIP_OPEN, payload, voice_clip_owner=right)
        )
        assert first.payload["cursor"] != peer.payload["cursor"]
        response(
            send(
                runtime,
                CommandName.VOICE_CLIP_CANCEL,
                {"clip_request_id": "open"},
                "cancel",
                voice_clip_owner=left,
            )
        )
        replacement = response(
            send(runtime, CommandName.VOICE_CLIP_OPEN, payload, voice_clip_owner=left)
        )
        assert first.payload["cursor"] != replacement.payload["cursor"]
        for foreign in (first, peer):
            stale = response(
                send(
                    runtime,
                    CommandName.VOICE_CLIP_PAGE,
                    {
                        "clip_request_id": "open",
                        "offset": 0,
                        "cursor": foreign.payload["cursor"],
                    },
                    "page",
                    voice_clip_owner=left,
                )
            )
            assert not stale.ok
    finally:
        runtime.release_voice_clip_owner(left)
        runtime.release_voice_clip_owner(right)
        runtime.shutdown()


def test_saved_reference_open_resolves_current_exact_passage_and_pages_it(tmp_path):
    from scarecrow.managed_voice_evidence import ManagedVoiceEvidence
    from tests._managed_voice_evidence_fixture import seed_voice_evidence_recording

    calls = []
    runtime = RuntimeCoordinator(
        recordings_root=tmp_path,
        voice_clip_test_provider=lambda *_args: calls.append("legacy-provider"),
    )
    _store, _seed_evidence, person_id, recording_id, entry_id = (
        seed_voice_evidence_recording(tmp_path, recording_id="clip-evidence")
    )
    evidence = ManagedVoiceEvidence(runtime.document_store)
    document = runtime.document_store.load_document(recording_id)
    binding = evidence.bind_passage(
        recording_id,
        entry_id,
        person_id,
        expected_revision=document.revision,
        confirmed=True,
    )
    assert binding["bound"]
    resolved = evidence.resolve(recording_id, entry_id)
    reference_id = "synthetic-reference"

    class SavedReference:
        current = True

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
                self.current
                and candidate_person == person_id
                and candidate_reference == reference_id
                and locator == resolved.locator
            )

        def locator(self, candidate_person, candidate_reference):
            if self.reference_owns_locator(
                candidate_person, candidate_reference, resolved.locator
            ):
                return resolved.locator
            return None

    saved_reference = SavedReference()
    runtime._voice_reference_lifecycle = saved_reference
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
        assert opened.payload["person_id"] == person_id
        assert opened.payload["reference_id"] == reference_id
        manifest_value = dict(opened.payload["manifest"])
        manifest = PageManifest(
            PCMMetadata(**manifest_value.pop("pcm")), **manifest_value
        )
        assert manifest.snapshot_digest == resolved.evidence_digest
        assert manifest.source_digest == resolved.source_audio_sha256
        assert len(manifest.request_digest) == 64
        assembler = PCMPageAssembler(manifest)
        cursor, offset = opened.payload["cursor"], 0
        while offset < manifest.pcm.total_bytes:
            page_response = response(
                send(
                    runtime,
                    CommandName.VOICE_CLIP_PAGE,
                    {
                        "clip_request_id": "reference-open",
                        "offset": offset,
                        "cursor": cursor,
                    },
                    f"reference-page-{offset}",
                )
            )
            assert page_response.ok
            value = dict(page_response.payload)
            value.pop("complete")
            value.pop("clip_request_id")
            value["data"] = base64.b64decode(value["data"], validate=True)
            page = PCMPage(**value)
            assert len(page.data) <= 65536
            assembler.accept(page)
            offset += len(page.data)
            cursor = page.next_cursor
        assert assembler.finish() == resolved.canonical_pcm
        assert calls == []

        response(
            send(
                runtime,
                CommandName.VOICE_CLIP_CANCEL,
                {"clip_request_id": "reference-open"},
                "reference-cancel",
            )
        )

        replacement = response(
            send(
                runtime,
                CommandName.VOICE_CLIP_OPEN,
                {"person_id": person_id, "reference_id": reference_id},
                "reference-replacement",
            )
        )
        assert replacement.ok
        saved_reference.current = False
        removed_page = response(
            send(
                runtime,
                CommandName.VOICE_CLIP_PAGE,
                {
                    "clip_request_id": "reference-replacement",
                    "offset": 0,
                    "cursor": replacement.payload["cursor"],
                },
                "reference-removed-page",
            )
        )
        assert removed_page.error_code == RuntimeErrorCode.STALE
        assert runtime._default_voice_clip_owner._producer is None
        saved_reference.current = True

        audio_path = tmp_path / recording_id / "audio_sys.wav"
        audio_path.write_bytes(audio_path.read_bytes() + b"changed")
        stale = response(
            send(
                runtime,
                CommandName.VOICE_CLIP_OPEN,
                {"person_id": person_id, "reference_id": reference_id},
                "reference-stale",
            )
        )
        assert not stale.ok
        assert runtime._default_voice_clip_owner._producer is None
        assert calls == []
    finally:
        runtime.shutdown()
