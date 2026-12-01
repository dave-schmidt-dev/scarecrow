"""label_events core behavior, its JSON schema, and speaker-override load/save."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from scarecrow.diarizer import (
    _diarization_path,
    extract_speaker_samples,
    label_events,
    load_speaker_overrides,
    save_speaker_overrides,
)
from scarecrow.recording_document import (
    DocumentReadOnlyError,
    DocumentSourceConflictError,
)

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
                "speaker_names": ["Mira", "Jordan"],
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

        assert labeled[0]["speaker"] == "Mira"
        assert labeled[1]["speaker"] == "Jordan"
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
                "speaker_names": ["Mira"],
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
            "speaker_names": ["Mira", "Jordan"],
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
        assert labeled[0].get("speaker") == "Mira"


class TestSpeakerOverrides:
    def test_load_missing_returns_none(self, tmp_path: Path) -> None:
        assert load_speaker_overrides(tmp_path) is None

    def test_save_and_load_round_trip(self, tmp_path: Path) -> None:
        save_speaker_overrides(tmp_path, {"SPEAKER_00": "Mira", "SPEAKER_01": "Jordan"})
        loaded = load_speaker_overrides(tmp_path)
        assert loaded == {"SPEAKER_00": "Mira", "SPEAKER_01": "Jordan"}

    def test_save_strips_empty_values(self, tmp_path: Path) -> None:
        save_speaker_overrides(
            tmp_path, {"SPEAKER_00": "Mira", "SPEAKER_01": "  ", "SPEAKER_02": ""}
        )
        loaded = load_speaker_overrides(tmp_path)
        assert loaded == {"SPEAKER_00": "Mira"}

    def test_save_writes_schema_version(self, tmp_path: Path) -> None:
        save_speaker_overrides(tmp_path, {"SPEAKER_00": "Mira"})
        data = json.loads((tmp_path / "speakers.json").read_text())
        assert data["version"] == 1
        assert data["mappings"] == {"SPEAKER_00": "Mira"}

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


# ---------------------------------------------------------------------------
# Canonical projection unavailable -> legacy labeling fallback
# ---------------------------------------------------------------------------

_PROJECTION_TARGET = "scarecrow.recording_voice_assignments.consumer_projection"


def _write_legacy_session(session_dir: Path) -> list[dict]:
    """Write a segment-1 sidecar plus legacy speakers.json; return events."""
    _diarization_path(session_dir, "sys", 1).write_text(
        json.dumps(
            {
                "version": 1,
                "channel": "sys",
                "segment": 1,
                "speaker_names": [],
                "mic_speaker": "Dave",
                "segment_elapsed_offset": 0,
                "segments": [
                    {"start": 0.0, "end": 10.0, "speaker": "SPEAKER_00"},
                    {"start": 10.5, "end": 20.0, "speaker": "SPEAKER_01"},
                ],
            }
        ),
        encoding="utf-8",
    )
    save_speaker_overrides(session_dir, {"SPEAKER_00": "Mira", "SPEAKER_01": "Jordan"})
    return [
        {"type": "transcript", "elapsed": 5, "text": "Hello there", "source": "sys"},
        {"type": "transcript", "elapsed": 15, "text": "Hi back", "source": "sys"},
        {"type": "transcript", "elapsed": 8, "text": "My mic text", "source": "mic"},
    ]


def _raiser(exc: Exception):
    def _raise(_session: Path) -> dict | None:
        raise exc

    return _raise


_UNAVAILABLE_ERRORS = [
    pytest.param(DocumentReadOnlyError("correction state unavailable"), id="ro"),
    pytest.param(DocumentSourceConflictError("transcript reprocessed"), id="conf"),
]


class TestProjectionUnavailableFallback:
    @pytest.mark.parametrize("exc", _UNAVAILABLE_ERRORS)
    def test_label_events_keeps_legacy_labels(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        exc: Exception,
    ) -> None:
        events = _write_legacy_session(tmp_path)
        monkeypatch.setattr(_PROJECTION_TARGET, lambda _s: None)
        baseline = label_events(events, tmp_path, segment=1, segment_elapsed_offset=0)
        assert [e.get("speaker") for e in baseline] == ["Mira", "Jordan", "Dave"]

        monkeypatch.setattr(_PROJECTION_TARGET, _raiser(exc))
        with caplog.at_level(logging.WARNING, logger="scarecrow.diarizer"):
            labeled = label_events(
                events, tmp_path, segment=1, segment_elapsed_offset=0
            )

        assert labeled == baseline
        messages = [r.getMessage() for r in caplog.records]
        assert any("canonical_projection_unavailable" in m for m in messages)
        assert not any("Hello there" in m for m in messages)

    @pytest.mark.parametrize("exc", _UNAVAILABLE_ERRORS)
    def test_extract_speaker_samples_keeps_legacy_samples(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc: Exception
    ) -> None:
        events = _write_legacy_session(tmp_path)
        monkeypatch.setattr(_PROJECTION_TARGET, lambda _s: None)
        baseline = extract_speaker_samples(tmp_path, 1, events)
        assert baseline["SPEAKER_00"]["samples"] == ["Hello there"]

        monkeypatch.setattr(_PROJECTION_TARGET, _raiser(exc))
        assert extract_speaker_samples(tmp_path, 1, events) == baseline
