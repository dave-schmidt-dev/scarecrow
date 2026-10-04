"""Whole spans establish membership; display fallback points never do."""

import pytest

from scarecrow.recording_document_projection import confident_membership


@pytest.mark.parametrize(
    "event,spans,expected",
    [
        ({"elapsed": 1}, [{"start": 0, "end": 2, "speaker": "A"}], None),
        (
            {"audio_start_s": 0, "audio_end_s": 2},
            [
                {"start": 0, "end": 1, "speaker": "A"},
                {"start": 1, "end": 2, "speaker": "B"},
            ],
            None,
        ),
        (
            {"audio_start_s": 0, "audio_end_s": 2},
            [
                {"start": 0, "end": 2, "speaker": "A"},
                {"start": 1, "end": 2, "speaker": "B"},
            ],
            None,
        ),
        (
            {"audio_start_s": 2, "audio_end_s": 3},
            [{"start": 0, "end": 1, "speaker": "A"}],
            None,
        ),
        (
            {"audio_start_s": 0, "audio_end_s": 3},
            [
                {"start": 0, "end": 1, "speaker": "A"},
                {"start": 2, "end": 3, "speaker": "A"},
            ],
            None,
        ),
        (
            {"audio_start_s": 0, "audio_end_s": 2},
            [{"start": 0, "end": 2, "speaker": "A"}],
            "A",
        ),
    ],
)
def test_confident_whole_membership(event, spans, expected):
    assert confident_membership(event, spans) == expected
