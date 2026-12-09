"""SPEAKERS-note parsing/formatting and small path/label-mapping utilities."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scarecrow.diarizer import (
    SpeakersInfo,
    _audio_path,
    _diarization_path,
    _extract_segment_offsets,
    _find_speaker_at,
    _map_speaker_label,
    find_last_speakers_note_text,
    find_speakers_note,
    format_speakers_confirmation,
    parse_speakers_note,
)

# ---------------------------------------------------------------------------
# Shared SPEAKERS-note fixture (also parsed by ScarecrowParticipantRowsTests)
# ---------------------------------------------------------------------------

SPEAKERS_NOTE_FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "speakers_note_cases.json").read_text(
        encoding="utf-8"
    )
)


@pytest.mark.parametrize("case", SPEAKERS_NOTE_FIXTURE, ids=lambda case: case["name"])
def test_speakers_note_fixture_parses_like_the_mac_editor(case) -> None:
    """Every shared note case yields the same names on both sides of the bridge."""
    info = parse_speakers_note(case["note"])
    assert info.mic_speakers == case["mic"]
    assert info.sys_speakers == case["sys"]


# ---------------------------------------------------------------------------
# parse_speakers_note
# ---------------------------------------------------------------------------


class TestParseSpeakersNote:
    def test_mic_and_sys(self) -> None:
        info = parse_speakers_note("mic:Dave sys:Mira,Jordan")
        assert info.mic_speakers == ["Dave"]
        assert info.sys_speakers == ["Mira", "Jordan"]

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
        info = parse_speakers_note("sys:Mira,Jordan")
        assert info.mic_speakers == []
        assert info.sys_speakers == ["Mira", "Jordan"]

    def test_mic_only(self) -> None:
        info = parse_speakers_note("mic:Dave")
        assert info.mic_speakers == ["Dave"]
        assert info.sys_speakers == []

    def test_bare_names_in_person(self) -> None:
        info = parse_speakers_note("Dave,Sarah,Mira")
        assert info.mic_speakers == ["Dave", "Sarah", "Mira"]
        assert info.sys_speakers == []

    def test_bare_names_space_separated(self) -> None:
        info = parse_speakers_note("Dave Sarah Mira")
        assert info.mic_speakers == ["Dave", "Sarah", "Mira"]
        assert info.sys_speakers == []

    def test_mixed_bare_and_prefix(self) -> None:
        """If mic: prefix is present, bare names are ignored."""
        info = parse_speakers_note("mic:Dave sys:Mira ExtraName")
        assert info.mic_speakers == ["Dave"]
        assert info.sys_speakers == ["Mira"]

    def test_empty_string(self) -> None:
        info = parse_speakers_note("")
        assert info.mic_speakers == []
        assert info.sys_speakers == []

    def test_whitespace_only(self) -> None:
        info = parse_speakers_note("   ")
        assert info.mic_speakers == []
        assert info.sys_speakers == []

    def test_case_insensitive_prefix(self) -> None:
        info = parse_speakers_note("MIC:Dave SYS:Mira")
        assert info.mic_speakers == ["Dave"]
        assert info.sys_speakers == ["Mira"]

    def test_trailing_comma_ignored(self) -> None:
        info = parse_speakers_note("sys:Mira,Jordan,")
        assert info.sys_speakers == ["Mira", "Jordan"]

    def test_bare_names_strips_and_conjunction(self) -> None:
        info = parse_speakers_note("Jordan and Dan")
        assert info.mic_speakers == ["Jordan", "Dan"]

    def test_bare_names_strips_ampersand(self) -> None:
        info = parse_speakers_note("Jordan & Dan")
        assert info.mic_speakers == ["Jordan", "Dan"]

    def test_comma_between_prefixes(self) -> None:
        """A common user mistake: comma directly between mic: and sys: groups."""
        info = parse_speakers_note("mic:Dave,sys:Mira")
        assert info.mic_speakers == ["Dave"]
        assert info.sys_speakers == ["Mira"]

    def test_comma_between_prefixes_multi_names(self) -> None:
        info = parse_speakers_note("mic:Dave,Sarah,sys:Mira,Jordan")
        assert info.mic_speakers == ["Dave", "Sarah"]
        assert info.sys_speakers == ["Mira", "Jordan"]

    def test_reversed_order_no_space(self) -> None:
        info = parse_speakers_note("sys:Mira,mic:Dave")
        assert info.mic_speakers == ["Dave"]
        assert info.sys_speakers == ["Mira"]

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
        info = SpeakersInfo(mic_speakers=["Dave"], sys_speakers=["Mira", "Jordan"])
        assert (
            format_speakers_confirmation(info)
            == "Speakers set — mic: Dave | sys: Mira, Jordan"
        )

    def test_sys_only(self) -> None:
        info = SpeakersInfo(sys_speakers=["Mira"])
        assert format_speakers_confirmation(info) == "Speakers set — sys: Mira"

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
            speaker_names=["Mira", "Jordan"],
            all_labels=["SPEAKER_00", "SPEAKER_01"],
        )
        assert result == "Mira"

    def test_maps_second_speaker(self) -> None:
        result = _map_speaker_label(
            "SPEAKER_01",
            speaker_names=["Mira", "Jordan"],
            all_labels=["SPEAKER_00", "SPEAKER_01"],
        )
        assert result == "Jordan"

    def test_generic_label_when_count_mismatch(self) -> None:
        result = _map_speaker_label(
            "SPEAKER_00",
            speaker_names=["Mira"],  # 1 name, 2 labels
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


class TestMapSpeakerLabelOverrides:
    def test_overrides_win_over_position_order(self) -> None:
        # Without overrides: SPEAKER_00 → "Mira" (position 0)
        assert (
            _map_speaker_label(
                "SPEAKER_00",
                ["Mira", "Jordan"],
                ["SPEAKER_00", "SPEAKER_01"],
            )
            == "Mira"
        )
        # With overrides: SPEAKER_00 → "Jordan" (override wins)
        assert (
            _map_speaker_label(
                "SPEAKER_00",
                ["Mira", "Jordan"],
                ["SPEAKER_00", "SPEAKER_01"],
                overrides={"SPEAKER_00": "Jordan"},
            )
            == "Jordan"
        )

    def test_overrides_partial_falls_back(self) -> None:
        # SPEAKER_00 has override, SPEAKER_01 doesn't → position fallback
        assert (
            _map_speaker_label(
                "SPEAKER_01",
                ["Mira", "Jordan"],
                ["SPEAKER_00", "SPEAKER_01"],
                overrides={"SPEAKER_00": "Renamed"},
            )
            == "Jordan"
        )

    def test_overrides_none_uses_position_order(self) -> None:
        assert (
            _map_speaker_label(
                "SPEAKER_00",
                ["Mira"],
                ["SPEAKER_00"],
                overrides=None,
            )
            == "Mira"
        )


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
