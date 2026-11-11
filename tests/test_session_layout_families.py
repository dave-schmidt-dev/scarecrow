"""Each per-recording state family behaves identically flat and hidden.

Every test runs one scenario in a flat recording and again in a hidden one
(``.scarecrow/`` made by the production ``create_state_dir``), requires the
observations to be equal, and then checks where the state files landed.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import soundfile as sf

from scarecrow import session_layout as layout
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.session import Session
from scarecrow.session.empty_capture import (
    is_dead_empty_capture,
    is_dead_interrupted_capture,
)
from scarecrow.summarizer.generation import admit_generation, generate_summary_version
from scarecrow.summarizer.versions import list_summary_versions, read_summary_version
from tests._session_layout_support import (
    DEAD_PID,
    assert_state_at,
    make_recording,
    run_in_both,
    state_leaf_names,
    write_dead_marker,
    write_transcript,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

import cleanup as cleanup_script  # noqa: E402


def _new_session(root: Path, layout_name: str) -> Session:
    """A real Session started in the requested layout."""
    root.mkdir(parents=True, exist_ok=True)
    return Session(
        base_dir=root, name="recording", hidden_layout=layout_name == "hidden"
    )


def _remove(path: Path) -> None:
    """Delete a fixture file or directory of files."""
    if path.is_dir():
        for child in path.iterdir():
            _remove(child)
        path.rmdir()
    else:
        path.unlink()


# 1. Empty-capture discard -------------------------------------------------


def _empty_capture(root: Path, layout_name: str) -> dict:
    recording = make_recording(root, layout_name)
    write_transcript(recording)
    write_dead_marker(recording)
    seen = {}

    def observe(label: str) -> None:
        seen[label] = (
            is_dead_empty_capture(recording),
            is_dead_interrupted_capture(recording),
        )

    observe("bare")
    decisions = layout.NATIVE_DECISIONS.at(recording)
    decisions.mkdir()
    observe("pending decision")
    _remove(decisions)
    layout.NATIVE_PIPELINE.at(recording).write_text("{}", encoding="utf-8")
    observe("pipeline checkpoint")
    _remove(layout.NATIVE_PIPELINE.at(recording))
    layout.NATIVE_PROCESSING_CONTROL.at(recording).write_text("{}", encoding="utf-8")
    observe("processing control")
    _remove(layout.NATIVE_PROCESSING_CONTROL.at(recording))
    staging = layout.NATIVE_PIPELINE.at(recording).with_name(
        ".native-pipeline.json.tmp"
    )
    staging.write_text("{}", encoding="utf-8")
    observe("staging file")
    _remove(staging)
    layout.support_audio_path(recording, "aec_near_input").write_bytes(b"RIFF")
    observe("support audio")
    if layout_name == "hidden":
        assert state_leaf_names(recording, layout_name) == ["aec_near_input.wav"]
    return seen


def test_empty_capture_discard_agrees_across_layouts(tmp_path):
    seen = run_in_both(_empty_capture, tmp_path)
    assert seen["bare"] == (True, True)
    for label in ("pending decision", "pipeline checkpoint", "processing control"):
        assert seen[label] == (False, False), label
    # Staging and support audio count as audio: a dead capture is still
    # interrupted-recoverable, but never "empty".
    assert seen["staging file"] == (False, True)
    assert seen["support audio"] == (False, True)


# 2. Active-marker claim and rollback ---------------------------------------


def _claim_and_rollback(root: Path, layout_name: str) -> dict:
    recording = make_recording(root, layout_name)
    write_transcript(recording)
    raw = b'{"pid":%d,"phase":"summarize","unknown":17}' % DEAD_PID
    (recording / ".active").write_bytes(raw)
    session = Session.open_existing(recording)
    seen = {}

    claimed = session.claim_legacy_reprocessing_marker(raw)
    assert claimed is not None
    marker = json.loads(claimed)
    seen["claimed"] = (
        marker["owner"],
        marker["unknown"],
        marker["legacy_reprocessing"]["previous_phase"],
    )
    checkpoint = b'{"version":1,"owned":"failed-start"}\n'
    pipeline = layout.NATIVE_PIPELINE.at(recording)
    pipeline.write_bytes(checkpoint)
    assert_state_at(recording, layout_name, layout.NATIVE_PIPELINE)
    seen["rollback"] = session.rollback_legacy_reprocessing_marker(
        raw, claimed, checkpoint
    )
    seen["marker_restored"] = (recording / ".active").read_bytes() == raw
    seen["checkpoint_retired"] = not pipeline.exists()

    for state in (
        layout.NATIVE_PIPELINE,
        layout.NATIVE_PROCESSING_CONTROL,
        layout.NATIVE_DECISIONS,
    ):
        path = state.at(recording)
        path.mkdir() if state is layout.NATIVE_DECISIONS else path.write_text("{}")
        seen[f"claim with {state.relative_names()[0]}"] = (
            session.claim_legacy_reprocessing_marker(raw) is None
        )
        _remove(path)
    (recording / "iphone_events.jsonl").write_text("{}", encoding="utf-8")
    seen["claim with phone import"] = (
        session.claim_legacy_reprocessing_marker(raw) is None
    )
    return seen


def test_active_marker_claim_and_rollback_agree_across_layouts(tmp_path):
    seen = run_in_both(_claim_and_rollback, tmp_path)
    assert seen["claimed"] == ("local-capture", 17, "summarize")
    assert seen["rollback"] and seen["marker_restored"] and seen["checkpoint_retired"]
    assert all(value for key, value in seen.items() if key.startswith("claim with"))


# 3. Recording document write, previous generation and rollback -------------


def _document_cycle(root: Path, layout_name: str) -> dict:
    recording = make_recording(root, layout_name, "synthetic")
    write_transcript(recording, [{"type": "transcript", "text": "hello", "elapsed": 1}])
    store = RecordingDocumentStore(root)
    doc = store.load_document(recording.name)
    entry = doc.entries[0]
    seen = {"initial": doc.revision}
    for index, text in enumerate(("first edit", "second edit")):
        before = store.load_document(recording.name)
        store.apply_edits(
            recording.name,
            edits=[
                {
                    "entry_id": entry.entry_id,
                    "expected_digest": entry.source_digest,
                    "text": text,
                }
            ],
            mutation_id=f"edit-{index}",
            expected_revision=before.revision,
            expected_source_sha256=before.source_sha256,
        )
    edited = store.load_document(recording.name)
    seen["edited"] = (edited.revision, [e.text for e in edited.entries])
    previous = layout.RECORDING_DOCUMENT_PREVIOUS.at(recording)
    seen["previous_generation"] = json.loads(previous.read_text())["revision"]
    store.undo(
        recording.name,
        mutation_id="undo-1",
        expected_revision=edited.revision,
        target_revision=1,
        expected_source_sha256=edited.source_sha256,
    )
    undone = store.load_document(recording.name)
    seen["undone"] = (undone.revision, [e.text for e in undone.entries])
    assert_state_at(
        recording,
        layout_name,
        layout.RECORDING_DOCUMENT,
        layout.RECORDING_DOCUMENT_PREVIOUS,
    )
    seen["state_names"] = [
        name
        for name in state_leaf_names(recording, layout_name)
        if name != "transcript.jsonl"
    ]
    return seen


def test_recording_document_write_previous_and_rollback_agree(tmp_path):
    seen = run_in_both(_document_cycle, tmp_path)
    assert seen["edited"][0] > seen["initial"]
    assert seen["undone"][0] > seen["edited"][0]
    assert ".recording_document.previous.json" in seen["state_names"]
    assert "recording_document.json" in seen["state_names"]


# 4. Archive registry with support audio and provenance ---------------------


def _build_support_archive(root: Path, layout_name: str):
    """Finish one AEC near-input support asset in a real Session."""
    from scarecrow.aec_capture.support_archive import SupportArchive
    from tests.test_aec_support_archive import drain_for, support_context

    session = _new_session(root, layout_name)
    recording = session.session_dir
    registry = session.begin_archive_spans("recording")
    support = SupportArchive(recording, registry, support_context(), input_rate=48000)
    callback_id = support.callback_extent(
        480, epoch=7, mic_muted=False, far_muted=False, overflow=True
    )
    pcm = np.arange(160, dtype=np.int16)
    span = support.submit_frame(
        pcm.tobytes(), callback_extents=((callback_id, 480),), epoch=7, muted=False
    )
    drain = drain_for(span)
    assert support.finish(
        dsp_exited=True,
        residuals={
            "near_carry_samples": 0,
            "far_carry_samples": 0,
            "near_resampler_tail": False,
            "far_resampler_tail": False,
            "near_carry_callback_extents": [],
        },
        deadline=time.monotonic() + 3,
    )
    return session, support, drain


def _support_archive(root: Path, layout_name: str) -> dict:
    from scarecrow.session.archive_spans import (
        load_archive_spans,
        validate_archive_interval,
    )

    session, support, drain = _build_support_archive(root, layout_name)
    recording = session.session_dir
    loaded = load_archive_spans(recording, "recording")
    asset = loaded["assets"][0]
    mapped = support.resolve(drain).span_map.spans[0]
    path, start, end = validate_archive_interval(recording, loaded, mapped)
    audio, rate = sf.read(path, dtype="int16", always_2d=True)
    sidecar = layout.resolve_relative(recording, asset["provenance_file"])
    rows = [json.loads(line)["type"] for line in sidecar.read_text().splitlines()]
    session.drain_archive_spans(time.monotonic() + 3)
    assert layout.support_provenance_path(recording, "aec_near_input") == sidecar
    assert_state_at(recording, layout_name, layout.ARCHIVE_SPANS)
    return {
        "asset": (
            asset["audio_asset_id"],
            asset["asset_role"],
            asset["written_frames"],
        ),
        "interval": (path.name, start, end, rate, audio[:, 0].tolist()[:4]),
        "provenance_rows": rows,
        "provenance_file": asset["provenance_file"],
        "audio_is_layout_path": path
        == layout.support_audio_path(recording, "aec_near_input"),
        "within": layout.is_within_recording(recording, path),
        "audio_beside_state": path.parent == layout.state_dir(recording),
    }


def test_archive_registry_support_audio_and_provenance_agree(tmp_path):
    seen = run_in_both(_support_archive, tmp_path)
    assert seen["interval"][:3] == ("aec_near_input.wav", 0, 160)
    assert seen["audio_is_layout_path"] and seen["within"]
    assert "callback_extent" in seen["provenance_rows"]


# 5. Turn-span journal marker create and remove ------------------------------


def _journal_marker(root: Path, layout_name: str) -> dict:
    from scarecrow.session.archive_spans import ArchiveUnavailableError
    from scarecrow.session.archive_turn_spans import load_archive_turn_spans
    from tests.test_archive_spans import mapping

    session = _new_session(root, layout_name)
    recording = session.session_dir
    session.begin_archive_spans("recording")
    marker = layout.ARCHIVE_TURN_SPANS_INCOMPLETE.at(recording)
    seen = {"marker_while_open": marker.exists()}
    try:
        load_archive_turn_spans(recording, "recording")
        seen["load_while_open"] = "loaded"
    except ArchiveUnavailableError:
        seen["load_while_open"] = "unavailable"
    journal = session.archive_turn_journal
    assert journal.submit("turn-0", "b" * 64, mapping()) == "queued"
    assert_state_at(
        recording,
        layout_name,
        layout.ARCHIVE_TURN_SPANS,
        layout.ARCHIVE_TURN_SPANS_INCOMPLETE,
    )
    session.drain_archive_spans(time.monotonic() + 5)
    seen["marker_after_close"] = marker.exists()
    seen["rows"] = list(load_archive_turn_spans(recording, "recording"))
    assert not os.path.lexists(recording / ".archive_turn_spans.jsonl.incomplete")
    return seen


def test_turn_span_journal_marker_create_and_remove_agree(tmp_path):
    seen = run_in_both(_journal_marker, tmp_path)
    assert seen == {
        "marker_while_open": True,
        "load_while_open": "unavailable",
        "marker_after_close": False,
        "rows": ["turn-0"],
    }


# 6. Summary version publish, select and read --------------------------------


def _summary_fixture(root: Path, layout_name: str):
    from tests.test_summary_requests import synthetic

    root.mkdir(parents=True, exist_ok=True)
    store, recording, job = synthetic(root)
    if layout_name == "hidden":
        layout.create_state_dir(recording)
    return store, recording, job


def _summary_versions(root: Path, layout_name: str) -> dict:
    from tests.test_summary_requests import ExistingOwner, FakeCompletion, fake_pdf

    store, recording, job = _summary_fixture(root, layout_name)
    admission = admit_generation(
        store, "synthetic", 0, job, admission_id="v1", context_budget=4096
    )
    owner = ExistingOwner(FakeCompletion())
    outcome = generate_summary_version(
        store, admission, owner=owner, select=True, pdf_adapter=fake_pdf
    )
    version = read_summary_version(recording, "v1")
    assert version == outcome.version
    assert list_summary_versions(recording) == (outcome.version,)
    assert_state_at(
        recording, layout_name, layout.SUMMARY_VERSIONS, layout.SUMMARY_REQUESTS
    )
    snapshot = store.snapshot_for_job("synthetic", 1)
    manifest = json.loads(version.manifest_json)
    return {
        "selection": (outcome.selection, outcome.code),
        "selected": snapshot.selected_summary_version_id,
        "artifacts": sorted(manifest["artifacts"]),
        "summary": version.summary_bytes.split(b"\n\n---")[0].decode(),
        "legacy_root_summary_untouched": (recording / "summary.md").read_bytes()
        == b"legacy synthetic original",
    }


def test_summary_version_publish_select_and_read_agree(tmp_path):
    seen = run_in_both(_summary_versions, tmp_path)
    assert seen["selection"] == ("selected", "ok")
    assert seen["selected"] == "v1"
    assert "summary.md" in seen["artifacts"]
    assert seen["legacy_root_summary_untouched"]


# 7. Speaker-review playback of a support asset ------------------------------


def _support_playback(root: Path, layout_name: str) -> dict:
    from scarecrow.session.archive_spans import load_archive_spans
    from scarecrow.speaker_review_audio import SpeakerReviewAudio

    session, _support, _drain = _build_support_archive(root, layout_name)
    recording = session.session_dir
    session.drain_archive_spans(time.monotonic() + 3)
    event = {
        "type": "transcript",
        "text": "support line",
        "source": "mic",
        "elapsed": 1,
    }
    (recording / "transcript.jsonl").write_text(json.dumps(event) + "\n")
    reader = SpeakerReviewAudio(recording)
    reader.audio_map = SimpleNamespace(
        available=True,
        _registry=load_archive_spans(recording, "recording"),
        turn=lambda key: {
            "source": "mic",
            "status": "exact",
            "ranges": [
                {
                    "audio_asset_id": "aec_near_input",
                    "sample_rate": 16000,
                    "start_frame": 0,
                    "end_frame": 160,
                }
            ],
        },
    )
    info = {"channel": "mic", "sample_events": [{"event": event}]}
    (sample,) = reader.samples(info, 1)
    assert sample is not None and sample["kind"] == "quote"
    (item,) = sample["ranges"]
    return {
        "kind": sample["kind"],
        "file": item["file"],
        "span": (item["start_s"], item["end_s"], item["duration_s"]),
        "byte_count": item["byte_count"],
    }


def test_speaker_review_playback_of_a_support_asset_agrees(tmp_path):
    seen = run_in_both(_support_playback, tmp_path)
    assert seen["file"] == "aec_near_input.wav" and seen["span"][:2] == (0.0, 0.01)


# 8. Decisions journal --------------------------------------------------------


def _decisions(root: Path, layout_name: str) -> dict:
    from scarecrow.decision_runtime import DurableDecisionAdapter
    from scarecrow.review_rows import supersede_legacy_review_requests
    from scarecrow.runtime_protocol import (
        DecisionKind,
        DecisionRequest,
        DecisionResult,
    )

    recording = make_recording(root, layout_name)
    journal = layout.NATIVE_DECISIONS.at(recording)
    adapter = DurableDecisionAdapter()
    adapter.bind_session(recording)
    request = DecisionRequest("ask-1", DecisionKind.SUMMARY, "Keep the summary?")
    assert adapter.request(request) is None
    seen = {"pending_file": (journal / "ask-1.json").exists()}
    assert adapter.resolve(DecisionResult("ask-1", DecisionKind.SUMMARY, "yes"))
    seen["receipt"] = (journal / "resolved" / "ask-1.json").exists()
    replay = DurableDecisionAdapter()
    replay.bind_session(recording)
    answer = replay.request(request)
    seen["replayed_value"] = answer.value if answer else None
    legacy = "review-" + "a" * 64
    (journal / f"{legacy}.json").write_text(
        json.dumps({"request_id": legacy, "kind": "summary"}), encoding="utf-8"
    )
    seen["superseded"] = supersede_legacy_review_requests(recording, "v2-request")
    seen["superseded_file"] = (journal / "superseded" / f"{legacy}.json").exists()
    assert_state_at(recording, layout_name, layout.NATIVE_DECISIONS)
    return seen


def test_decisions_journal_agrees_across_layouts(tmp_path):
    seen = run_in_both(_decisions, tmp_path)
    assert seen["pending_file"] and seen["receipt"] and seen["superseded_file"]
    assert seen["replayed_value"] == "yes"


# 9. Live-summary sidecar -----------------------------------------------------


def _live_summary(root: Path, layout_name: str) -> dict:
    from scarecrow.live_summary_publication import write_sidecars
    from scarecrow.summarizer.live_draft import load_live_draft

    recording = make_recording(root, layout_name)
    sections = {"overview": "Opening remarks about the plan."}
    document = {
        "schema": 2,
        "revision": 3,
        "sections": sections,
        "seed_sections": sections,
    }
    assert write_sidecars(recording, document, lambda: True)
    assert_state_at(
        recording, layout_name, layout.LIVE_SUMMARY, layout.LIVE_SUMMARY_SEED
    )
    assert not write_sidecars(recording, document, lambda: False)
    return {
        "draft": load_live_draft(recording),
        "sidecar": json.loads(layout.LIVE_SUMMARY.at(recording).read_text()),
        "seed": json.loads(layout.LIVE_SUMMARY_SEED.at(recording).read_text()),
    }


def test_live_summary_sidecar_agrees_across_layouts(tmp_path):
    seen = run_in_both(_live_summary, tmp_path)
    assert "Opening remarks about the plan." in seen["draft"]
    assert seen["seed"]["revision"] == 3


# 10. Cleanup -----------------------------------------------------------------

_ACTION_SUMMARY = "## Summary\n\nShort.\n\n## Action Items\n\n- [ ] Send the deck\n"


def _publish_version(recording: Path, name: str, text: str) -> None:
    bundle = layout.SUMMARY_VERSIONS.at(recording) / name
    bundle.mkdir(parents=True)
    (bundle / "summary.md").write_text(text, encoding="utf-8")


def _cleanup(root: Path, layout_name: str) -> dict:
    import fcntl

    recording = make_recording(root, layout_name, "2026-07-01_10-00-00")
    write_transcript(recording)
    (root / ".discarded").mkdir()
    seen = {"no summary": cleanup_script.has_any_summary(recording)}
    _publish_version(recording, ".staging-1", _ACTION_SUMMARY)
    seen["staging only"] = (
        cleanup_script.has_any_summary(recording),
        cleanup_script.cleanup_protection(recording, force=False),
    )
    _publish_version(recording, "v1", "## Summary\n\nNothing to do.\n")
    _publish_version(recording, "v2", _ACTION_SUMMARY)
    seen["action items"] = [
        cleanup_script.cleanup_protection(recording, force=force)
        for force in (False, True)
    ]
    assert_state_at(recording, layout_name, layout.SUMMARY_VERSIONS)
    # The per-recording document lock sits in the state directory.
    lock = layout.RECORDING_DOCUMENT_LOCK.at(recording)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        seen["locked"] = cleanup_script.discard_session(root, recording, force=True)
    finally:
        os.close(fd)
    seen["moved"] = cleanup_script.discard_session(root, recording, force=True)
    destination = root / ".discarded" / recording.name
    seen["destination"] = (
        destination.is_dir(),
        (destination / "transcript.jsonl").is_file(),
    )
    # The whole recording, state directory included, moves as one unit.
    assert layout.SUMMARY_VERSIONS.at(destination).is_dir()
    seen["source_gone"] = not recording.exists()
    return seen


def test_cleanup_agrees_across_layouts(tmp_path):
    seen = run_in_both(_cleanup, tmp_path)
    assert seen["no summary"] is False
    assert seen["staging only"] == (False, None)
    assert seen["action items"] == ["action items", None]
    assert seen["locked"] == "recording is in use"
    assert seen["moved"] is None and seen["source_gone"]


# 11. Legacy original-versus-derivative decision ------------------------------


def _legacy_decision(root: Path, layout_name: str) -> dict:
    from scarecrow.legacy_summary.pipeline import legacy_outputs

    seen = {}
    cases = {
        "empty": None,
        "versions": layout.SUMMARY_VERSIONS,
        "requests": layout.SUMMARY_REQUESTS,
        "review": layout.SUMMARY_REVIEW,
        "root summary": "summary.md",
        "provenance": "legacy-provenance.json",
    }
    for label, marker in cases.items():
        recording = make_recording(root, layout_name, label.replace(" ", "-"))
        write_transcript(recording)
        if isinstance(marker, layout.StateFile):
            path = marker.at(recording)
            path.mkdir() if marker is not layout.SUMMARY_REVIEW else path.write_text(
                "{}"
            )
        elif marker is not None:
            (recording / marker).write_text("kept", encoding="utf-8")
        with legacy_outputs(recording, "summary.generated.md") as destination:
            seen[label] = (
                "original" if destination == recording else "derivative",
                destination.parent.name if destination != recording else "",
            )
    return seen


def test_legacy_original_versus_derivative_decision_agrees(tmp_path):
    seen = run_in_both(_legacy_decision, tmp_path)
    assert seen["empty"] == ("original", "")
    for label in ("versions", "requests", "review", "root summary", "provenance"):
        assert seen[label] == ("derivative", "legacy_derivatives"), label


# 12. Stored relative summary path --------------------------------------------


def _stored_relative_path(root: Path, layout_name: str) -> dict:
    from tests.test_summary_requests import ExistingOwner, FakeCompletion, fake_pdf

    store, recording, job = _summary_fixture(root, layout_name)
    admission = admit_generation(
        store, "synthetic", 0, job, admission_id="v1", context_budget=4096
    )
    generate_summary_version(
        store,
        admission,
        owner=ExistingOwner(FakeCompletion()),
        select=True,
        pdf_adapter=fake_pdf,
    )
    stored = "summary_versions/v1/summary.md"
    resolved = layout.resolve_relative(recording, stored)
    bundle = resolved.parent
    return {
        "same_bytes": resolved.read_bytes()
        == read_summary_version(recording, "v1").summary_bytes,
        "bundle_is_published": bundle == layout.SUMMARY_VERSIONS.at(recording) / "v1",
        "owner_recording": layout.recording_of_state_entry(
            layout.SUMMARY_VERSIONS.at(recording)
        )
        == recording,
        "root_content_stays": layout.resolve_relative(recording, "transcript.jsonl")
        == recording / "transcript.jsonl",
        "within": layout.is_within_recording(recording, resolved),
        "bundle_files": sorted(p.name for p in bundle.iterdir()),
    }


def test_stored_summary_versions_path_resolves_to_the_same_bundle(tmp_path):
    seen = run_in_both(_stored_relative_path, tmp_path)
    assert seen["same_bytes"] and seen["bundle_is_published"]
    assert seen["owner_recording"] and seen["root_content_stays"]
    assert "manifest.json" in seen["bundle_files"]
