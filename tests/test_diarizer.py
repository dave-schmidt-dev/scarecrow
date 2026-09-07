"""Tests for the speaker diarization module."""

from __future__ import annotations

import json
import logging
import sys
import types
from pathlib import Path
from typing import ClassVar

import numpy as np
import pytest

import scarecrow.diarizer
from scarecrow.diarizer import (
    SpeakersInfo,
    _audio_path,
    _diarization_path,
    _embeddings_path,
    _extract_segment_offsets,
    _find_speaker_at,
    _load_segment_overrides,
    _map_speaker_label,
    _run_diarization,
    extract_speaker_samples,
    find_last_speakers_note_text,
    find_speakers_note,
    format_speakers_confirmation,
    label_events,
    load_speaker_overrides,
    parse_speakers_note,
    save_segment_overrides,
    save_speaker_overrides,
)

# ---------------------------------------------------------------------------
# parse_speakers_note
# ---------------------------------------------------------------------------


class TestParseSpeakersNote:
    def test_mic_and_sys(self) -> None:
        info = parse_speakers_note("mic:Dave sys:Mike,Justin")
        assert info.mic_speakers == ["Dave"]
        assert info.sys_speakers == ["Mike", "Justin"]

    def test_deleted_speakers_annotation_is_not_a_diarization_hint(self) -> None:
        events = [
            {
                "type": "note",
                "tag": "SPEAKERS",
                "text": "mic:Alice",
                "annotation_id": "speakers-1",
            },
            {
                "type": "annotation_delete",
                "annotation_id": "speakers-1",
                "operation_id": "delete-speakers-1",
            },
        ]
        assert find_last_speakers_note_text(events) is None

    def test_sys_only(self) -> None:
        info = parse_speakers_note("sys:Mike,Justin")
        assert info.mic_speakers == []
        assert info.sys_speakers == ["Mike", "Justin"]

    def test_mic_only(self) -> None:
        info = parse_speakers_note("mic:Dave")
        assert info.mic_speakers == ["Dave"]
        assert info.sys_speakers == []

    def test_bare_names_in_person(self) -> None:
        info = parse_speakers_note("Dave,Sarah,Mike")
        assert info.mic_speakers == ["Dave", "Sarah", "Mike"]
        assert info.sys_speakers == []

    def test_bare_names_space_separated(self) -> None:
        info = parse_speakers_note("Dave Sarah Mike")
        assert info.mic_speakers == ["Dave", "Sarah", "Mike"]
        assert info.sys_speakers == []

    def test_mixed_bare_and_prefix(self) -> None:
        """If mic: prefix is present, bare names are ignored."""
        info = parse_speakers_note("mic:Dave sys:Mike ExtraName")
        assert info.mic_speakers == ["Dave"]
        assert info.sys_speakers == ["Mike"]

    def test_empty_string(self) -> None:
        info = parse_speakers_note("")
        assert info.mic_speakers == []
        assert info.sys_speakers == []

    def test_whitespace_only(self) -> None:
        info = parse_speakers_note("   ")
        assert info.mic_speakers == []
        assert info.sys_speakers == []

    def test_case_insensitive_prefix(self) -> None:
        info = parse_speakers_note("MIC:Dave SYS:Mike")
        assert info.mic_speakers == ["Dave"]
        assert info.sys_speakers == ["Mike"]

    def test_trailing_comma_ignored(self) -> None:
        info = parse_speakers_note("sys:Mike,Justin,")
        assert info.sys_speakers == ["Mike", "Justin"]

    def test_bare_names_strips_and_conjunction(self) -> None:
        info = parse_speakers_note("Jordan and Dan")
        assert info.mic_speakers == ["Jordan", "Dan"]

    def test_bare_names_strips_ampersand(self) -> None:
        info = parse_speakers_note("Jordan & Dan")
        assert info.mic_speakers == ["Jordan", "Dan"]

    def test_comma_between_prefixes(self) -> None:
        """A common user mistake: comma directly between mic: and sys: groups."""
        info = parse_speakers_note("mic:Dave,sys:Mike")
        assert info.mic_speakers == ["Dave"]
        assert info.sys_speakers == ["Mike"]

    def test_comma_between_prefixes_multi_names(self) -> None:
        info = parse_speakers_note("mic:Dave,Sarah,sys:Mike,Justin")
        assert info.mic_speakers == ["Dave", "Sarah"]
        assert info.sys_speakers == ["Mike", "Justin"]

    def test_reversed_order_no_space(self) -> None:
        info = parse_speakers_note("sys:Mike,mic:Dave")
        assert info.mic_speakers == ["Dave"]
        assert info.sys_speakers == ["Mike"]

    # --- Quoted multi-word names (double-quote support) ---

    def test_quoted_sys_single_multiword(self) -> None:
        info = parse_speakers_note('sys:"Dr. Smith"')
        assert info.mic_speakers == []
        assert info.sys_speakers == ["Dr. Smith"]

    def test_quoted_sys_multiword_then_plain(self) -> None:
        info = parse_speakers_note('sys:"Dr. Smith",Jane')
        assert info.mic_speakers == []
        assert info.sys_speakers == ["Dr. Smith", "Jane"]

    def test_quoted_mic_and_two_quoted_sys(self) -> None:
        info = parse_speakers_note('mic:Dave sys:"Dr. Smith","Prof Lee"')
        assert info.mic_speakers == ["Dave"]
        assert info.sys_speakers == ["Dr. Smith", "Prof Lee"]

    def test_quoted_bare_names(self) -> None:
        info = parse_speakers_note('"Dr. Smith",Sarah')
        assert info.mic_speakers == ["Dr. Smith", "Sarah"]
        assert info.sys_speakers == []

    def test_quoted_with_comma_glue(self) -> None:
        """Run-together comma+prefix still splits with a quoted name following."""
        info = parse_speakers_note('mic:Dave,sys:"Dr. Smith"')
        assert info.mic_speakers == ["Dave"]
        assert info.sys_speakers == ["Dr. Smith"]

    def test_unbalanced_quote_falls_back_no_raise(self) -> None:
        """An open quote must not raise — falls back to whitespace splitting."""
        # Should not raise; with the legacy split, 'sys:"Dr.' is one token and
        # 'Smith' a bare trailing name. The exact partition is unimportant —
        # the contract is "no crash".
        info = parse_speakers_note('sys:"Dr. Smith')
        assert isinstance(info, SpeakersInfo)

    def test_hash_is_literal_not_comment(self) -> None:
        """shlex comment handling must be disabled — '#' stays in the name."""
        info = parse_speakers_note("sys:C#Dev")
        assert info.sys_speakers == ["C#Dev"]

    def test_quoted_roundtrip_via_diarizer_quoting(self) -> None:
        """A name quoted by the recall helper parses back to the original name."""
        from scarecrow.speaker_recall import _quote_name

        original = "Dr. Smith"
        note = f"sys:{_quote_name(original)},Jane"
        info = parse_speakers_note(note)
        assert info.sys_speakers == ["Dr. Smith", "Jane"]


# ---------------------------------------------------------------------------
# find_speakers_note
# ---------------------------------------------------------------------------


class TestFindSpeakersNote:
    def test_finds_last_speakers_note(self) -> None:
        events = [
            {"type": "note", "tag": "SPEAKERS", "text": "sys:Alice"},
            {"type": "transcript", "text": "hello"},
            {"type": "note", "tag": "SPEAKERS", "text": "sys:Bob,Carol"},
        ]
        info = find_speakers_note(events)
        assert info is not None
        assert info.sys_speakers == ["Bob", "Carol"]

    def test_returns_none_when_no_speakers(self) -> None:
        events = [
            {"type": "note", "tag": "TASK", "text": "do something"},
            {"type": "transcript", "text": "hello"},
        ]
        assert find_speakers_note(events) is None

    def test_returns_none_for_empty_list(self) -> None:
        assert find_speakers_note([]) is None


# ---------------------------------------------------------------------------
# find_last_speakers_note_text
# ---------------------------------------------------------------------------


class TestFindLastSpeakersNoteText:
    def test_finds_last_speakers_note_text(self) -> None:
        events = [
            {"type": "note", "tag": "SPEAKERS", "text": "sys:Alice"},
            {"type": "transcript", "text": "hello"},
            {"type": "note", "tag": "SPEAKERS", "text": "sys:Bob,Carol"},
        ]
        assert find_last_speakers_note_text(events) == "sys:Bob,Carol"

    def test_returns_none_when_no_speakers(self) -> None:
        events = [
            {"type": "note", "tag": "TASK", "text": "do something"},
            {"type": "transcript", "text": "hello"},
        ]
        assert find_last_speakers_note_text(events) is None

    def test_returns_none_for_empty_list(self) -> None:
        assert find_last_speakers_note_text([]) is None

    def test_returns_empty_string_for_empty_note(self) -> None:
        """An empty /sp note's text ('') is a valid last match, not 'missing'."""
        events = [{"type": "note", "tag": "SPEAKERS", "text": ""}]
        assert find_last_speakers_note_text(events) == ""


# ---------------------------------------------------------------------------
# format_speakers_confirmation
# ---------------------------------------------------------------------------


class TestFormatSpeakersConfirmation:
    def test_mic_and_sys(self) -> None:
        info = SpeakersInfo(mic_speakers=["Dave"], sys_speakers=["Mike", "Justin"])
        assert (
            format_speakers_confirmation(info)
            == "Speakers set — mic: Dave | sys: Mike, Justin"
        )

    def test_sys_only(self) -> None:
        info = SpeakersInfo(sys_speakers=["Mike"])
        assert format_speakers_confirmation(info) == "Speakers set — sys: Mike"

    def test_empty(self) -> None:
        info = SpeakersInfo()
        assert format_speakers_confirmation(info) == "No speakers set"


# ---------------------------------------------------------------------------
# _extract_segment_offsets
# ---------------------------------------------------------------------------


class TestExtractSegmentOffsets:
    def test_single_segment(self) -> None:
        events = [{"type": "transcript", "elapsed": 10}]
        assert _extract_segment_offsets(events, 1) == [0]

    def test_two_segments(self) -> None:
        events = [
            {"type": "transcript", "elapsed": 10},
            {"type": "segment_boundary", "segment": 2, "elapsed": 3600},
            {"type": "transcript", "elapsed": 3610},
        ]
        assert _extract_segment_offsets(events, 2) == [0, 3600]

    def test_pads_missing_boundaries(self) -> None:
        events = [{"type": "transcript", "elapsed": 10}]
        offsets = _extract_segment_offsets(events, 3)
        assert len(offsets) == 3
        assert offsets[0] == 0


# ---------------------------------------------------------------------------
# _diarization_path
# ---------------------------------------------------------------------------


class TestDiarizationPath:
    def test_sys_seg1(self, tmp_path: Path) -> None:
        assert (
            _diarization_path(tmp_path, "sys", 1) == tmp_path / "diarization_sys.json"
        )

    def test_sys_seg2(self, tmp_path: Path) -> None:
        assert (
            _diarization_path(tmp_path, "sys", 2)
            == tmp_path / "diarization_sys_seg2.json"
        )

    def test_mic_seg1(self, tmp_path: Path) -> None:
        assert (
            _diarization_path(tmp_path, "mic", 1) == tmp_path / "diarization_mic.json"
        )


# ---------------------------------------------------------------------------
# _audio_path (routes through session.resolve_audio_path — INV-6)
# ---------------------------------------------------------------------------


class TestAudioPath:
    def test_ignores_stray_tmp_and_returns_wav(self, tmp_path: Path) -> None:
        """When only a .wav plus a stray .flac.tmp exist, _audio_path must
        return the .wav — never the in-progress .tmp.
        """
        (tmp_path / "audio.wav").write_bytes(b"wav-data")
        (tmp_path / "audio.flac.tmp").write_bytes(b"partial-flac-data")
        assert _audio_path(tmp_path, "mic", 1) == tmp_path / "audio.wav"

    def test_prefers_real_flac(self, tmp_path: Path) -> None:
        """When a real .flac exists, _audio_path must return it."""
        (tmp_path / "audio.flac").write_bytes(b"flac-data")
        (tmp_path / "audio.wav").write_bytes(b"wav-data")
        assert _audio_path(tmp_path, "mic", 1) == tmp_path / "audio.flac"

    def test_not_found_sentinel_when_neither_exists(self, tmp_path: Path) -> None:
        """When neither file exists, _audio_path preserves the _NOT_FOUND
        sentinel (a Path, not None) for downstream callers.
        """
        result = _audio_path(tmp_path, "mic", 1)
        assert result == tmp_path / "audio_mic_NOT_FOUND"


# ---------------------------------------------------------------------------
# _find_speaker_at
# ---------------------------------------------------------------------------


class TestFindSpeakerAt:
    def test_exact_match(self) -> None:
        segments = [
            {"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00"},
            {"start": 5.5, "end": 10.0, "speaker": "SPEAKER_01"},
        ]
        assert _find_speaker_at(2.5, segments) == "SPEAKER_00"
        assert _find_speaker_at(7.0, segments) == "SPEAKER_01"

    def test_gap_finds_nearest(self) -> None:
        segments = [
            {"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00"},
            {"start": 8.0, "end": 10.0, "speaker": "SPEAKER_01"},
        ]
        # 5.5 is closer to SPEAKER_00 (gap of 0.5 from midpoint 2.5? no, nearest mid)
        # Actually: mid of first is 2.5, mid of second is 9.0
        # 5.5 is 3.0 from first mid, 3.5 from second mid → SPEAKER_00
        assert _find_speaker_at(5.5, segments) == "SPEAKER_00"

    def test_too_far_returns_none(self) -> None:
        segments = [
            {"start": 0.0, "end": 1.0, "speaker": "SPEAKER_00"},
        ]
        # 20.0 is more than 5s from midpoint 0.5
        assert _find_speaker_at(20.0, segments) is None

    def test_empty_segments(self) -> None:
        assert _find_speaker_at(5.0, []) is None


# ---------------------------------------------------------------------------
# _map_speaker_label
# ---------------------------------------------------------------------------


class TestMapSpeakerLabel:
    def test_maps_by_name_when_counts_match(self) -> None:
        result = _map_speaker_label(
            "SPEAKER_00",
            speaker_names=["Mike", "Justin"],
            all_labels=["SPEAKER_00", "SPEAKER_01"],
        )
        assert result == "Mike"

    def test_maps_second_speaker(self) -> None:
        result = _map_speaker_label(
            "SPEAKER_01",
            speaker_names=["Mike", "Justin"],
            all_labels=["SPEAKER_00", "SPEAKER_01"],
        )
        assert result == "Justin"

    def test_generic_label_when_count_mismatch(self) -> None:
        result = _map_speaker_label(
            "SPEAKER_00",
            speaker_names=["Mike"],  # 1 name, 2 labels
            all_labels=["SPEAKER_00", "SPEAKER_01"],
        )
        assert result == "Speaker A"

    def test_generic_label_when_no_names(self) -> None:
        result = _map_speaker_label(
            "SPEAKER_01",
            speaker_names=[],
            all_labels=["SPEAKER_00", "SPEAKER_01"],
        )
        assert result == "Speaker B"

    def test_empty_labels(self) -> None:
        result = _map_speaker_label("SPEAKER_00", [], [])
        assert result == "SPEAKER_00"


# ---------------------------------------------------------------------------
# label_events (integration with sidecar JSON)
# ---------------------------------------------------------------------------


class TestLabelEvents:
    def _write_diarization(
        self, session_dir: Path, channel: str, segment: int, data: dict
    ) -> None:
        path = _diarization_path(session_dir, channel, segment)
        path.write_text(json.dumps(data), encoding="utf-8")

    def test_labels_sys_transcript_events(self, tmp_path: Path) -> None:
        """Sys transcript events get speaker labels from diarization."""
        self._write_diarization(
            tmp_path,
            "sys",
            1,
            {
                "version": 1,
                "channel": "sys",
                "segment": 1,
                "model": "pyannote/speaker-diarization-3.1",
                "speaker_names": ["Mike", "Justin"],
                "mic_speaker": "Dave",
                "segment_elapsed_offset": 0,
                "segments": [
                    {"start": 0.0, "end": 10.0, "speaker": "SPEAKER_00"},
                    {"start": 10.5, "end": 20.0, "speaker": "SPEAKER_01"},
                ],
            },
        )

        events = [
            {
                "type": "transcript",
                "elapsed": 5,
                "text": "Hello there",
                "source": "sys",
            },
            {"type": "transcript", "elapsed": 15, "text": "Hi back", "source": "sys"},
            {
                "type": "transcript",
                "elapsed": 8,
                "text": "My mic text",
                "source": "mic",
            },
        ]

        labeled = label_events(events, tmp_path, segment=1, segment_elapsed_offset=0)

        assert labeled[0]["speaker"] == "Mike"
        assert labeled[1]["speaker"] == "Justin"
        # When sys is diarized and mic_speaker is set, mic events get
        # labeled with the mic speaker's name.
        assert labeled[2]["speaker"] == "Dave"

    def test_mic_labeled_when_mic_is_diarized_channel(self, tmp_path: Path) -> None:
        """In-person meeting: mic is diarized, so mic events get speaker labels."""
        self._write_diarization(
            tmp_path,
            "mic",
            1,
            {
                "version": 1,
                "channel": "mic",
                "segment": 1,
                "model": "pyannote/speaker-diarization-3.1",
                "speaker_names": ["Dave", "Sarah"],
                "mic_speaker": "Dave",
                "segment_elapsed_offset": 0,
                "segments": [
                    {"start": 0.0, "end": 10.0, "speaker": "SPEAKER_00"},
                    {"start": 10.5, "end": 20.0, "speaker": "SPEAKER_01"},
                ],
            },
        )

        events = [
            {"type": "transcript", "elapsed": 5, "text": "Hello", "source": "mic"},
        ]
        labeled = label_events(events, tmp_path, segment=1, segment_elapsed_offset=0)
        assert labeled[0]["speaker"] == "Dave"

    def test_no_diarization_file_returns_unchanged(self, tmp_path: Path) -> None:
        """Without diarization files, events pass through unchanged."""
        events = [
            {"type": "transcript", "elapsed": 5, "text": "Hello", "source": "mic"},
        ]
        labeled = label_events(events, tmp_path, segment=1, segment_elapsed_offset=0)
        assert "speaker" not in labeled[0]

    def test_non_transcript_events_pass_through(self, tmp_path: Path) -> None:
        """Non-transcript events are returned without modification."""
        self._write_diarization(
            tmp_path,
            "sys",
            1,
            {
                "version": 1,
                "channel": "sys",
                "segment": 1,
                "speaker_names": [],
                "mic_speaker": None,
                "segment_elapsed_offset": 0,
                "segments": [],
            },
        )

        events = [
            {"type": "note", "tag": "TASK", "text": "do thing"},
            {"type": "divider", "elapsed": 60},
        ]
        labeled = label_events(events, tmp_path, segment=1, segment_elapsed_offset=0)
        assert labeled[0]["type"] == "note"
        assert labeled[1]["type"] == "divider"
        assert "speaker" not in labeled[0]

    def test_segment_offset_applied(self, tmp_path: Path) -> None:
        """Elapsed offset is subtracted to get audio position.

        The event at elapsed=3610 with offset=3600 lands at audio_pos=10,
        inside the [0, 30] diarization window.  Per-segment provenance
        supplies the name so segment 2 resolves correctly.
        """
        self._write_diarization(
            tmp_path,
            "sys",
            2,
            {
                "version": 1,
                "channel": "sys",
                "segment": 2,
                "speaker_names": ["Alice"],
                "mic_speaker": None,
                "segment_elapsed_offset": 3600,
                "segments": [
                    {"start": 0.0, "end": 30.0, "speaker": "SPEAKER_00"},
                ],
            },
        )
        # Per-segment provenance is required for segment >1 to resolve names.
        (tmp_path / "speakers_segments.json").write_text(
            json.dumps({"version": 1, "segments": {"2": {"SPEAKER_00": "Alice"}}}),
            encoding="utf-8",
        )

        events = [
            {
                "type": "transcript",
                "elapsed": 3610,
                "text": "After boundary",
                "source": "sys",
            },
        ]
        labeled = label_events(events, tmp_path, segment=2, segment_elapsed_offset=3600)
        assert labeled[0]["speaker"] == "Alice"

    def test_original_events_not_mutated(self, tmp_path: Path) -> None:
        """label_events must not modify the original event dicts."""
        self._write_diarization(
            tmp_path,
            "sys",
            1,
            {
                "version": 1,
                "channel": "sys",
                "segment": 1,
                "speaker_names": ["Mike"],
                "mic_speaker": "Dave",
                "segment_elapsed_offset": 0,
                "segments": [
                    {"start": 0.0, "end": 10.0, "speaker": "SPEAKER_00"},
                ],
            },
        )

        events = [
            {"type": "transcript", "elapsed": 5, "text": "Hi", "source": "sys"},
        ]
        label_events(events, tmp_path, segment=1, segment_elapsed_offset=0)
        assert "speaker" not in events[0]


# ---------------------------------------------------------------------------
# Diarization JSON schema validation
# ---------------------------------------------------------------------------


class TestDiarizationJsonSchema:
    def test_sidecar_has_required_fields(self, tmp_path: Path) -> None:
        """Verify the sidecar JSON schema matches what label_events expects."""
        sidecar = {
            "version": 1,
            "channel": "sys",
            "segment": 1,
            "model": "pyannote/speaker-diarization-3.1",
            "device": "mps",
            "num_speakers_hint": 2,
            "speaker_names": ["Mike", "Justin"],
            "mic_speaker": "Dave",
            "segment_elapsed_offset": 0,
            "wall_time_seconds": 36.2,
            "segments": [
                {"start": 2.04, "end": 13.29, "speaker": "SPEAKER_00"},
                {"start": 13.62, "end": 15.64, "speaker": "SPEAKER_01"},
            ],
        }
        path = _diarization_path(tmp_path, "sys", 1)
        path.write_text(json.dumps(sidecar), encoding="utf-8")

        # Verify it can be consumed by label_events
        events = [
            {"type": "transcript", "elapsed": 5, "text": "test", "source": "sys"},
        ]
        labeled = label_events(events, tmp_path, segment=1, segment_elapsed_offset=0)
        assert labeled[0].get("speaker") == "Mike"


# ---------------------------------------------------------------------------
# Per-session overrides (speakers.json)
# ---------------------------------------------------------------------------


def _write_sys_sidecar(
    session_dir: Path,
    *,
    segment: int = 1,
    segments: list[dict] | None = None,
    speaker_names: list[str] | None = None,
    mic_speaker: str | None = "Dave",
    offset: int = 0,
) -> Path:
    """Helper: drop a sys-channel diarization sidecar into ``session_dir``."""
    sidecar = {
        "version": 1,
        "channel": "sys",
        "segment": segment,
        "model": "test",
        "device": "cpu",
        "num_speakers_hint": len(speaker_names or []),
        "speaker_names": speaker_names or [],
        "mic_speaker": mic_speaker,
        "segment_elapsed_offset": offset,
        "wall_time_seconds": 0.0,
        "segments": segments
        or [
            {"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00"},
            {"start": 5.0, "end": 10.0, "speaker": "SPEAKER_01"},
        ],
    }
    path = _diarization_path(session_dir, "sys", segment)
    path.write_text(json.dumps(sidecar), encoding="utf-8")
    return path


class TestSpeakerOverrides:
    def test_load_missing_returns_none(self, tmp_path: Path) -> None:
        assert load_speaker_overrides(tmp_path) is None

    def test_save_and_load_round_trip(self, tmp_path: Path) -> None:
        save_speaker_overrides(tmp_path, {"SPEAKER_00": "Mike", "SPEAKER_01": "Justin"})
        loaded = load_speaker_overrides(tmp_path)
        assert loaded == {"SPEAKER_00": "Mike", "SPEAKER_01": "Justin"}

    def test_save_strips_empty_values(self, tmp_path: Path) -> None:
        save_speaker_overrides(
            tmp_path, {"SPEAKER_00": "Mike", "SPEAKER_01": "  ", "SPEAKER_02": ""}
        )
        loaded = load_speaker_overrides(tmp_path)
        assert loaded == {"SPEAKER_00": "Mike"}

    def test_save_writes_schema_version(self, tmp_path: Path) -> None:
        save_speaker_overrides(tmp_path, {"SPEAKER_00": "Mike"})
        data = json.loads((tmp_path / "speakers.json").read_text())
        assert data["version"] == 1
        assert data["mappings"] == {"SPEAKER_00": "Mike"}

    def test_load_malformed_returns_none(self, tmp_path: Path) -> None:
        (tmp_path / "speakers.json").write_text("not json", encoding="utf-8")
        assert load_speaker_overrides(tmp_path) is None

    def test_load_missing_mappings_field_returns_none(self, tmp_path: Path) -> None:
        (tmp_path / "speakers.json").write_text(
            json.dumps({"version": 1}), encoding="utf-8"
        )
        assert load_speaker_overrides(tmp_path) is None

    def test_load_empty_mappings_returns_none(self, tmp_path: Path) -> None:
        (tmp_path / "speakers.json").write_text(
            json.dumps({"version": 1, "mappings": {}}), encoding="utf-8"
        )
        assert load_speaker_overrides(tmp_path) is None


class TestMapSpeakerLabelOverrides:
    def test_overrides_win_over_position_order(self) -> None:
        # Without overrides: SPEAKER_00 → "Mike" (position 0)
        assert (
            _map_speaker_label(
                "SPEAKER_00",
                ["Mike", "Justin"],
                ["SPEAKER_00", "SPEAKER_01"],
            )
            == "Mike"
        )
        # With overrides: SPEAKER_00 → "Justin" (override wins)
        assert (
            _map_speaker_label(
                "SPEAKER_00",
                ["Mike", "Justin"],
                ["SPEAKER_00", "SPEAKER_01"],
                overrides={"SPEAKER_00": "Justin"},
            )
            == "Justin"
        )

    def test_overrides_partial_falls_back(self) -> None:
        # SPEAKER_00 has override, SPEAKER_01 doesn't → position fallback
        assert (
            _map_speaker_label(
                "SPEAKER_01",
                ["Mike", "Justin"],
                ["SPEAKER_00", "SPEAKER_01"],
                overrides={"SPEAKER_00": "Renamed"},
            )
            == "Justin"
        )

    def test_overrides_none_uses_position_order(self) -> None:
        assert (
            _map_speaker_label(
                "SPEAKER_00",
                ["Mike"],
                ["SPEAKER_00"],
                overrides=None,
            )
            == "Mike"
        )


class TestLabelEventsHonorsOverrides:
    def test_overrides_applied_to_sys_events(self, tmp_path: Path) -> None:
        _write_sys_sidecar(
            tmp_path,
            segments=[
                {"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00"},
                {"start": 5.0, "end": 10.0, "speaker": "SPEAKER_01"},
            ],
            speaker_names=["Mike", "Justin"],
        )
        save_speaker_overrides(
            tmp_path, {"SPEAKER_00": "Renamed", "SPEAKER_01": "Other"}
        )
        events = [
            {"type": "transcript", "elapsed": 2, "text": "hi", "source": "sys"},
            {"type": "transcript", "elapsed": 7, "text": "yo", "source": "sys"},
        ]
        labeled = label_events(events, tmp_path, 1, 0)
        assert labeled[0]["speaker"] == "Renamed"
        assert labeled[1]["speaker"] == "Other"


class TestLabelEventsPerSegmentProvenance:
    """Tests for per-segment speakers_segments.json and flat-only degradation."""

    def test_per_segment_provenance_drives_correct_names(self, tmp_path: Path) -> None:
        """speakers_segments.json maps inverted labels correctly across segments.

        Seg 1: SPEAKER_00=Alice, SPEAKER_01=Bob in the diarization sidecar.
        Seg 2: SPEAKER_00=Bob, SPEAKER_01=Alice (pyannote reordered them).
        speakers_segments.json captures this inversion explicitly so the same
        physical speaker always gets the same display name.
        """
        _write_sys_sidecar(
            tmp_path,
            segment=1,
            segments=[{"start": 0.0, "end": 10.0, "speaker": "SPEAKER_00"}],
            offset=0,
        )
        _write_sys_sidecar(
            tmp_path,
            segment=2,
            segments=[{"start": 0.0, "end": 10.0, "speaker": "SPEAKER_00"}],
            offset=3600,
        )
        # Per-segment provenance: seg1 SPEAKER_00=Alice, seg2 SPEAKER_00=Bob
        (tmp_path / "speakers_segments.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "segments": {
                        "1": {"SPEAKER_00": "Alice", "SPEAKER_01": "Bob"},
                        "2": {"SPEAKER_00": "Bob", "SPEAKER_01": "Alice"},
                    },
                }
            ),
            encoding="utf-8",
        )
        # Flat speakers.json maps SPEAKER_00→Alice in both segments (wrong for seg2)
        save_speaker_overrides(tmp_path, {"SPEAKER_00": "Alice", "SPEAKER_01": "Bob"})

        labeled1 = label_events(
            [{"type": "transcript", "elapsed": 5, "text": "seg1", "source": "sys"}],
            tmp_path,
            segment=1,
            segment_elapsed_offset=0,
        )
        labeled2 = label_events(
            [{"type": "transcript", "elapsed": 3605, "text": "seg2", "source": "sys"}],
            tmp_path,
            segment=2,
            segment_elapsed_offset=3600,
        )

        assert labeled1[0]["speaker"] == "Alice"
        # Per-segment map: SPEAKER_00 in seg2 is Bob, not Alice
        assert labeled2[0]["speaker"] == "Bob"

    def test_multi_segment_flat_only_degrades_to_generic(self, tmp_path: Path) -> None:
        """Segment >1 with flat-only speakers.json degrades to generic labels."""
        _write_sys_sidecar(
            tmp_path,
            segment=1,
            segments=[{"start": 0.0, "end": 10.0, "speaker": "SPEAKER_00"}],
            offset=0,
        )
        _write_sys_sidecar(
            tmp_path,
            segment=2,
            segments=[{"start": 0.0, "end": 10.0, "speaker": "SPEAKER_00"}],
            offset=3600,
        )
        # Flat speakers.json: correct for seg 1, but SPEAKER_00 is a different
        # person in seg 2, so applying it there would produce a wrong name.
        save_speaker_overrides(tmp_path, {"SPEAKER_00": "Alice", "SPEAKER_01": "Bob"})
        # No speakers_segments.json present

        labeled1 = label_events(
            [{"type": "transcript", "elapsed": 5, "text": "seg1", "source": "sys"}],
            tmp_path,
            segment=1,
            segment_elapsed_offset=0,
        )
        labeled2 = label_events(
            [{"type": "transcript", "elapsed": 3605, "text": "seg2", "source": "sys"}],
            tmp_path,
            segment=2,
            segment_elapsed_offset=3600,
        )

        # Seg 1: flat overrides still apply (correct for the first label space)
        assert labeled1[0]["speaker"] == "Alice"
        # Seg 2: must NOT emit the wrong name; falls back to generic
        assert labeled2[0]["speaker"] != "Alice"
        assert labeled2[0]["speaker"] != "Bob"
        assert labeled2[0].get("speaker", "").startswith("Speaker ")

    def test_single_segment_flat_overrides_unchanged(self, tmp_path: Path) -> None:
        """Single-segment session with flat speakers.json still labels correctly."""
        _write_sys_sidecar(
            tmp_path,
            segment=1,
            segments=[
                {"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00"},
                {"start": 5.0, "end": 10.0, "speaker": "SPEAKER_01"},
            ],
            offset=0,
        )
        save_speaker_overrides(tmp_path, {"SPEAKER_00": "Alice", "SPEAKER_01": "Bob"})

        events = [
            {"type": "transcript", "elapsed": 2, "text": "hi", "source": "sys"},
            {"type": "transcript", "elapsed": 7, "text": "hello", "source": "sys"},
        ]
        labeled = label_events(events, tmp_path, segment=1, segment_elapsed_offset=0)

        assert labeled[0]["speaker"] == "Alice"
        assert labeled[1]["speaker"] == "Bob"

    def test_label_events_no_flat_fallback_when_segments_file_present(
        self, tmp_path: Path
    ) -> None:
        """PM-4 regression: segments_file present but missing THIS segment's
        entry must degrade to generic labels, never borrow the flat map.

        speakers_segments.json has an entry for segment 2 but not segment 1.
        A flat speakers.json also exists and maps SPEAKER_00 to a name. Once
        the per-segment file exists, segment 1 (which lacks its own entry)
        must NOT fall through to the flat map — that would be a confident
        wrong name (INV-7).
        """
        _write_sys_sidecar(
            tmp_path,
            segment=1,
            segments=[
                {"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00"},
                {"start": 5.0, "end": 10.0, "speaker": "SPEAKER_01"},
            ],
            offset=0,
        )
        # speakers_segments.json exists, but has no entry for segment 1.
        (tmp_path / "speakers_segments.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "segments": {"2": {"SPEAKER_00": "Bob", "SPEAKER_01": "Alice"}},
                }
            ),
            encoding="utf-8",
        )
        # Flat speakers.json: would (wrongly) name segment 1's speakers too.
        save_speaker_overrides(tmp_path, {"SPEAKER_00": "Alice", "SPEAKER_01": "Bob"})

        events = [
            {"type": "transcript", "elapsed": 2, "text": "hi", "source": "sys"},
            {"type": "transcript", "elapsed": 7, "text": "hello", "source": "sys"},
        ]
        labeled = label_events(events, tmp_path, segment=1, segment_elapsed_offset=0)

        # Must NOT be the flat-map names.
        assert labeled[0]["speaker"] != "Alice"
        assert labeled[1]["speaker"] != "Bob"
        # Must degrade to generic labels instead.
        assert labeled[0]["speaker"].startswith("Speaker ")
        assert labeled[1]["speaker"].startswith("Speaker ")


class TestSaveSegmentOverrides:
    """Round-trip coverage for the shared writer/reader pair."""

    def test_save_and_load_round_trip(self, tmp_path: Path) -> None:
        save_segment_overrides(
            tmp_path,
            {
                "1": {"SPEAKER_00": "Alice", "SPEAKER_01": "Bob"},
                "2": {"SPEAKER_00": "Bob", "SPEAKER_01": "Alice"},
            },
        )
        assert _load_segment_overrides(tmp_path, 1) == {
            "SPEAKER_00": "Alice",
            "SPEAKER_01": "Bob",
        }
        assert _load_segment_overrides(tmp_path, 2) == {
            "SPEAKER_00": "Bob",
            "SPEAKER_01": "Alice",
        }

    def test_save_writes_schema_version(self, tmp_path: Path) -> None:
        save_segment_overrides(tmp_path, {"1": {"SPEAKER_00": "Alice"}})
        data = json.loads((tmp_path / "speakers_segments.json").read_text())
        assert data["version"] == 1
        assert data["segments"] == {"1": {"SPEAKER_00": "Alice"}}


# ---------------------------------------------------------------------------
# Sample-utterance extraction
# ---------------------------------------------------------------------------


class TestExtractSpeakerSamples:
    def test_no_diarization_returns_empty(self, tmp_path: Path) -> None:
        assert extract_speaker_samples(tmp_path, 1, []) == {}

    def test_picks_longest_utterances_per_cluster(self, tmp_path: Path) -> None:
        _write_sys_sidecar(
            tmp_path,
            segments=[
                {"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00"},
                {"start": 5.0, "end": 12.0, "speaker": "SPEAKER_01"},
                {"start": 12.0, "end": 15.0, "speaker": "SPEAKER_00"},
            ],
        )
        events = [
            # SPEAKER_00 turn
            {"type": "transcript", "elapsed": 2, "text": "short", "source": "sys"},
            # SPEAKER_01 turn (longest by word count)
            {
                "type": "transcript",
                "elapsed": 7,
                "text": "this is a much longer utterance from speaker one",
                "source": "sys",
            },
            # SPEAKER_00 again — longer
            {
                "type": "transcript",
                "elapsed": 13,
                "text": "another short bit",
                "source": "sys",
            },
        ]
        samples = extract_speaker_samples(tmp_path, 1, events, max_samples=2)
        assert set(samples.keys()) == {"SPEAKER_00", "SPEAKER_01"}
        # SPEAKER_00 duration = 5.0 + 3.0 = 8.0
        assert samples["SPEAKER_00"]["duration_s"] == 8.0
        # SPEAKER_01 duration = 7.0
        assert samples["SPEAKER_01"]["duration_s"] == 7.0
        # Longest-first ordering
        assert samples["SPEAKER_00"]["samples"][0] == "another short bit"
        assert samples["SPEAKER_01"]["samples"] == [
            "this is a much longer utterance from speaker one"
        ]

    def test_ignores_non_diarized_channel(self, tmp_path: Path) -> None:
        _write_sys_sidecar(tmp_path)
        events = [
            # mic source — should be excluded
            {"type": "transcript", "elapsed": 2, "text": "mic-text", "source": "mic"},
            {"type": "transcript", "elapsed": 7, "text": "sys-text", "source": "sys"},
        ]
        samples = extract_speaker_samples(tmp_path, 1, events)
        all_samples = [s for c in samples.values() for s in c["samples"]]
        assert "mic-text" not in all_samples
        assert "sys-text" in all_samples

    def test_clusters_with_no_text_still_listed(self, tmp_path: Path) -> None:
        _write_sys_sidecar(tmp_path)
        samples = extract_speaker_samples(tmp_path, 1, [])
        assert set(samples.keys()) == {"SPEAKER_00", "SPEAKER_01"}
        for data in samples.values():
            assert data["samples"] == []
            assert data["duration_s"] > 0

    def test_multi_segment_durations_accumulate(self, tmp_path: Path) -> None:
        # Seg 1: SPEAKER_00 talks 0-5
        _write_sys_sidecar(
            tmp_path,
            segment=1,
            segments=[{"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00"}],
            offset=0,
        )
        # Seg 2: same cluster talks again, offset=100
        _write_sys_sidecar(
            tmp_path,
            segment=2,
            segments=[{"start": 0.0, "end": 8.0, "speaker": "SPEAKER_00"}],
            offset=100,
        )
        samples = extract_speaker_samples(tmp_path, 2, [])
        assert samples["SPEAKER_00"]["duration_s"] == 13.0

    def test_boundary_event_attributes_to_lower_sorted_label(
        self, tmp_path: Path
    ) -> None:
        """An event at the exact start==end boundary of two adjacent clusters
        must attribute to the lower-sorted label deterministically, regardless
        of which order the segments appear in the sidecar JSON.
        """
        # Two clusters share boundary at audio_pos=5. SPEAKER_01 listed FIRST in
        # the sidecar so dict insertion order would put SPEAKER_01 first.
        _write_sys_sidecar(
            tmp_path,
            segments=[
                {"start": 5.0, "end": 10.0, "speaker": "SPEAKER_01"},
                {"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00"},
            ],
        )
        events = [
            {
                "type": "transcript",
                "elapsed": 5,
                "text": "boundary text",
                "source": "sys",
            },
        ]
        samples = extract_speaker_samples(tmp_path, 1, events)
        assert samples["SPEAKER_00"]["samples"] == ["boundary text"]
        assert samples["SPEAKER_01"]["samples"] == []

    def test_event_without_source_field_is_skipped(self, tmp_path: Path) -> None:
        """Events missing 'source' must not be matched to any cluster."""
        _write_sys_sidecar(
            tmp_path,
            segments=[{"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00"}],
        )
        events = [
            # No 'source' key — should be ignored, not crash
            {"type": "transcript", "elapsed": 2, "text": "ghost utterance"},
        ]
        samples = extract_speaker_samples(tmp_path, 1, events)
        assert samples["SPEAKER_00"]["samples"] == []

    def test_elapsed_outside_all_segments_produces_empty_samples(
        self, tmp_path: Path
    ) -> None:
        """Events whose audio_pos falls outside every cluster window get no sample."""
        _write_sys_sidecar(
            tmp_path,
            segments=[
                {"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00"},
                {"start": 5.0, "end": 10.0, "speaker": "SPEAKER_01"},
            ],
        )
        events = [
            # elapsed=99 → audio_pos=99, far outside all [0,10] segments
            {
                "type": "transcript",
                "elapsed": 99,
                "text": "out of bounds utterance",
                "source": "sys",
            },
        ]
        samples = extract_speaker_samples(tmp_path, 1, events)
        assert samples["SPEAKER_00"]["samples"] == []
        assert samples["SPEAKER_01"]["samples"] == []

    def test_empty_text_field_not_included_in_samples(self, tmp_path: Path) -> None:
        """Empty/whitespace text in transcript events must not appear in samples."""
        _write_sys_sidecar(
            tmp_path,
            segments=[{"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00"}],
        )
        events = [
            {"type": "transcript", "elapsed": 2, "text": "", "source": "sys"},
            {"type": "transcript", "elapsed": 3, "text": "   ", "source": "sys"},
        ]
        samples = extract_speaker_samples(tmp_path, 1, events)
        assert samples["SPEAKER_00"]["samples"] == []


# ---------------------------------------------------------------------------
# parse_speakers_note edge cases
# ---------------------------------------------------------------------------


class TestParseSpeakersNoteEdgeCases:
    def test_bare_mic_without_colon_treated_as_name(self) -> None:
        """'mic' with no colon suffix is a bare name, not a prefix."""
        info = parse_speakers_note("mic")
        assert info.mic_speakers == ["mic"]
        assert info.sys_speakers == []

    def test_bare_sys_without_colon_treated_as_name(self) -> None:
        """'sys' with no colon suffix is treated as a bare speaker name."""
        info = parse_speakers_note("sys")
        assert info.mic_speakers == ["sys"]
        assert info.sys_speakers == []

    def test_double_prefix_sys_colon_mic_colon_name(self) -> None:
        """'sys:mic:Dave' — outer prefix wins; inner colon is part of the value."""
        info = parse_speakers_note("sys:mic:Dave")
        # 'mic:Dave' is the raw value after stripping 'sys:' — the _PREFIX_GLUE_RE
        # then splits it as a second token giving sys=[] mic=["Dave"].
        # Either interpretation is acceptable; the key constraint is no crash.
        assert isinstance(info.mic_speakers, list)
        assert isinstance(info.sys_speakers, list)

    def test_only_commas_is_empty(self) -> None:
        """Input of only commas must return empty info."""
        info = parse_speakers_note(",,,")
        assert info.mic_speakers == []
        assert info.sys_speakers == []


# ---------------------------------------------------------------------------
# diarize_session channel-selection logic (opt-in via empty /sp note)
# ---------------------------------------------------------------------------


class TestDiarizeSessionChannelSelection:
    """Unit-level tests for the channel/num_speakers selection logic.

    We test the *decision* path without running the actual pipeline by
    confirming that ``diarize_session`` returns False when no audio files
    exist (which is true even for a valid opt-in session in a tmp_path).
    The critical invariant is that an empty /sp note is an opt-in, not a
    skip — the function must reach the audio-file check rather than bailing
    early with "no /speakers set".
    """

    def _make_events_with_speakers(self, text: str) -> list[dict]:
        return [{"type": "note", "tag": "SPEAKERS", "text": text}]

    def test_no_speakers_note_returns_false(self, tmp_path: Path) -> None:
        """Without any /sp note the function returns False (diarization skipped)."""

        from scarecrow.diarizer import diarize_session

        messages: list[str] = []
        result = diarize_session(
            tmp_path,
            n_segments=1,
            events=[],
            sys_audio_enabled=True,
            progress_callback=messages.append,
        )
        assert result is False
        assert any("skipped" in m.lower() for m in messages)

    def test_empty_sp_note_attempts_diarization_not_skipped(
        self, tmp_path: Path
    ) -> None:
        """An empty /sp note must attempt diarization (not silently skip)."""
        from unittest.mock import patch

        from scarecrow.diarizer import diarize_session

        messages: list[str] = []
        # sys_audio_enabled=True → should pick "sys" channel; no audio file
        # present so it will fail at model load / audio-file check, but
        # crucially must NOT emit "skipped (no /speakers set)".
        with patch(
            "scarecrow.diarizer._load_pipeline", side_effect=RuntimeError("no model")
        ):
            result = diarize_session(
                tmp_path,
                n_segments=1,
                events=self._make_events_with_speakers(""),
                sys_audio_enabled=True,
                progress_callback=messages.append,
            )
        assert result is False
        assert not any("no /speakers set" in m for m in messages), (
            "empty /sp note must be an opt-in, not a skip"
        )


# ---------------------------------------------------------------------------
# Embeddings sidecar — fake pipeline helpers
# ---------------------------------------------------------------------------


class _FakeSegment:
    """Minimal pyannote Segment-shaped object."""

    def __init__(self, start: float, end: float) -> None:
        self.start = start
        self.end = end


class _FakeAnnotation:
    def __init__(
        self,
        tracks: list[tuple],
        labels: list[str],
    ) -> None:
        self._tracks = tracks  # [(Segment, trackname, label), ...]
        self._labels = labels  # ordered list

    def itertracks(self, yield_label: bool = True):
        return iter(self._tracks)

    def labels(self) -> list[str]:
        return list(self._labels)


class _FakeDiarizeOutput:
    def __init__(self, annotation: _FakeAnnotation, embeddings) -> None:
        self.speaker_diarization = annotation
        self.speaker_embeddings = embeddings


class _FakePipeline:
    def __init__(self, output: _FakeDiarizeOutput) -> None:
        self._output = output

    def __call__(self, path: str, **kwargs):
        return self._output

    def to(self, device):
        return self


def _make_fake_output(
    labels: list[str],
    embeddings,
    segments: list[tuple] | None = None,
) -> _FakeDiarizeOutput:
    """Build a _FakeDiarizeOutput with sensible track defaults."""
    if segments is None:
        segments = [
            (_FakeSegment(i * 10.0, i * 10.0 + 9.0), f"track{i}", lbl)
            for i, lbl in enumerate(labels)
        ]
    annotation = _FakeAnnotation(segments, labels)
    return _FakeDiarizeOutput(annotation, embeddings)


# ---------------------------------------------------------------------------
# _run_diarization unit tests (no pipeline loading, no I/O)
# ---------------------------------------------------------------------------


class TestRunDiarizationReturnShape:
    """_run_diarization returns (segments, labels, embeddings) tuple."""

    def test_two_cluster_output_returns_tuple(self) -> None:
        labels = ["SPEAKER_00", "SPEAKER_01"]
        emb = np.random.default_rng(0).standard_normal((2, 256))
        output = _make_fake_output(labels, emb)
        pipeline = _FakePipeline(output)

        segments, ret_labels, ret_emb = _run_diarization(
            pipeline, Path("/fake/audio.wav"), num_speakers=2
        )
        assert isinstance(segments, list)
        assert ret_labels == labels
        assert ret_emb is not None
        assert ret_emb.shape == (2, 256)

    def test_none_embeddings_passed_through(self) -> None:
        labels = ["SPEAKER_00"]
        output = _make_fake_output(labels, None)
        pipeline = _FakePipeline(output)

        _, _, ret_emb = _run_diarization(
            pipeline, Path("/fake/audio.wav"), num_speakers=1
        )
        assert ret_emb is None

    def test_empty_shape_embeddings_returned_as_none(self) -> None:
        labels = ["SPEAKER_00"]
        emb = np.zeros((0, 256))
        output = _make_fake_output(labels, emb)
        pipeline = _FakePipeline(output)

        _, _, ret_emb = _run_diarization(
            pipeline, Path("/fake/audio.wav"), num_speakers=1
        )
        assert ret_emb is None

    def test_shape_mismatch_returns_none_with_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        labels = ["SPEAKER_00", "SPEAKER_01"]
        # 3 rows but only 2 labels — mismatch
        emb = np.random.default_rng(1).standard_normal((3, 256))
        output = _make_fake_output(labels, emb)
        pipeline = _FakePipeline(output)

        with caplog.at_level(logging.WARNING, logger="scarecrow.diarizer"):
            _, _, ret_emb = _run_diarization(
                pipeline, Path("/fake/audio.wav"), num_speakers=2
            )

        assert ret_emb is None
        assert any("mismatch" in r.message.lower() for r in caplog.records)

    def test_zero_norm_row_preserved(self) -> None:
        """Zero-norm rows passed through as-is (V5: NaN guard is downstream's job)."""
        labels = ["SPEAKER_00", "SPEAKER_01"]
        emb = np.array(
            [np.zeros(256), np.random.default_rng(2).standard_normal(256)],
            dtype=np.float64,
        )
        output = _make_fake_output(labels, emb)
        pipeline = _FakePipeline(output)

        _, _, ret_emb = _run_diarization(
            pipeline, Path("/fake/audio.wav"), num_speakers=2
        )
        assert ret_emb is not None
        assert np.all(ret_emb[0] == 0.0)


# ---------------------------------------------------------------------------
# Embeddings sidecar — diarize_session integration tests
# ---------------------------------------------------------------------------


class TestEmbeddingsSidecar:
    """diarize_session writes/omits embeddings sidecars correctly."""

    _SPEAKERS_EVENTS: ClassVar[list[dict]] = [
        {"type": "note", "tag": "SPEAKERS", "text": "sys:Mike,Justin"}
    ]

    def _patch_session(
        self,
        monkeypatch: pytest.MonkeyPatch,
        session_dir: Path,
        *,
        n_segments: int = 1,
        labels: list[str] | None = None,
        embeddings=None,
    ) -> None:
        """Wire up fake pipeline + mono-audio helpers for diarize_session."""
        if labels is None:
            labels = ["SPEAKER_00", "SPEAKER_01"]

        output = _make_fake_output(labels, embeddings)
        fake_pipeline = _FakePipeline(output)

        monkeypatch.setattr(
            scarecrow.diarizer,
            "_load_pipeline",
            lambda *a, **k: (fake_pipeline, "cpu"),
        )
        monkeypatch.setattr(
            scarecrow.diarizer,
            "_prepare_mono_audio",
            lambda audio, tmp: audio,
        )

        # Create empty audio stubs so _audio_path().exists() returns True
        for seg in range(1, n_segments + 1):
            if seg == 1:
                (session_dir / "audio_sys.wav").touch()
            else:
                (session_dir / f"audio_sys_seg{seg}.wav").touch()

    def test_embeddings_sidecar_written_with_correct_labels(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """2-cluster output → sidecar written; labels match annotation.labels()."""
        from scarecrow.diarizer import diarize_session

        labels = ["SPEAKER_00", "SPEAKER_01"]
        emb = np.random.default_rng(0).standard_normal((2, 256))

        self._patch_session(monkeypatch, tmp_path, labels=labels, embeddings=emb)

        result = diarize_session(
            tmp_path, n_segments=1, events=self._SPEAKERS_EVENTS, sys_audio_enabled=True
        )
        assert result is True

        emb_file = _embeddings_path(tmp_path, "sys", 1)
        assert emb_file.exists(), "Embeddings sidecar should have been written"

        data = json.loads(emb_file.read_text(encoding="utf-8"))
        assert data["labels"] == labels
        assert len(data["embeddings"]) == 2
        assert len(data["embeddings"][0]) == 256

    def test_cpu_diarization_cleanup_does_not_touch_mps(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """CPU diarization must not enter torch.mps cleanup."""
        from scarecrow.diarizer import diarize_session

        class _TorchMps:
            @staticmethod
            def empty_cache() -> None:
                raise AssertionError("CPU diarization touched torch.mps.empty_cache")

        class _Torch:
            mps = _TorchMps()

        self._patch_session(monkeypatch, tmp_path, embeddings=None)
        monkeypatch.setitem(sys.modules, "torch", _Torch())

        result = diarize_session(
            tmp_path, n_segments=1, events=self._SPEAKERS_EVENTS, sys_audio_enabled=True
        )

        assert result is True

    def test_none_embeddings_no_sidecar_diarization_succeeds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """embeddings=None → diarization sidecar written, no embeddings sidecar."""
        from scarecrow.diarizer import diarize_session

        self._patch_session(monkeypatch, tmp_path, embeddings=None)

        result = diarize_session(
            tmp_path, n_segments=1, events=self._SPEAKERS_EVENTS, sys_audio_enabled=True
        )
        assert result is True

        diar_file = _diarization_path(tmp_path, "sys", 1)
        assert diar_file.exists(), "Diarization sidecar must still be written"

        emb_file = _embeddings_path(tmp_path, "sys", 1)
        assert not emb_file.exists(), "No embeddings sidecar when embeddings is None"

    def test_empty_embeddings_no_sidecar_diarization_succeeds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Empty (0,256) embeddings → no embeddings sidecar; diarization written."""
        from scarecrow.diarizer import diarize_session

        emb = np.zeros((0, 256))
        self._patch_session(monkeypatch, tmp_path, embeddings=emb)

        result = diarize_session(
            tmp_path, n_segments=1, events=self._SPEAKERS_EVENTS, sys_audio_enabled=True
        )
        assert result is True

        assert _diarization_path(tmp_path, "sys", 1).exists()
        assert not _embeddings_path(tmp_path, "sys", 1).exists()

    def test_none_embeddings_debug_log_produced(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Debug log message emitted when embeddings are absent."""
        from scarecrow.diarizer import diarize_session

        self._patch_session(monkeypatch, tmp_path, embeddings=None)

        with caplog.at_level(logging.DEBUG, logger="scarecrow.diarizer"):
            diarize_session(
                tmp_path,
                n_segments=1,
                events=self._SPEAKERS_EVENTS,
                sys_audio_enabled=True,
            )

        assert any(
            "skipping embeddings sidecar" in r.message.lower() for r in caplog.records
        )

    def test_zero_norm_row_written_to_sidecar(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Zero-norm rows written to sidecar as-is (V5: NaN guard is downstream's)."""
        from scarecrow.diarizer import diarize_session

        labels = ["SPEAKER_00", "SPEAKER_01", "SPEAKER_02"]
        real_row = np.random.default_rng(3).standard_normal(256)
        emb = np.stack([np.zeros(256), real_row, real_row * 0.5])

        self._patch_session(monkeypatch, tmp_path, labels=labels, embeddings=emb)

        diarize_session(
            tmp_path, n_segments=1, events=self._SPEAKERS_EVENTS, sys_audio_enabled=True
        )

        data = json.loads(
            _embeddings_path(tmp_path, "sys", 1).read_text(encoding="utf-8")
        )
        assert data["embeddings"][0] == [0.0] * 256

    def test_label_embedding_mismatch_no_embeddings_sidecar(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Labels=2 but embeddings (3,256) → no embeddings sidecar; diar written."""
        from scarecrow.diarizer import diarize_session

        labels = ["SPEAKER_00", "SPEAKER_01"]
        emb = np.random.default_rng(4).standard_normal((3, 256))  # mismatch

        self._patch_session(monkeypatch, tmp_path, labels=labels, embeddings=emb)

        with caplog.at_level(logging.WARNING, logger="scarecrow.diarizer"):
            result = diarize_session(
                tmp_path,
                n_segments=1,
                events=self._SPEAKERS_EVENTS,
                sys_audio_enabled=True,
            )

        assert result is True
        assert _diarization_path(tmp_path, "sys", 1).exists()
        assert not _embeddings_path(tmp_path, "sys", 1).exists()
        assert any("mismatch" in r.message.lower() for r in caplog.records)

    def test_cleanup_removes_embeddings_sidecars(self, tmp_path: Path) -> None:
        """_cleanup_diarization_files also removes embeddings_*.json files."""
        from scarecrow.diarizer import _cleanup_diarization_files

        diar = _diarization_path(tmp_path, "sys", 1)
        emb = _embeddings_path(tmp_path, "sys", 1)
        diar.write_text("{}", encoding="utf-8")
        emb.write_text("{}", encoding="utf-8")

        _cleanup_diarization_files(tmp_path)

        assert not diar.exists(), "Diarization sidecar should be removed"
        assert not emb.exists(), "Embeddings sidecar should be removed"

    def test_multi_segment_embeddings_path_naming(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Multi-segment naming: seg1 → embeddings_sys.json, seg2 → …_seg2.json."""
        from scarecrow.diarizer import diarize_session

        labels = ["SPEAKER_00", "SPEAKER_01"]
        emb = np.random.default_rng(5).standard_normal((2, 256))
        n_segments = 2

        # Need a new output per call since the pipeline is stateless here;
        # same output object works fine (same labels/embeddings for both segs).
        output = _make_fake_output(labels, emb)
        fake_pipeline = _FakePipeline(output)

        monkeypatch.setattr(
            scarecrow.diarizer,
            "_load_pipeline",
            lambda *a, **k: (fake_pipeline, "cpu"),
        )
        monkeypatch.setattr(
            scarecrow.diarizer,
            "_prepare_mono_audio",
            lambda audio, tmp: audio,
        )

        # Create audio stubs for both segments
        (tmp_path / "audio_sys.wav").touch()
        (tmp_path / "audio_sys_seg2.wav").touch()

        events = [{"type": "note", "tag": "SPEAKERS", "text": "sys:Mike,Justin"}]
        result = diarize_session(
            tmp_path,
            n_segments=n_segments,
            events=events,
            sys_audio_enabled=True,
        )
        assert result is True

        assert _embeddings_path(tmp_path, "sys", 1).exists(), (
            "embeddings_sys.json must exist for seg 1"
        )
        assert _embeddings_path(tmp_path, "sys", 2).exists(), (
            "embeddings_sys_seg2.json must exist for seg 2"
        )
        assert _embeddings_path(tmp_path, "sys", 1).name == "embeddings_sys.json"
        assert _embeddings_path(tmp_path, "sys", 2).name == "embeddings_sys_seg2.json"

    def test_embeddings_sidecar_write_failure_does_not_abort_diarization(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """OSError on embeddings sidecar write must not abort diarization."""
        from pathlib import Path as _Path

        from scarecrow.diarizer import diarize_session

        labels = ["SPEAKER_00", "SPEAKER_01"]
        emb = np.random.default_rng(99).standard_normal((2, 256))

        self._patch_session(monkeypatch, tmp_path, labels=labels, embeddings=emb)

        original_write_text = _Path.write_text

        def _selective_write_text(self, data, *args, **kwargs):  # type: ignore[override]
            if self.name.startswith("embeddings_") and self.name.endswith(".json"):
                raise OSError("disk full")
            return original_write_text(self, data, *args, **kwargs)

        monkeypatch.setattr(_Path, "write_text", _selective_write_text)

        with caplog.at_level(logging.ERROR, logger="scarecrow.diarizer"):
            result = diarize_session(
                tmp_path,
                n_segments=1,
                events=self._SPEAKERS_EVENTS,
                sys_audio_enabled=True,
            )

        assert result is True, (
            "diarize_session must return True despite sidecar write failure"
        )
        assert _diarization_path(tmp_path, "sys", 1).exists(), (
            "Diarization sidecar must still be written"
        )
        assert not _embeddings_path(tmp_path, "sys", 1).exists(), (
            "Embeddings sidecar must not exist after write failure"
        )
        assert any(
            "failed to write embeddings sidecar" in r.message.lower()
            for r in caplog.records
        ), "Expected log message about failed embeddings sidecar write"


# ---------------------------------------------------------------------------
# diarize_session — scoped failure cleanup (Task 1.4) and stale-channel
# removal (Task 1.5)
# ---------------------------------------------------------------------------

# Mic-only speakers note: diarize_channel == "mic" when sys_audio_enabled=False.
_MIC_SPEAKERS_EVENTS: list[dict] = [
    {"type": "note", "tag": "SPEAKERS", "text": "mic:Dave"}
]

# Success return value for _run_diarization
_RUN_DIAR_OK = (
    [{"start": 0.0, "end": 1.0, "speaker": "SPEAKER_00"}],
    ["SPEAKER_00"],
    None,
)


def _patch_diarize_session_mic(
    monkeypatch: pytest.MonkeyPatch,
    session_dir: Path,
    *,
    n_segments: int,
    run_diarization_side_effect,
) -> None:
    """Monkeypatch the heavy pieces of diarize_session for mic-channel tests.

    - _load_pipeline → (object(), "cpu")
    - _prepare_mono_audio → identity (returns the audio path unchanged)
    - _run_diarization → controlled per ``run_diarization_side_effect``,
      which must be a callable (monkeypatch replaces the module attribute,
      so a plain function works fine).

    Audio stubs are created so _audio_path(...).exists() returns True:
      seg 1 → session_dir/audio.wav
      seg 2 → session_dir/audio_seg2.wav
    """
    monkeypatch.setattr(
        scarecrow.diarizer,
        "_load_pipeline",
        lambda *a, **k: (object(), "cpu"),
    )
    monkeypatch.setattr(
        scarecrow.diarizer,
        "_prepare_mono_audio",
        lambda audio, tmp: audio,
    )
    monkeypatch.setattr(
        scarecrow.diarizer,
        "_run_diarization",
        run_diarization_side_effect,
    )

    # Create audio stubs for each segment
    for seg in range(1, n_segments + 1):
        if seg == 1:
            (session_dir / "audio.wav").write_bytes(b"\x00")
        else:
            (session_dir / f"audio_seg{seg}.wav").write_bytes(b"\x00")


class TestDiarizeSessionScopedCleanup:
    """Task 1.4: a failure on segment N must not destroy segment <N's sidecar."""

    def test_segment_failure_preserves_completed_segments(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """seg 2 failure → seg 1 sidecar survives; only seg 2 partial output removed."""
        from scarecrow.diarizer import diarize_session

        call_count = 0

        def _run_diarization_controlled(pipeline, audio_path, num_speakers):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return _RUN_DIAR_OK
            raise RuntimeError("simulated seg 2 failure")

        _patch_diarize_session_mic(
            monkeypatch,
            tmp_path,
            n_segments=2,
            run_diarization_side_effect=_run_diarization_controlled,
        )

        result = diarize_session(
            tmp_path,
            n_segments=2,
            events=_MIC_SPEAKERS_EVENTS,
            sys_audio_enabled=False,
        )

        assert result is False, "diarize_session must return False on failure"
        assert _diarization_path(tmp_path, "mic", 1).exists(), (
            "Segment 1 sidecar must survive a segment-2 failure"
        )
        assert not _diarization_path(tmp_path, "mic", 2).exists(), (
            "Segment 2 partial sidecar must be cleaned up"
        )


class TestDiarizeSessionStaleChannelCleanup:
    """Task 1.5: a channel-change re-run must remove the stale other-channel sidecar."""

    def test_channel_change_rerun_removes_stale_sidecar(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Pre-existing sys sidecar removed after a successful mic diarization run."""
        from scarecrow.diarizer import _load_diarization, diarize_session

        # Write a stale sys sidecar from a hypothetical previous run
        stale_sys_path = _diarization_path(tmp_path, "sys", 1)
        stale_sys_path.write_text(
            json.dumps({"channel": "sys", "segment": 1}), encoding="utf-8"
        )

        _patch_diarize_session_mic(
            monkeypatch,
            tmp_path,
            n_segments=1,
            run_diarization_side_effect=lambda *a, **k: _RUN_DIAR_OK,
        )

        result = diarize_session(
            tmp_path,
            n_segments=1,
            events=_MIC_SPEAKERS_EVENTS,
            sys_audio_enabled=False,
        )

        assert result is True, "diarize_session must return True on success"
        assert not stale_sys_path.exists(), (
            "Stale sys sidecar must be removed after mic diarization"
        )
        loaded = _load_diarization(tmp_path, 1)
        assert loaded is not None, "_load_diarization must find the mic sidecar"
        assert loaded["channel"] == "mic", (
            "_load_diarization must return the fresh mic result, "
            "not the stale sys sidecar"
        )


# ---------------------------------------------------------------------------
# _load_pipeline — MPS->CPU fallback and the guarded embedder device probe
# ---------------------------------------------------------------------------


class _FakePipelineForLoad:
    """Stand-in for a pyannote Pipeline instance, as seen by _load_pipeline."""

    def __init__(self, *, fail_mps: bool = False, embedding: object = None) -> None:
        self._fail_mps = fail_mps
        self.to_calls: list[str] = []
        if embedding is not None:
            self._embedding = embedding

    def to(self, device) -> None:
        self.to_calls.append(device.type)
        if self._fail_mps and device.type == "mps":
            raise RuntimeError(
                "Placeholder storage has not been allocated on MPS device!"
            )


class _EmbeddingUnknownCheckpointShape:
    """An embedder wrapper matching neither the torch (``model_``) nor the
    ONNX (``session_``) checkpoint shape, and whose attribute access raises
    something other than AttributeError — exercising the probe's broad
    exception guard rather than getattr()'s built-in default handling."""

    device = "unrecognized-device-repr"

    def __getattr__(self, name: str):
        if name in ("model_", "session_"):
            raise RuntimeError(f"no attribute path for {name!r} on this checkpoint")
        raise AttributeError(name)


def _patch_pyannote_pipeline_cls(
    monkeypatch: pytest.MonkeyPatch, fake_pipeline: _FakePipelineForLoad
) -> None:
    """Stub out ``pyannote.audio.Pipeline.from_pretrained`` at import time.

    ``_load_pipeline`` does ``from pyannote.audio import Pipeline`` inside
    the function body, so a module-level fake in ``sys.modules`` is what
    that import statement picks up — same pattern as the ``torch`` fakes
    above. This avoids any real model download / HF network access.
    """
    fake_module = types.SimpleNamespace(
        Pipeline=types.SimpleNamespace(
            from_pretrained=lambda model_id, token=None: fake_pipeline
        )
    )
    monkeypatch.setitem(sys.modules, "pyannote.audio", fake_module)


class TestLoadPipeline:
    """_load_pipeline: untested MPS->CPU fallback branch + device probe."""

    def test_load_pipeline_mps_to_cpu_fallback(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """.to('mps') raising RuntimeError falls back to CPU without crashing.

        Covers the currently-untested except-RuntimeError branch.
        """
        fake_pipeline = _FakePipelineForLoad(fail_mps=True)
        _patch_pyannote_pipeline_cls(monkeypatch, fake_pipeline)

        pipeline, device_used = scarecrow.diarizer._load_pipeline("model-id", "mps")

        assert device_used == "cpu"
        assert pipeline is fake_pipeline
        assert fake_pipeline.to_calls == ["mps", "cpu"]

    def test_mps_success_stays_on_mps(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Sanity check: a successful .to('mps') is not redirected to CPU."""
        fake_pipeline = _FakePipelineForLoad(fail_mps=False)
        _patch_pyannote_pipeline_cls(monkeypatch, fake_pipeline)

        pipeline, device_used = scarecrow.diarizer._load_pipeline("model-id", "mps")

        assert device_used == "mps"
        assert pipeline is fake_pipeline
        assert fake_pipeline.to_calls == ["mps"]

    def test_device_probe_never_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Device probe tolerates a missing/unexpected attribute path.

        A checkpoint shape lacking both ``_embedding.model_`` and
        ``_embedding.session_`` (and whose attribute access itself raises)
        must not prevent a successful pipeline load.
        """
        fake_pipeline = _FakePipelineForLoad(
            embedding=_EmbeddingUnknownCheckpointShape()
        )
        _patch_pyannote_pipeline_cls(monkeypatch, fake_pipeline)

        pipeline, device_used = scarecrow.diarizer._load_pipeline("model-id", "mps")

        assert device_used == "mps"
        assert pipeline is fake_pipeline

    def test_device_probe_missing_embedding_attribute(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A pipeline with no ``_embedding`` attribute at all still loads."""
        fake_pipeline = _FakePipelineForLoad()
        _patch_pyannote_pipeline_cls(monkeypatch, fake_pipeline)

        pipeline, device_used = scarecrow.diarizer._load_pipeline("model-id", "mps")

        assert device_used == "mps"
        assert pipeline is fake_pipeline

    def test_device_probe_logs_at_debug(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The probe logs its findings at debug level (not warning/error)."""
        fake_pipeline = _FakePipelineForLoad(
            embedding=_EmbeddingUnknownCheckpointShape()
        )
        _patch_pyannote_pipeline_cls(monkeypatch, fake_pipeline)

        with caplog.at_level(logging.DEBUG, logger="scarecrow.diarizer"):
            scarecrow.diarizer._load_pipeline("model-id", "mps")

        assert any("device probe" in r.message.lower() for r in caplog.records), (
            "Expected a debug-level device probe log record"
        )
        assert not any(r.levelno > logging.DEBUG for r in caplog.records), (
            "Device probe must never log above debug"
        )
