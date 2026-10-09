"""Headless coverage for the v3 live prefix, machine stream and parity."""

import json

import pytest

from scarecrow.recording_document import (
    MAX_HISTORY_BYTES,
    DocumentReadOnlyError,
    DocumentValidationError,
    RecordingEntryEdit,
)
from scarecrow.recording_document_history import history_bytes, state_at
from scarecrow.recording_document_live import (
    ChangedPrefixError,
    LiveRecording,
    LiveTurn,
    OutOfOrderError,
    StaleGenerationError,
    TruncatedTailError,
    live_protection_reason,
)
from scarecrow.recording_document_projection import project_recording_document
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.recording_machine_projection import MachineStream

RID = "synthetic"
DIGEST_KEYS = (
    "projection_digest",
    "mapping_digest",
    "effective_transcript_digest",
    "visibility_digest",
    "input_digest",
)


def clock(i, **changes):
    value = {
        "schema_version": 1,
        "recording_id": RID,
        "capture_generation": 0,
        "clock_epoch_id": "epoch",
        "source": "mic",
        "segment_id": "1",
        "audio_asset_id": "asset",
        "sample_rate": 48000,
        "channel_layout": ["mono"],
        "archive_sample_start": i * 480,
        "sample_count": 480,
        "monotonic_start_ns": 1_000_000_000 + i * 10_000_000,
        "monotonic_end_ns": 1_010_000_000 + i * 10_000_000,
        "routing_revision": "r1",
        "aec_revision": "a1",
        "availability": "available",
        "config_digest": "a" * 64,
    }
    value.update(changes)
    return value


def turn(i, **kw):
    event = {"type": "transcript", "text": f"turn {i}", "source": "mic", "elapsed": 0.0}
    return LiveTurn(f"t{i}", event, kw.get("clock", clock(i)))


def fill(count=3, **kw):
    live = LiveRecording(RID, **kw)
    for i in range(count):
        live.append_turn(
            turn(i),
            generation=live.generation,
            expected_count=live.count,
            expected_prefix_digest=live.prefix_digest,
        )
    return live


def append(live, t, **over):
    guards = dict(
        generation=live.generation,
        expected_count=live.count,
        expected_prefix_digest=live.prefix_digest,
    )
    guards.update(over)
    return live.append_turn(t, **guards)


def test_append_guards():
    live = fill(2)
    before = (live.count, live.prefix_digest)
    assert append(live, turn(1)).status == "duplicate"
    with pytest.raises(OutOfOrderError):
        append(live, turn(9), expected_count=5)
    with pytest.raises(ChangedPrefixError):
        append(live, turn(9), expected_prefix_digest="0" * 64)
    with pytest.raises(ChangedPrefixError):
        append(live, turn(9), expected_count=1)
    with pytest.raises(StaleGenerationError):
        append(live, turn(9), generation=7)
    changed = LiveTurn("t0", {"type": "transcript", "text": "other"}, None)
    with pytest.raises(ChangedPrefixError):
        append(live, changed)
    with pytest.raises(DocumentValidationError):
        append(live, LiveTurn("bad", {"type": "transcript", "text": 5}, None))
    assert (live.count, live.prefix_digest) == before
    assert append(live, turn(2)).status == "accepted"


def test_imported_and_archived_recordings_are_protected(tmp_path):
    (tmp_path / "phone_import.json").write_text("{}")
    reason = live_protection_reason(tmp_path)
    assert reason and live_protection_reason(tmp_path / "x", archived=True)
    live = LiveRecording(RID, read_only_reason=reason)
    with pytest.raises(DocumentReadOnlyError):
        append(live, turn(0))
    with pytest.raises(DocumentReadOnlyError):
        live.machine_update("t0", {"text": "x"}, generation=0)


def test_truncated_tail_changed_prefix_and_recovery():
    live = fill(3)
    raw = live.source_bytes()
    assert live.reconcile_tail(raw) == "current"
    with pytest.raises(TruncatedTailError):
        live.reconcile_tail(raw[:-7])
    with pytest.raises(ChangedPrefixError):
        live.reconcile_tail(b"X" + raw[1:])
    with pytest.raises(ChangedPrefixError):
        live.reconcile_tail(raw + b'{"type":"transcript"}\n')
    old = live.generation
    assert live.reconcile_tail(raw[:-7], recover=True) == "recovered:1"
    assert live.count == 2 and live.generation == old + 1
    assert live.source_bytes() == raw[: len(live.source_bytes())]
    with pytest.raises(StaleGenerationError):
        append(live, turn(2), generation=old)
    assert append(live, turn(2)).status == "accepted"


def test_clock_spans_taken_as_supplied_never_inferred():
    live = fill(1)
    unknown = clock(
        1,
        archive_sample_start=None,
        availability="unavailable",
        unknown_reason="gap",
        evidence_kind="discontinuity",
    )
    append(live, turn(1, clock=unknown))
    assert live.machine.effective()["t1"]["clock"]["archive_sample_start"] is None
    assert live.machine.effective()["t0"]["clock"]["archive_sample_start"] == 0
    bad = [
        clock(2, archive_sample_start=None, availability="partial"),
        clock(2, archive_sample_start=1.5),
        clock(2, recording_id="other"),
    ]
    for value in bad:
        with pytest.raises(DocumentValidationError):
            append(live, turn(2, clock=value))
    assert live.count == 2


def human_state(store, directory):
    doc = store.load_document(directory.name)
    return doc, state_at(doc.history_checkpoint, doc.base_revision, doc.history, 2)


def test_live_and_archive_digests_match_with_human_precedence(tmp_path):
    live = fill(3)
    directory = tmp_path / RID
    directory.mkdir()
    (directory / "transcript.jsonl").write_bytes(live.source_bytes())
    store = RecordingDocumentStore(tmp_path)
    for n, edit in enumerate(
        [
            RecordingEntryEdit("line_0", text="human text"),
            RecordingEntryEdit("line_1", text="turn 1", is_deleted=True),
        ]
    ):
        doc = store.load_document(RID)
        store.apply_edits(
            RID,
            mutation_id=f"m{n}",
            expected_revision=doc.revision,
            expected_source_sha256=doc.source_sha256,
            edits=[
                RecordingEntryEdit(
                    edit.entry_id,
                    expected_digest=doc.entries[n].source_digest,
                    text=edit.text,
                    is_deleted=edit.is_deleted,
                )
            ],
        )
    doc, state = human_state(store, directory)
    live.set_human_state(doc.revision, state)
    for n in range(3):  # machine pressure on protected and neutral fields
        live.machine_update("t0", {"text": f"asr {n}"}, generation=0)
        live.machine_update("t1", {"visible": True}, generation=0)
        live.machine_update("t2", {"status": f"s{n}"}, generation=0)
    receipt = live.machine_update("t0", {"text": "late", "status": "x"}, generation=0)
    assert receipt.suppressed == ("text",)
    archive = project_recording_document(store.load_document(RID))
    projected = live.project()
    for key in DIGEST_KEYS:
        assert projected[key] == archive[key], key
    texts = [e["text"] for e in projected["effective_transcript"]]
    assert texts == ["human text", "turn 2"]
    assert projected["visibility"]["line_1"] is False
    # Unprotected fields still take machine updates, deterministically.
    live.machine_update("t2", {"text": "asr final"}, generation=0)
    assert live.project()["effective_transcript"][-1]["text"] == "asr final"


def test_protected_speaker_and_stale_anchor():
    live = fill(2)
    decision = {
        "recording_id": RID,
        "run_id": "r",
        "segment_id": "1",
        "source": "mic",
        "cluster_label": "A",
        "name": "Human",
        "remember": False,
        "provenance": "human",
        "entry_id": "line_0",
        "confirm_whole_entry": True,
    }
    live.set_human_state(1, {}, {"line_0": decision})
    receipt = live.machine_update("t0", {"speaker": "Machine"}, generation=0)
    live.machine_update("t1", {"speaker": "Machine"}, generation=0)
    assert receipt.suppressed == ("speaker",)
    speakers = [e["speaker"] for e in live.project()["entries"]]
    assert speakers == ["Human", "Machine"]
    anchor = {
        "line_0": {
            "text": "x",
            "is_deleted": False,
            "line_index": 0,
            "source_digest": "wrong",
        }
    }
    with pytest.raises(ChangedPrefixError):
        live.set_human_state(2, anchor)


def test_bounded_replay_matches_live_after_compaction():
    live = fill(5, machine=MachineStream(delta_bytes=2048, recording_id=RID))
    for n in range(600):
        field = ("text", "speaker", "status")[n % 3]
        live.machine_update(f"t{n % 5}", {field: f"v{n}"}, generation=0)
    assert live.machine.compacted_revision > 0
    assert len(live.machine.deltas) < 60
    checkpoint = json.loads(json.dumps(live.checkpoint()))
    restored = LiveRecording.restore(checkpoint, live.source_bytes())
    assert restored.project() == live.project()
    with pytest.raises(TruncatedTailError):
        LiveRecording.restore(checkpoint, live.source_bytes()[:-3])
    with pytest.raises(ChangedPrefixError):
        LiveRecording.restore(checkpoint, live.source_bytes().replace(b"turn", b"tern"))


def test_500_machine_updates_leave_human_history_intact(tmp_path):
    directory = tmp_path / RID
    directory.mkdir()
    live = fill(3, machine=MachineStream(delta_bytes=4096, recording_id=RID))
    (directory / "transcript.jsonl").write_bytes(live.source_bytes())
    store = RecordingDocumentStore(tmp_path)
    for n in range(3):
        doc = store.load_document(RID)
        entry = doc.entries[n]
        store.apply_edits(
            RID,
            mutation_id=f"h{n}",
            expected_revision=doc.revision,
            expected_source_sha256=doc.source_sha256,
            edits=[
                RecordingEntryEdit(
                    entry.entry_id,
                    expected_digest=entry.source_digest,
                    text=f"human {n}",
                )
            ],
        )
    before = store.load_document(RID)
    kept = [h.to_storage_dict() for h in before.history]
    for n in range(520):
        live.machine_update(f"t{n % 3}", {"status": f"s{n}"}, generation=0)
        store.update_machine_state(RID, live.machine.to_state())
    after = RecordingDocumentStore(tmp_path).load_document(RID)  # validator runs
    assert [h.to_storage_dict() for h in after.history] == kept
    assert after.revision == before.revision == 3
    assert after.base_revision == before.base_revision
    assert history_bytes(after.history) <= MAX_HISTORY_BYTES
    assert after.machine_revision == 520
    stream = MachineStream.replay(after.machine_state, recording_id=RID)
    assert stream.effective() == live.machine.effective()
    assert project_recording_document(after)["revision"] == 3


def _edit_line0(store, mutation_id, *, text, is_deleted):
    doc = store.load_document(RID)
    store.apply_edits(
        RID,
        mutation_id=mutation_id,
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        edits=[
            RecordingEntryEdit(
                "line_0",
                expected_digest=doc.entries[0].source_digest,
                text=text,
                is_deleted=is_deleted,
            )
        ],
    )


def _hidden_live(tmp_path):
    live = fill(2)
    live.machine_update("t0", {"visible": False}, generation=0)
    directory = tmp_path / RID
    directory.mkdir()
    (directory / "transcript.jsonl").write_bytes(live.source_bytes())
    return live, directory, RecordingDocumentStore(tmp_path)


def test_text_only_edit_over_machine_hidden_entry_stays_machine_controlled(tmp_path):
    live, directory, store = _hidden_live(tmp_path)
    _edit_line0(store, "text", text="edited", is_deleted=False)
    doc, state = human_state(store, directory)
    live.set_human_state(doc.revision, state)
    assert "visible" not in live.protected.get("line_0", set())
    live.machine_update("t0", {"visible": True}, generation=0)
    assert live.project()["visibility"]["line_0"] is True
    live.machine_update("t0", {"visible": False}, generation=0)
    assert live.project()["visibility"]["line_0"] is False


def test_human_unhide_of_machine_hidden_entry_is_protected(tmp_path):
    live, directory, store = _hidden_live(tmp_path)
    assert live.project()["visibility"]["line_0"] is False
    _edit_line0(store, "hide", text="turn 0", is_deleted=True)
    doc, state = human_state(store, directory)
    live.set_human_state(doc.revision, state)
    _edit_line0(store, "unhide", text="turn 0", is_deleted=False)
    doc, state = human_state(store, directory)
    live.set_human_state(doc.revision, state)
    assert live.protected["line_0"] == {"visible"}
    receipt = live.machine_update("t0", {"visible": False}, generation=0)
    assert receipt.suppressed == ("visible",)
    live.machine_update("t0", {"visible": True}, generation=0)
    live.machine_update("t0", {"visible": False}, generation=0)
    assert live.project()["visibility"]["line_0"] is True
    archive = project_recording_document(store.load_document(RID))
    assert live.project()["visibility_digest"] == archive["visibility_digest"]


def test_realistic_sys_stream_120_turns():
    import numpy as np

    from scarecrow.audio_util import ChunkBuffer
    from scarecrow.batch_jobs.turn_clock import span_map_for_recording

    buffer = ChunkBuffer(48000, 48000, input_format="float32")
    live = fill(120, machine=MachineStream(recording_id=RID))
    chunk = np.zeros(1024, dtype=np.float32)
    for turn_idx in range(120):
        for _ in range(240):
            buffer.append(chunk, 0.0)
        drain = buffer.drain_buffer_with_spans()
        assert drain is not None
        assert len(drain.span_map.spans) == 1
        wire_map = span_map_for_recording(drain.span_map, RID)
        wire_size = len(json.dumps(wire_map).encode())
        assert wire_size <= 1024
        turn_id = f"t{turn_idx}"
        receipt = live.machine_update(turn_id, {"span_map": wire_map}, generation=0)
        assert receipt.suppressed == ()
    assert live.machine.revision == 240


def test_long_session_5800_turns_bounded_checkpoint():
    from scarecrow.batch_jobs.turn_clock import span_map_for_recording
    from scarecrow.recording_machine_projection import _size
    from scarecrow.source_span_buffer import FrozenSpanMap, unknown_span

    stream = MachineStream(recording_id=RID)
    wire_map = span_map_for_recording(
        FrozenSpanMap(unknown_span(1024, 48000, 1).envelopes), RID
    )
    for i in range(5800):
        stream.update(f"t{i}", {"span_map": wire_map, "text": f"turn {i}"})
    assert stream.revision == 5800
    assert len(stream.deltas) > 0
    assert _size(stream.checkpoint) + stream._delta_size <= stream.max_bytes
    state = stream.to_state()
    replayed = MachineStream.replay(state, recording_id=RID)
    assert replayed.effective() == stream.effective()


def test_forced_over_budget_update_is_atomic():
    import copy

    from scarecrow.recording_document import DocumentCapacityError

    stream = MachineStream(recording_id=RID)
    stream.update("t1", {"text": "hello"})
    rev_before = stream.revision
    deltas_before = copy.deepcopy(stream.deltas)
    effective_before = stream.effective()
    checkpoint_before = copy.deepcopy(stream.checkpoint)

    huge_text = "x" * (stream.max_bytes + 1000)
    with pytest.raises(DocumentCapacityError):
        stream.update("t2", {"text": huge_text})

    assert stream.revision == rev_before
    assert stream.deltas == deltas_before
    assert stream.effective() == effective_before
    assert stream.checkpoint == checkpoint_before

    stream.update("t3", {"text": "world"})
    assert stream.revision == rev_before + 1
    assert stream.effective()["t3"]["text"] == "world"


def test_span_map_pruning_keeps_live_and_replayed_state_equal():
    from scarecrow.batch_jobs.turn_clock import span_map_for_recording
    from scarecrow.recording_document import DocumentCapacityError
    from scarecrow.source_span_buffer import FrozenSpanMap, unknown_span

    maps = [
        span_map_for_recording(
            FrozenSpanMap(unknown_span(1024 * (n + 1), 48000, 1).envelopes), RID
        )
        for n in range(3)
    ]
    stream = MachineStream(recording_id=RID, delta_bytes=1500, max_bytes=4000)
    pruned_with_newer_delta = False
    for i in range(400):
        turn = f"t{i % 7}"
        fields = {"span_map": maps[i % 3]} if i % 2 else {"text": f"turn {i}"}
        try:
            stream.update(turn, fields)
        except DocumentCapacityError:
            continue
        replayed = MachineStream.replay(stream.to_state(), recording_id=RID)
        assert replayed.effective() == stream.effective(), i
        pruned_with_newer_delta |= any(
            "span_map" not in stream.checkpoint.get(d["turn_id"], {})
            and "span_map" in d["fields"]
            for d in stream.deltas
        )
    assert pruned_with_newer_delta
