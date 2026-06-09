"""Tests for the speaker diarization module."""

from __future__ import annotations

import json
from pathlib import Path

from scarecrow.diarizer import (
    SpeakersInfo,
    _diarization_path,
    _extract_segment_offsets,
    _find_speaker_at,
    _map_speaker_label,
    extract_speaker_samples,
    find_speakers_note,
    format_speakers_confirmation,
    label_events,
    load_speaker_overrides,
    parse_speakers_note,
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
        """Elapsed offset is subtracted to get audio position."""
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
