"""Exact generated raw spans reconcile existing scoped producer/live identities."""

import hashlib
import json
from dataclasses import replace

import numpy as np
import pytest
import soundfile as sf

from scarecrow.live_speaker_labels import JOURNAL_FILENAME
from scarecrow.poststop_speaker_reconciliation import (
    qualified_archive_turns,
    reconcile_recording,
)
from scarecrow.recording_document_io import parse_source_entries
from scarecrow.recording_document_projection import scope_key
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.source_sample_clock import ClockContext, ClockEnvelope
from scarecrow.source_span_buffer import FrozenSpanMap


def context(segment="1", **changes):
    values = dict(
        recording_id="recording",
        capture_generation=1,
        source="sys",
        segment_id=segment,
        audio_asset_id="audio_sys" + (f"_seg{segment}" if segment != "1" else ""),
        clock_epoch_id=f"raw-{segment}",
        sample_rate=1000,
        channel_layout=("mono",),
        config_digest="a" * 64,
        routing_revision=None,
        aec_revision=None,
        resource_incarnation="synthetic",
    )
    values.update(changes)
    return ClockContext(**values)


def span(ctx, start=0, count=10, **changes):
    values = dict(
        availability="available",
        evidence_kind="archive_write_ack",
        monotonic_start_ns=(start + 1) * 1_000_000,
        monotonic_end_ns=(start + count + 1) * 1_000_000,
    )
    values.update(changes)
    return ClockEnvelope(ctx, count, start, **values)


def seed(tmp_path, *, count=2, context_changes=None):
    directory = tmp_path / "recording"
    directory.mkdir()
    events, rows, assets, ops = [], [], [], []
    for index in range(count):
        segment = str(index + 1)
        ctx = context(segment, **(context_changes or {}))
        event = dict(
            type="transcript",
            text=f"Synthetic segment {segment}",
            source="sys",
            elapsed=float(index * 999),
            run_id="recording-run",
            segment_id=segment,
            cluster_label="SPEAKER_00",
            membership_proven=True,
        )
        # Deliberately noncanonical JSON bytes prove the two digest axes differ.
        raw = (json.dumps(event, indent=None) + "\n").encode()
        events.append(raw)
        rows.append(
            dict(
                version=1,
                turn_id=f"line-{index}",
                source_digest=hashlib.sha256(raw).hexdigest(),
                span_map=FrozenSpanMap((span(ctx),)).to_dict(),
            )
        )
        sf.write(
            directory / (ctx.audio_asset_id + ".wav"),
            np.zeros(30),
            1000,
            subtype="PCM_16",
        )
        assets.append(
            dict(
                audio_asset_id=ctx.audio_asset_id,
                source="sys",
                segment_id=segment,
                sample_rate=1000,
                channel_layout=["mono"],
                written_frames=30,
                terminal_status="complete",
                unknown_reason=None,
                contexts=[ctx.wire_identity()],
            )
        )
        ops.append(
            dict(
                op="detect",
                op_id=f"detect-{index}",
                ts=1.0,
                entry_id=f"line_{index}",
                speaker_id=f"ls:{index + 10}",
                name=("Avery", "Blair", "Casey")[index],
                confidence=0.9,
            )
        )
    (directory / "transcript.jsonl").write_bytes(b"".join(events))
    (directory / "archive_spans.json").write_text(
        json.dumps(dict(schema_version=1, recording_id="recording", assets=assets))
    )
    write_rows(directory, rows)
    (directory / JOURNAL_FILENAME).write_text(
        "".join(json.dumps(op) + "\n" for op in ops)
    )
    _, entries = parse_source_entries(b"".join(events))
    return directory, entries, rows


def write_rows(directory, rows):
    (directory / "archive_turn_spans.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows)
    )


def test_exact_raw_frames_match_live_names_without_segment_ordinal_reuse(tmp_path):
    directory, entries, _ = seed(tmp_path)
    result = reconcile_recording(directory, "recording", entries)
    first = scope_key("recording-run", "1", "sys", "SPEAKER_00")
    second = scope_key("recording-run", "2", "sys", "SPEAKER_00")
    assert result["mapping"][first]["name"] == "Avery"
    assert result["mapping"][second]["name"] == "Blair"
    assert all(
        value["provenance"] == "live_detect" for value in result["mapping"].values()
    )
    assert result["qualified"]["line_0"]["partitions"][0]["start_frame"] == 0
    assert (
        result["qualified"]["line_1"]["partitions"][0]["context"]["segment_id"] == "2"
    )
    assert not result["unavailable"]


@pytest.mark.parametrize(
    "change",
    ["missing", "pending", "foreign", "source_digest", "frozen_digest", "truncated"],
)
def test_invalid_or_uncommitted_journal_never_authorizes_names(tmp_path, change):
    directory, entries, rows = seed(tmp_path)
    path = directory / "archive_turn_spans.jsonl"
    if change == "missing":
        path.unlink()
    elif change == "pending":
        path.with_name(path.name + ".incomplete").write_text("pending")
    elif change == "foreign":
        rows[0]["turn_id"] = "foreign-turn"
        write_rows(directory, rows)
    elif change == "source_digest":
        rows[0]["source_digest"] = entries[0].source_digest
        write_rows(directory, rows)
    elif change == "frozen_digest":
        rows[0]["span_map"]["digest"] = "0" * 64
        write_rows(directory, rows)
    else:
        path.write_bytes(path.read_bytes().rstrip(b"\n"))
    result = reconcile_recording(directory, "recording", entries)
    assert not result["mapping"] and not result["qualified"]
    assert result["reason"] == "archive_spans_unavailable"


def test_missing_turn_is_unavailable_while_other_exact_segment_remains_usable(tmp_path):
    directory, entries, rows = seed(tmp_path)
    write_rows(directory, rows[:1])
    result = reconcile_recording(directory, "recording", entries)
    assert len(result["mapping"]) == 1
    assert result["unavailable"]["line_1"] == "missing_durable_turn_map"


@pytest.mark.parametrize(
    "changes", [{"routing_revision": "filtered"}, {"aec_revision": "cleaned"}]
)
def test_filtered_epochs_and_cleaned_aec_remain_disabled(tmp_path, changes):
    directory, entries, _ = seed(tmp_path, context_changes=changes)
    result = reconcile_recording(directory, "recording", entries)
    assert not result["mapping"]
    assert set(result["unavailable"].values()) == {
        "filtered_or_aec_archive_unqualified"
    }


def test_unknown_spans_partition_and_never_bridge_a_gap(tmp_path):
    directory, entries, rows = seed(tmp_path, count=1)
    ctx = context()
    rows[0]["span_map"] = FrozenSpanMap(
        (
            span(ctx, 0, 5),
            span(ctx, 5, 5, availability="unavailable", evidence_kind="unknown"),
            span(ctx, 10, 5),
        )
    ).to_dict()
    write_rows(directory, rows)
    result = reconcile_recording(directory, "recording", entries)
    assert result["unavailable"]["line_0"] == "partial_or_unknown_source_clock"
    assert not result["mapping"] and not result["qualified"]


def test_partial_clock_cannot_authorize_membership_even_with_known_archive_frames(
    tmp_path,
):
    directory, entries, rows = seed(tmp_path, count=1)
    rows[0]["span_map"] = FrozenSpanMap(
        (span(context(), availability="partial"),)
    ).to_dict()
    write_rows(directory, rows)
    assert not reconcile_recording(directory, "recording", entries)["mapping"]


@pytest.mark.parametrize(
    "mutate", ["extent", "incomplete", "rate", "foreign_recording", "asset_symlink"]
)
def test_exact_asset_validation_refuses_foreign_partial_or_changed_input(
    tmp_path, mutate
):
    directory, entries, _ = seed(tmp_path)
    path = directory / "archive_spans.json"
    registry = json.loads(path.read_bytes())
    if mutate == "extent":
        registry["assets"][0]["written_frames"] = 29
    elif mutate == "incomplete":
        registry["assets"][0].update(
            terminal_status="incomplete", unknown_reason="writer failed"
        )
    elif mutate == "rate":
        registry["assets"][0]["sample_rate"] = 2000
    elif mutate == "foreign_recording":
        registry["recording_id"] = "foreign"
    else:
        audio = directory / "audio_sys.wav"
        audio.rename(directory / "outside.wav")
        audio.symlink_to(directory / "outside.wav")
    path.write_text(json.dumps(registry))
    assert not reconcile_recording(directory, "recording", entries)["mapping"]


def test_no_original_membership_no_ordinal_or_unbound_diarization_promotion(tmp_path):
    directory, entries, _ = seed(tmp_path)
    entries = [
        replace(entry, run_id=None, membership_proven=False) for entry in entries
    ]
    (directory / "diarization_sys.json").write_text(
        json.dumps(
            {
                "channel": "sys",
                "segment": 1,
                "speaker_names": ["Guessed"],
                "segments": [{"start": 0, "end": 10000, "speaker": "SPEAKER_00"}],
            }
        )
    )
    result = reconcile_recording(directory, "recording", entries)
    assert not result["mapping"]
    assert set(result["unavailable"].values()) == {"cluster_membership_unbound"}


def test_scope_mismatch_never_borrows_another_segments_cluster(tmp_path):
    directory, entries, _ = seed(tmp_path)
    entries[1] = replace(entries[1], segment_id="1")
    result = reconcile_recording(directory, "recording", entries)
    assert len(result["mapping"]) == 1
    assert result["unavailable"]["line_1"] == "cluster_membership_unbound"


def test_human_assignments_and_text_survive_missing_receipts(tmp_path):
    directory, _, _ = seed(tmp_path)
    store = RecordingDocumentStore(tmp_path)
    doc = store.load_document("recording")
    store.recording_voice_assign(
        "recording",
        run_id="recording-run",
        segment_id="1",
        source="sys",
        cluster_label="SPEAKER_00",
        name="Human",
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        mutation_id="human-voice",
        remember=False,
    )
    (directory / "archive_turn_spans.jsonl").unlink()
    # Keep an explicit failed-journal marker: legacy fallback cannot qualify it.
    (directory / "archive_turn_spans.jsonl.incomplete").write_text("failed")
    loaded = store.load_document("recording")
    assert (
        loaded.entries[0].speaker == "Human"
        and loaded.entries[0].original_text == "Synthetic segment 1"
    )


def test_effective_snapshot_export_report_and_consumer_labels_agree(tmp_path):
    from scarecrow.recording_export import ExportOptions, render_export
    from scarecrow.recording_voice_assignments import consumer_projection

    directory, _, _ = seed(tmp_path)
    store = RecordingDocumentStore(tmp_path)
    snapshot = store.snapshot_for_job("recording", 0)
    projected = consumer_projection(directory)
    expected = ["Avery", "Blair"]
    assert [row["speaker"] for row in snapshot["effective_transcript"]] == expected
    assert [row["speaker"] for row in projected["effective_transcript"]] == expected
    assert snapshot["poststop_reconciliation"]["digest"]
    rendered = render_export(
        snapshot,
        ExportOptions(
            format="json",
            speakers=True,
            timestamps=True,
            summary=True,
            notes=True,
            tasks=True,
            participants=True,
        ),
    )
    public = json.loads(rendered.content)
    assert [row["speaker"] for row in public["transcript"]] == expected
    assert "poststop_reconciliation" not in public
    from scarecrow.report_templates.render import source_rows
    from scarecrow.summarizer.generation import summary_events

    events = summary_events(
        (directory / "transcript.jsonl").read_bytes(), snapshot.to_dict(), directory
    )
    assert [row["speaker"] for row in events if row["type"] == "transcript"] == expected
    report_rows, _ = source_rows(snapshot.to_dict())
    assert [row["speaker"] for row in report_rows] == expected


def test_journal_row_limit_is_consumed_from_c_reader(tmp_path):
    directory, entries, _ = seed(tmp_path)
    (directory / "archive_turn_spans.jsonl").write_bytes(
        b"x" * (256 * 1024 + 1) + b"\n"
    )
    assert not qualified_archive_turns(directory, "recording", entries)["qualified"]
