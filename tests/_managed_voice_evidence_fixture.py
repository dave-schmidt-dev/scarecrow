"""Synthetic-only durable archive fixture for local voice evidence tests."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np
import soundfile as sf

from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.recording_voice_assignments import assign_voice
from scarecrow.session_layout import ARCHIVE_SPANS, ARCHIVE_TURN_SPANS
from scarecrow.source_sample_clock import ClockContext, ClockEnvelope
from scarecrow.source_span_buffer import FrozenSpanMap
from scarecrow.speaker_identities import get_identity_store


def seed_voice_evidence_recording(
    recordings_root: Path,
    *,
    recording_id: str = "synthetic-evidence",
    person_id: str | None = None,
    tone_hz: float = 440.0,
    seed: int = 0,
    speaker_name: str = "Speaker A",
    passage_text: str = "synthetic corrected passage",
    frame_count: int = 160000,
    overlap: bool = False,
    missing_clock: bool = False,
    multi_range: bool = False,
    title: str | None = None,
    date: str | None = None,
):
    """Write one synthetic stopped recording with writer-acknowledged ranges."""
    if sum((overlap, missing_clock, multi_range)) > 1:
        raise ValueError("choose only one source-map variation")
    if (
        not isinstance(recording_id, str)
        or not recording_id
        or not isinstance(speaker_name, str)
        or not speaker_name.strip()
        or not isinstance(passage_text, str)
        or not passage_text.strip()
        or type(frame_count) is not int
        or frame_count < 8000
        or not isinstance(tone_hz, (int, float))
        or not 80 <= tone_hz <= 3000
        or type(seed) is not int
        or (title is not None and (not isinstance(title, str) or not title.strip()))
        or (date is not None and not isinstance(date, str))
    ):
        raise ValueError("invalid synthetic fixture parameters")
    recordings_root = Path(recordings_root)
    session = recordings_root / recording_id
    session.mkdir(parents=True)
    sample_rate = 16000
    rng = np.random.default_rng(seed)
    phase = float(rng.uniform(-np.pi, np.pi))
    time_s = np.arange(frame_count, dtype=np.float32) / sample_rate
    signal = (
        0.2 * np.sin(2 * np.pi * float(tone_hz) * time_s + phase)
        + rng.normal(0.0, 0.002, size=frame_count).astype(np.float32)
    ).astype(np.float32)
    audio_path = session / "audio_sys.wav"
    sf.write(audio_path, signal, sample_rate, subtype="PCM_16")
    audio_sha256 = hashlib.sha256(audio_path.read_bytes()).hexdigest()
    audio_stat = audio_path.stat()
    audio_identity = [
        audio_stat.st_dev,
        audio_stat.st_ino,
        audio_stat.st_size,
        audio_stat.st_mtime_ns,
        audio_stat.st_ctime_ns,
    ]

    transcripts = [
        {
            "type": "transcript",
            "text": passage_text,
            "source": "sys",
            "elapsed": 1.0,
            "run_id": "synthetic-run",
            "segment_id": "1",
            "cluster_label": "SPEAKER_00",
            "membership_proven": True,
            "speaker": "SPEAKER_00",
        }
    ]
    ranges_by_event = [[(0, 2000), (3000, 5000)]] if multi_range else [[(0, 4000)]]
    if overlap:
        transcripts.append(
            {
                "type": "transcript",
                "text": "synthetic overlapping passage",
                "source": "sys",
                "elapsed": 1.2,
                "run_id": "synthetic-run",
                "segment_id": "1",
                "cluster_label": "SPEAKER_01",
                "membership_proven": True,
                "speaker": "SPEAKER_01",
            }
        )
        ranges_by_event = [[(0, 4000)], [(4000, 8000)]]
    elif not multi_range:
        ranges_by_event = [[(0, frame_count)]]

    events = []
    if date is not None:
        events.append({"type": "session_start", "timestamp": date})
    if title is not None:
        events.append({"type": "note", "tag": "NAME", "text": title})
    events.extend(transcripts)
    raw_lines = [
        (json.dumps(event, separators=(",", ":")) + "\n").encode("utf-8")
        for event in transcripts
    ]
    (session / "transcript.jsonl").write_bytes(
        b"".join(
            (json.dumps(event, separators=(",", ":")) + "\n").encode("utf-8")
            for event in events
        )
    )

    assets = []
    rows = []
    context = ClockContext(
        recording_id=recording_id,
        capture_generation=1,
        source="sys",
        segment_id="1",
        audio_asset_id="audio_sys",
        clock_epoch_id="synthetic-raw-clock",
        sample_rate=sample_rate,
        channel_layout=("mono",),
        config_digest="a" * 64,
        routing_revision=None,
        aec_revision=None,
        resource_incarnation="synthetic-fixture",
    )
    alternate_context = ClockContext(
        **{
            **context.__dict__,
            "clock_epoch_id": "synthetic-second-clock",
        }
    )
    contexts = [context, alternate_context] if multi_range else [context]
    assets.append(
        {
            "audio_asset_id": "audio_sys",
            "source": "sys",
            "segment_id": "1",
            "sample_rate": sample_rate,
            "channel_layout": ["mono"],
            "written_frames": frame_count,
            "terminal_status": "complete",
            "unknown_reason": None,
            "contexts": [value.wire_identity() for value in contexts],
            "audio_sha256": audio_sha256,
            "audio_identity": audio_identity,
        }
    )
    transcript_rows = [
        (index, event)
        for index, event in enumerate(events)
        if event.get("type") == "transcript"
    ]
    for index, ((raw_index, _event), raw_line, ranges) in enumerate(
        zip(transcript_rows, raw_lines, ranges_by_event, strict=True)
    ):
        envelopes = []
        for range_index, (start, end) in enumerate(ranges):
            duration_ns = (end - start) * 1_000_000_000 // sample_rate
            mono_start = 1_000_000_000 + start * 1_000_000_000 // sample_rate
            if overlap and index == 1:
                mono_start -= 50_000_000
            available = not missing_clock and not multi_range
            unavailable = missing_clock
            envelopes.append(
                ClockEnvelope(
                    context=(
                        alternate_context
                        if multi_range and range_index == 1
                        else context
                    ),
                    sample_count=end - start,
                    archive_sample_start=start,
                    monotonic_start_ns=mono_start if not unavailable else None,
                    monotonic_end_ns=(mono_start + duration_ns)
                    if not unavailable
                    else None,
                    availability="available" if available else "partial",
                    unknown_reason=(
                        "clock unavailable"
                        if unavailable
                        else "source spans use separate clock domains"
                        if multi_range
                        else "source clock unavailable"
                    ),
                    evidence_kind="archive_write_ack",
                )
            )
        rows.append(
            {
                "version": 1,
                "turn_id": f"line-{raw_index}",
                "source_digest": hashlib.sha256(raw_line).hexdigest(),
                "span_map": FrozenSpanMap(tuple(envelopes)).to_dict(),
            }
        )
    ARCHIVE_SPANS.at(session).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "recording_id": recording_id,
                "assets": assets,
            }
        ),
        encoding="utf-8",
    )
    ARCHIVE_TURN_SPANS.at(session).write_text(
        "".join(json.dumps(row, separators=(",", ":")) + "\n" for row in rows),
        encoding="utf-8",
    )

    store = RecordingDocumentStore(recordings_root)
    document = store.load_document(recording_id)
    entry = next(
        value for value in document.entries if value.entry_type == "transcript"
    )
    entry_id = entry.entry_id
    assign_voice(
        store,
        recording_id,
        run_id=entry.run_id,
        segment_id=entry.segment_id,
        source=entry.source,
        cluster_label=entry.cluster_label,
        name=speaker_name,
        expected_revision=document.revision,
        expected_source_sha256=document.source_sha256,
        mutation_id="synthetic-human-correction",
        remember=False,
        entry_id=entry_id,
        confirm_whole_entry=True,
        library_person_id=None,
    )
    identity_store = get_identity_store(recordings_root)
    if person_id is None:
        person_id = identity_store.create_person(speaker_name)
    elif identity_store.get_person(person_id) is None:
        raise ValueError("provided person_id is not in the synthetic identity store")
    from scarecrow.managed_voice_evidence import ManagedVoiceEvidence

    evidence = ManagedVoiceEvidence(store)
    return store, evidence, person_id, recording_id, entry_id
