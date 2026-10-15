"""C-qualified raw-clock subtitles, refusing approximated or ambiguous alignment."""

import hashlib
import json

import numpy as np
import pytest
import soundfile as sf

from scarecrow.live_speaker_labels import JOURNAL_FILENAME
from scarecrow.recording_document import DocumentConflictError
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.recording_export import create_export, render_export
from scarecrow.recording_export.subtitles import SubtitleUnavailableError
from scarecrow.source_sample_clock import ClockContext, ClockEnvelope
from scarecrow.source_span_buffer import FrozenSpanMap
from tests.test_recording_export import options


def seed(tmp_path, *, words=None, second_source="sys", second_asset="audio_sys"):
    session = tmp_path / "recording"
    session.mkdir()
    events, rows, assets = [], [], {}
    for index, (text, timing) in enumerate(
        [
            (
                "Hello <b>&",
                words
                if words is not None
                else [[0.1, 0.2, "Hello"], [0.3, 0.4, "<b>&"]],
            ),
            ("Later words", [[0, 0.1, "Later"], [0.1, 0.2, "words"]]),
        ]
    ):
        source = "sys" if index == 0 else second_source
        segment = "2" if second_asset.endswith("seg2") and index else "1"
        asset = "audio_sys" if index == 0 else second_asset
        ctx = ClockContext(
            recording_id="recording",
            capture_generation=1,
            source=source,
            segment_id=segment,
            audio_asset_id=asset,
            clock_epoch_id="raw-1",
            sample_rate=1000,
            channel_layout=("mono",),
            config_digest="a" * 64,
            routing_revision=None,
            aec_revision=None,
            resource_incarnation="synthetic",
        )
        event = dict(
            type="transcript", text=text, words=timing, source=source, elapsed=99999.0
        )
        raw = (json.dumps(event) + "\n").encode()
        events.append(raw)
        start = 1000 if index == 0 else 3000
        span = ClockEnvelope(
            ctx,
            1000,
            start,
            availability="available",
            evidence_kind="archive_write_ack",
            monotonic_start_ns=(start + 1) * 1000000,
            monotonic_end_ns=(start + 1001) * 1000000,
        )
        rows.append(
            dict(
                version=1,
                turn_id=f"line-{index}",
                source_digest=hashlib.sha256(raw).hexdigest(),
                span_map=FrozenSpanMap((span,)).to_dict(),
            )
        )
        sf.write(session / (asset + ".wav"), np.zeros(5000), 1000, subtype="PCM_16")
        assets[asset] = dict(
            audio_asset_id=asset,
            source=source,
            segment_id=segment,
            sample_rate=1000,
            channel_layout=["mono"],
            written_frames=5000,
            terminal_status="complete",
            unknown_reason=None,
            contexts=[ctx.wire_identity()],
        )
    (session / "transcript.jsonl").write_bytes(b"".join(events))
    (session / "archive_spans.json").write_text(
        json.dumps(
            dict(
                schema_version=1, recording_id="recording", assets=list(assets.values())
            )
        )
    )
    (session / "archive_turn_spans.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows)
    )
    return RecordingDocumentStore(tmp_path), session


def render(store, session, format="srt"):
    return render_export(
        store.snapshot_for_job("recording", 0), options(format), session_dir=session
    )


def test_exact_raw_clock_ignores_elapsed_and_escapes_srt_vtt(tmp_path):
    store, session = seed(tmp_path)
    srt = render(store, session).content.decode()
    assert "00:00:01,100 --> 00:00:01,400" in srt
    assert "00:00:03,000 --> 00:00:03,200" in srt
    assert "Hello &lt;b&gt;&amp;" in srt
    vtt = render(store, session, "vtt").content.decode()
    assert vtt.startswith("WEBVTT\n\n")
    assert "00:00:01.100 --> 00:00:01.400" in vtt
    assert "99999" not in vtt


def test_durable_split_uses_exact_word_ranges(tmp_path):
    store, session = seed(tmp_path)
    (session / JOURNAL_FILENAME).write_text(
        json.dumps(
            dict(op="split", op_id="split-1", ts=1.0, entry_id="line_0", at_words=[1])
        )
        + "\n"
    )
    content = render(store, session).content.decode()
    assert "00:00:01,100 --> 00:00:01,200\nHello" in content
    assert "00:00:01,300 --> 00:00:01,400\n&lt;b&gt;&amp;" in content


@pytest.mark.parametrize(
    "words",
    [
        [],
        [[True, 0.2, "Hello"], [0.3, 0.4, "<b>&"]],
        [[-0.1, 0.2, "Hello"], [0.3, 0.4, "<b>&"]],
        [[0.1, 0.4, "Hello"], [0.3, 0.5, "<b>&"]],
        [[0.1, 0.2, "Hello"], [0.3, 2, "<b>&"]],
        [[0.1, 0.2, "Other"], [0.3, 0.4, "<b>&"]],
    ],
)
def test_missing_malformed_or_unaligned_words_refuse_without_breaking_text(
    tmp_path, words
):
    store, session = seed(tmp_path, words=words)
    with pytest.raises(SubtitleUnavailableError, match="subtitle_"):
        render(store, session)
    assert render(store, session, "txt").content


@pytest.mark.parametrize(
    "source,asset,code",
    [
        ("mic", "audio", "subtitle_mixed_sources"),
        ("sys", "audio_sys_seg2", "subtitle_multiple_assets"),
    ],
)
def test_no_joined_clock_is_invented(tmp_path, source, asset, code):
    store, session = seed(tmp_path, second_source=source, second_asset=asset)
    with pytest.raises(SubtitleUnavailableError, match=code):
        render(store, session)


def test_missing_c_journal_and_incomplete_audio_refuse(tmp_path):
    store, session = seed(tmp_path)
    path = session / "archive_turn_spans.jsonl"
    original = path.read_bytes()
    path.unlink()
    with pytest.raises(SubtitleUnavailableError, match="subtitle_archive_unavailable"):
        render(store, session)
    path.write_bytes(original)
    registry = session / "archive_spans.json"
    value = json.loads(registry.read_bytes())
    value["assets"][0]["terminal_status"] = "incomplete"
    registry.write_text(json.dumps(value))
    with pytest.raises(SubtitleUnavailableError, match="subtitle_archive_unavailable"):
        render(store, session)


def test_storage_publishes_canonical_subtitle_receipt_and_preserves_text(tmp_path):
    store, session = seed(tmp_path)
    snapshot = store.snapshot_for_job("recording", 0)

    def export(format):
        return create_export(
            store,
            "recording",
            expected_revision=0,
            expected_source_sha256=snapshot.to_dict()["source_digest"],
            expected_projection_digest=snapshot.projection_digest,
            options=options(format),
        )

    prior = export("txt")
    receipt = export("srt")
    output = session / receipt["relative_path"]
    assert receipt["sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()
    assert receipt["byte_count"] == output.stat().st_size
    assert export("srt") == receipt
    (session / "archive_turn_spans.jsonl").unlink()
    with pytest.raises(DocumentConflictError):
        export("vtt")
    assert (session / prior["relative_path"]).is_file()
    assert output.is_file()


def test_legacy_missing_words_and_edited_text_refuse_with_explanatory_codes(tmp_path):
    from scarecrow.recording_document_snapshot import RecordingJobSnapshot

    store, session = seed(tmp_path)
    value = store.snapshot_for_job("recording", 0).to_dict()
    value["effective_transcript"][0]["is_modified"] = True
    value["effective_transcript"][0]["text"] = "Edited without alignment"
    with pytest.raises(
        SubtitleUnavailableError, match="subtitle_edit_alignment_unavailable"
    ):
        render_export(
            RecordingJobSnapshot(json.dumps(value).encode()),
            options("srt"),
            session_dir=session,
        )
    raw = session / "transcript.jsonl"
    lines = [json.loads(line) for line in raw.read_bytes().splitlines()]
    for line in lines:
        del line["words"]
    raw.write_text("".join(json.dumps(line) + "\n" for line in lines))
    journal = session / "archive_turn_spans.jsonl"
    rows = [json.loads(line) for line in journal.read_bytes().splitlines()]
    for row, line in zip(rows, raw.read_bytes().splitlines(keepends=True), strict=True):
        row["source_digest"] = hashlib.sha256(line).hexdigest()
    journal.write_text("".join(json.dumps(row) + "\n" for row in rows))
    with pytest.raises(SubtitleUnavailableError, match="subtitle_words_unavailable"):
        render(store, session)
    assert all(
        render(store, session, format).content for format in ("md", "txt", "json")
    )


def test_unknown_turn_span_and_filtered_epoch_never_gain_cues(tmp_path):
    store, session = seed(tmp_path)
    journal = session / "archive_turn_spans.jsonl"
    original = journal.read_bytes()
    rows = [json.loads(line) for line in original.splitlines()]
    span_map = rows[0]["span_map"]
    assert span_map
    # A durable unknown interval must remain unavailable even with valid words.
    spans = span_map["spans"]
    spans[0]["availability"] = "unavailable"
    spans[0]["evidence_kind"] = "unknown"
    journal.write_text("".join(json.dumps(row) + "\n" for row in rows))
    with pytest.raises(SubtitleUnavailableError, match="subtitle_archive_unavailable"):
        render(store, session)
    journal.write_bytes(original)
    registry = session / "archive_spans.json"
    value = json.loads(registry.read_bytes())
    value["assets"][0]["contexts"][0]["routing_revision"] = 1
    registry.write_text(json.dumps(value))
    with pytest.raises(SubtitleUnavailableError, match="subtitle_archive_unavailable"):
        render(store, session)


def test_publication_requalifies_archive_proof_before_creating_output(
    tmp_path, monkeypatch
):
    from scarecrow.recording_export import storage

    store, session = seed(tmp_path)
    snapshot = store.snapshot_for_job("recording", 0)
    original_render = storage.render_export
    calls = 0

    def change_after_render(*args, **kwargs):
        nonlocal calls
        result = original_render(*args, **kwargs)
        calls += 1
        if calls == 1:
            registry = session / "archive_spans.json"
            value = json.loads(registry.read_bytes())
            value["assets"][0]["terminal_status"] = "incomplete"
            registry.write_text(json.dumps(value))
        return result

    monkeypatch.setattr(storage, "render_export", change_after_render)
    with pytest.raises((SubtitleUnavailableError, DocumentConflictError)):
        create_export(
            store,
            "recording",
            expected_revision=0,
            expected_source_sha256=snapshot.to_dict()["source_digest"],
            expected_projection_digest=snapshot.projection_digest,
            options=options("srt"),
        )
    assert not list(session.glob("exports/*/recording.srt"))
