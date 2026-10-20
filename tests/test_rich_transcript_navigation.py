"""Actual immutable citation pages, current mapping, and unavailable peer evidence."""

import json
from dataclasses import replace
from unittest.mock import patch

import pytest

from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.recording_document import DocumentCapacityError, DocumentConflictError
from scarecrow.rich_transcript.locations import _prior, _transcript
from scarecrow.rich_transcript.models import CitationError, SummaryExcerptRef
from scarecrow.rich_transcript.navigation import PIN_FIELDS, citation_page
from scarecrow.rich_transcript.schema import decode_ref
from scarecrow.runtime_protocol import CommandName, RuntimeCommand
from scarecrow.summarizer.generation import generate_summary_version
from scarecrow.summarizer.requests import canonical, digest
from tests.test_rich_transcript_connected import connected_admission, connected_case
from tests.test_rich_transcript_contract import admission_case, source_entry, source_ref
from tests.test_rich_transcript_generation import item, produce
from tests.test_summary_requests import FakeCompletion, fake_pdf


@pytest.fixture
def case(tmp_path):
    store, session, _admission, _owner, outcome = produce(tmp_path)
    assert outcome.code == "ok"
    version = outcome.version
    doc = store.load_document(session.name)
    snapshot = store.snapshot_for_job(session.name, doc.revision)
    request = {
        "recording_id": session.name,
        "expected_revision": doc.revision,
        "expected_input_digest": snapshot.input_digest,
        "view": "citation_status",
        "version_id": version.version_id,
        "manifest_digest": digest(version.manifest_json),
        "summary_digest": digest(version.summary_bytes),
    }
    yield store, session, snapshot, version, request
    store.close()


def read(case, view="citation_status", **changes):
    store, session, snapshot, version, request = case
    if view != "citation_status":
        status = citation_page(store, session, snapshot, version, request)
        request = {**request, **{key: status[key] for key in PIN_FIELDS}}
    return citation_page(
        store, session, snapshot, version, {**request, "view": view, **changes}
    )


def test_status_artifact_and_locations_bind_exact_generated_version(case):
    status = read(case)
    assert (
        status["status"] == "cited" and status["item_count"] == status["ref_count"] == 1
    )
    assert status["recording_key"].startswith("rk:") and not status["stale"]
    raw = read(case, "citations")["citation_chunk"].encode()
    assert digest(raw) == status["citation_digest"]
    assert json.loads(raw)["items"][0]["source_refs"][0]["origin"] == "transcript"
    location = read(case, "citation_locations")["locations"][0]
    assert location["state"] == "exact"
    assert location["original_span"] == {
        "entry_id": location["entry_id"],
        "start": 0,
        "end": 11,
    }
    assert (location["effective_start"], location["effective_end"]) == (0, 11)


@pytest.mark.parametrize("field", PIN_FIELDS)
def test_each_response_identity_pin_refuses_drift(case, field):
    status = read(case)
    wrong = 999 if field == "revision" else "different"
    with pytest.raises(DocumentConflictError):
        read(case, "citations", **{field: wrong})
    assert status[field] != wrong


@pytest.mark.parametrize("cursor", [-1, True, 1, 8192])
def test_artifact_cursor_is_bounded_and_aligned(case, cursor):
    with pytest.raises((CitationError, DocumentConflictError)):
        read(case, "citations", cursor=cursor)


def test_data_pages_require_full_status_pins_and_reject_unknown_fields(case):
    store, session, snapshot, version, request = case
    with pytest.raises(CitationError, match="pins_required"):
        citation_page(
            store, session, snapshot, version, {**request, "view": "citations"}
        )
    with pytest.raises(CitationError, match="fields"):
        read(case, ignored=True)
    with pytest.raises(DocumentCapacityError):
        read(case, byte_budget=True)


@pytest.mark.parametrize(
    "filename", ["citations.json", "citation_status.json", "input.json"]
)
def test_unmanifested_malformed_or_symlinked_evidence_is_never_uncited(case, filename):
    _store, session, _, version, _ = case
    path = session / "summary_versions" / version.version_id / filename
    original = path.read_bytes()
    path.write_bytes(b"{}")
    with pytest.raises((CitationError, DocumentConflictError)):
        read(case)
    path.write_bytes(original)
    target = session / "elsewhere"
    target.write_bytes(original)
    path.unlink()
    path.symlink_to(target)
    with pytest.raises(OSError):
        read(case)


def test_current_snapshot_and_selection_are_rechecked_before_response(case):
    store, _, snapshot, _, _ = case
    with (
        patch.object(
            store,
            "snapshot_for_job",
            return_value=replace(
                snapshot,
                canonical_json=canonical(
                    {**snapshot.to_dict(), "selected_summary_version_id": None}
                ),
            ),
        ),
        pytest.raises(DocumentConflictError),
    ):
        read(case)


def test_legacy_missing_artifacts_are_explicitly_uncited(tmp_path):
    from scarecrow.summarizer.generation import admit_generation
    from tests.test_summary_requests import ExistingOwner, synthetic

    store, session, job = synthetic(tmp_path)
    admission = admit_generation(
        store, session.name, 0, job, admission_id="legacy", context_budget=4096
    )
    version = generate_summary_version(
        store, admission, owner=ExistingOwner(FakeCompletion()), pdf_adapter=fake_pdf
    ).version
    snapshot = store.snapshot_for_job(session.name, 0)
    request = {
        "recording_id": session.name,
        "expected_revision": 0,
        "expected_input_digest": snapshot.input_digest,
        "view": "citation_status",
    }
    status = citation_page(store, session, snapshot, version, request)
    assert status["status"] == "uncited" and status["citation_digest"] is None
    assert status["item_count"] == status["ref_count"] == 0
    store.close()


@pytest.mark.parametrize(
    "effective,deleted,state,start",
    [
        ("A😀 e\u0301 Z", False, "exact", 3),
        ("Before A😀 e\u0301 Z", False, "shifted", 10),
        ("A😀 Q Z", False, "changed", None),
        ("A😀 e\u0301 Z", True, "deleted", None),
    ],
)
def test_original_anchors_map_from_original_once_with_unicode_and_deletion(
    effective, deleted, state, start
):
    evidence = admission_case([source_entry(original="A😀 e\u0301 Z")])
    ref = source_ref(
        evidence,
        projection="effective",
        start=3,
        end=5,
        quote="e\u0301",
        provenance="original",
    )
    old = evidence._source_entries()
    now = {
        key: {**entry, "text": effective, "is_deleted": deleted, "speaker": "Renamed"}
        for key, entry in old.items()
    }
    row = _transcript(ref, old, now)
    assert row["state"] == state and row["effective_start"] == start
    if start is not None:
        assert effective[row["effective_start"] : row["effective_end"]] == ref.quote
    if state == "deleted":
        assert row["original_span"] is None


def test_human_effective_reference_never_searches_a_repeated_quote():
    evidence = admission_case(
        [
            source_entry(
                original="The budget is ten. Ship Friday.",
                effective="The budget is eleven. Ship Friday.",
            )
        ]
    )
    ref = source_ref(
        evidence,
        projection="effective",
        start=14,
        end=20,
        quote="eleven",
        provenance="human_correction",
    )
    old = evidence._source_entries()
    same = _transcript(ref, old, old)
    assert same["state"] == "exact" and same["original_span"] is None
    now = {
        key: {**entry, "text": "eleven " + entry["text"]} for key, entry in old.items()
    }
    changed = _transcript(ref, old, now)
    assert changed["state"] == "changed" and changed["effective_start"] is None


def test_prior_summary_verifies_source_version_without_inventing_transcript_span(
    tmp_path,
):
    import time

    store, prior, current, job, _ = connected_case(tmp_path)
    admission = connected_admission(store, current, job)
    ref = decode_ref(
        admission.to_dict()["rich_transcript"]["connected_sources"][0]["reference"]
    )
    assert isinstance(ref, SummaryExcerptRef)
    row = _prior(store, ref, time.monotonic() + 3)
    assert row["state"] == "exact" and row["address"] == prior.name
    assert "entry_id" not in row and "original_span" not in row
    wrong = _prior(store, replace(ref, summary_digest="0" * 64), time.monotonic() + 3)
    assert wrong["state"] == "unavailable"
    (prior / ".discarded").touch()
    assert _prior(store, ref, time.monotonic() + 3)["state"] == "unavailable"
    store.close()


def test_runtime_read_views_run_through_existing_archive_dispatch(case):
    _, session, _snapshot, _version, request = case
    runtime = RuntimeCoordinator(recordings_root=session.parent)
    try:
        response = runtime.dispatch(
            RuntimeCommand(CommandName.RECORDING_SUMMARY_READ, "nav-status", request)
        )
        assert response.ok, response
        assert response.payload["citation_digest"] == read(case)["citation_digest"]
        response = runtime.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_SUMMARY_READ,
                "nav-pins",
                {
                    **request,
                    **{k: response.payload[k] for k in PIN_FIELDS},
                    "view": "citations",
                },
            )
        )
        assert response.ok and response.payload["citation_chunk"]
        response = runtime.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_SUMMARY_READ,
                "nav-tiny",
                {**request, "byte_budget": 256},
            )
        )
        assert not response.ok and response.error_code.value == "document_capacity"
    finally:
        runtime.shutdown()


def test_unicode_artifact_pages_roundtrip_exact_bytes_and_location_pages_pin_digest(
    tmp_path,
):
    rows = [
        item(f"fact{i}", text=("Unicode 😀 e\u0301 " * 25).strip()) for i in range(18)
    ]
    store, session, _admission, _owner, outcome = produce(tmp_path, rows)
    version = outcome.version
    snapshot = store.snapshot_for_job(
        session.name, store.load_document(session.name).revision
    )
    request = {
        "recording_id": session.name,
        "expected_revision": snapshot["revision"],
        "expected_input_digest": snapshot.input_digest,
        "view": "citation_status",
    }
    status = citation_page(store, session, snapshot, version, request)
    pins = {key: status[key] for key in PIN_FIELDS}
    chunks, cursor = [], 0
    while True:
        page = citation_page(
            store,
            session,
            snapshot,
            version,
            {**request, **pins, "view": "citations", "cursor": cursor},
        )
        chunks.append(page["citation_chunk"])
        assert page["next_cursor"] == cursor + len(chunks[-1])
        cursor = page["next_cursor"]
        if not page["has_more"]:
            break
    assert len(chunks) > 1
    assert digest("".join(chunks).encode()) == status["citation_digest"]
    first = citation_page(
        store,
        session,
        snapshot,
        version,
        {**request, **pins, "view": "citation_locations"},
    )
    assert len(first["locations"]) == 8 and first["has_more"]
    with pytest.raises(DocumentConflictError):
        citation_page(
            store,
            session,
            snapshot,
            version,
            {**request, **pins, "view": "citation_locations", "cursor": 8},
        )
    second = citation_page(
        store,
        session,
        snapshot,
        version,
        {
            **request,
            **pins,
            "view": "citation_locations",
            "cursor": 8,
            "locations_digest": first["locations_digest"],
        },
    )
    assert len(second["locations"]) == 8 and second["next_cursor"] == 16
    assert {r["item_id"] for r in first["locations"]}.isdisjoint(
        {r["item_id"] for r in second["locations"]}
    )
    store.close()


@pytest.mark.parametrize(
    "filename,raw",
    [
        ("citations.json", b'{"schema_version":1}'),
        ("citation_status.json", b'{"schema_version":true}'),
    ],
)
def test_manifest_verified_malformed_artifact_is_an_error(case, filename, raw):
    from scarecrow.summarizer.versions import read_summary_version

    store, session, snapshot, version, request = case
    bundle = session / "summary_versions" / version.version_id
    (bundle / filename).write_bytes(raw)
    manifest = version.manifest
    manifest["artifacts"][filename] = digest(raw)
    (bundle / "manifest.json").write_bytes(canonical(manifest))
    version = read_summary_version(session, version.version_id)
    request = {**request, "manifest_digest": digest(version.manifest_json)}
    with pytest.raises(CitationError):
        citation_page(store, session, snapshot, version, request)


def test_locations_deadline_fails_explicitly_and_ref_capacity_is_not_silently_truncated(
    case,
):
    from scarecrow.rich_transcript import locations
    from scarecrow.rich_transcript.navigation import _load

    store, session, snapshot, version, _ = case
    status = read(case)
    _, artifact, evidence, _, _ = _load(session, version, status["recording_key"])
    with (
        patch.object(locations.time, "monotonic", side_effect=[0, 4]),
        pytest.raises(DocumentCapacityError),
    ):
        locations.citation_locations(store, session, snapshot, artifact, evidence)


@pytest.mark.parametrize("old_flags", [False, True])
def test_fifo_reader_and_old_blocking_negative_control_are_bounded(tmp_path, old_flags):
    import os
    import selectors
    import subprocess
    import sys

    fifo = tmp_path / "artifact.fifo"
    os.mkfifo(fifo)
    code = """
import os, sys
from unittest.mock import patch
from scarecrow.summarizer.versions import _read_regular
actual_open = os.open
def legacy_open(path, flags):
    return actual_open(path, flags & ~os.O_NONBLOCK)
reader_open = legacy_open if sys.argv[2] == "old" else actual_open
with patch("scarecrow.summarizer.versions.os.open", reader_open):
    print("reader-ready", flush=True)
    sys.stdin.readline()
    try:
        _read_regular(sys.argv[1])
    except ValueError:
        print("nonregular-rejected", flush=True)
"""
    child = subprocess.Popen(
        [sys.executable, "-c", code, str(fifo), "old" if old_flags else "current"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.PIPE,
        text=True,
    )
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(child.stdout, selectors.EVENT_READ)
            assert selector.select(timeout=5), "Owned child did not reach the reader"
        assert child.stdout.readline().strip() == "reader-ready"
        child.stdin.write("read\n")
        child.stdin.flush()
        if old_flags:
            with pytest.raises(subprocess.TimeoutExpired):
                child.wait(timeout=0.2)
        else:
            stdout, stderr = child.communicate(timeout=2)
            assert child.returncode == 0, stderr
            assert "nonregular-rejected" in stdout
    finally:
        if child.poll() is None:
            child.kill()
        child.communicate(timeout=2)
        fifo.unlink()
