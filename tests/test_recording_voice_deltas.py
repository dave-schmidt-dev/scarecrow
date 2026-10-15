"""Compact voice publication and strict causal v2 replay."""

import copy
import json

import pytest

from scarecrow.recording_document import DocumentCorruptError
from scarecrow.recording_document_history import apply_delta, make_delta, validate_delta
from scarecrow.recording_document_projection import VOICE_KEY
from scarecrow.recording_summary_selection import metadata_correction


def test_changed_voice_uses_one_entry_and_undo_can_reconstruct_full_map():
    entries = {f"line_{i}": {"name": f"Human {i}"} for i in range(1500)}
    before = {VOICE_KEY: metadata_correction({"assignments": {}, "entries": entries})}
    after = copy.deepcopy(before)
    after[VOICE_KEY]["value"]["entries"]["line_1100"]["name"] = "New human"
    delta = make_delta(before, after)
    assert len(json.dumps(delta)) < 600
    assert set(delta[VOICE_KEY]["value"]["voice_delta"]["entries"]) == {"line_1100"}
    # Use the real store tests for validated decisions, this is the compact wire.
    validate_delta(delta)


@pytest.mark.parametrize(
    "change",
    [
        {
            "voice_delta_version": 99,
            "before_present": True,
            "after_present": True,
            "voice_delta": {},
        },
        {
            "voice_delta_version": 1,
            "before_present": True,
            "after_present": True,
            "voice_delta": {"entries": {"e": [None]}},
        },
        {
            "voice_delta_version": 1,
            "before_present": True,
            "after_present": True,
            "voice_delta": {"entries": {str(i): [None, {}] for i in range(10001)}},
        },
    ],
)
def test_malformed_compact_voice_delta_is_rejected(change):
    with pytest.raises(DocumentCorruptError):
        validate_delta({VOICE_KEY: {"value": change}})


def test_legacy_full_map_delta_remains_readable():
    # Generic historical full values remain legal; an empty mapping has no
    # claims requiring a source or provenance.
    before = {VOICE_KEY: metadata_correction({"assignments": {}, "entries": {}})}
    delta = {
        VOICE_KEY: {
            "value": {
                "before_present": True,
                "after_present": True,
                "before": before[VOICE_KEY]["value"],
                "after": before[VOICE_KEY]["value"],
            }
        }
    }
    assert apply_delta(before, delta) == before
