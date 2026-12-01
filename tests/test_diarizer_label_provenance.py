"""
label_events honoring overrides, per-segment provenance, segment-override persistence,
and extract_speaker_samples.
"""

from __future__ import annotations

import json
from pathlib import Path

from scarecrow.diarizer import (
    _diarization_path,
    _load_segment_overrides,
    extract_speaker_samples,
    label_events,
    save_segment_overrides,
    save_speaker_overrides,
)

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


class TestLabelEventsHonorsOverrides:
    def test_overrides_applied_to_sys_events(self, tmp_path: Path) -> None:
        _write_sys_sidecar(
            tmp_path,
            segments=[
                {"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00"},
                {"start": 5.0, "end": 10.0, "speaker": "SPEAKER_01"},
            ],
            speaker_names=["Mira", "Jordan"],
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
