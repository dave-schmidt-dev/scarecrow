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


def _decision(entry_id: str, name: str = "Human Hana") -> dict:
    return {
        "recording_id": "r",
        "source_sha256": "s",
        "run_id": "live",
        "segment_id": "live",
        "cluster_label": "live",
        "source": "mic",
        "remember": False,
        "confirm_whole_entry": True,
        "provenance": "human",
        "name": name,
        "entry_id": entry_id,
    }


def _voice(entries: dict) -> dict:
    return {VOICE_KEY: metadata_correction({"assignments": {}, "entries": entries})}


def test_many_same_speaker_lines_fold_into_one_group_and_round_trip():
    entries = {f"line_{i}": _decision(f"line_{i}") for i in range(8000)}
    before, after = _voice({}), _voice(entries)
    delta = make_delta(before, after)
    change = delta[VOICE_KEY]["value"]
    assert change["voice_delta_version"] == 2
    assert len(change["voice_delta"]["groups"]) == 1
    assert len(json.dumps(delta)) < 200_000
    assert apply_delta(before, delta) == after
    # The reverse (undo) change is just as small and restores the empty map.
    undo = make_delta(after, before)
    assert len(json.dumps(undo)) < 200_000
    assert apply_delta(after, undo) == before


def test_grouped_and_per_key_encodings_replay_to_the_same_state():
    from scarecrow import recording_document_voice_deltas as voice_deltas

    entries = {f"line_{i}": _decision(f"line_{i}") for i in range(40)}
    entries["odd"] = _decision("odd", "Odd")
    before, after = _voice({}), _voice(entries)
    grouped = make_delta(before, after)
    assert grouped[VOICE_KEY]["value"]["voice_delta_version"] == 2
    old_min = voice_deltas.MIN_GROUP_SIZE
    voice_deltas.MIN_GROUP_SIZE = 10**9
    try:
        legacy = make_delta(before, after)
    finally:
        voice_deltas.MIN_GROUP_SIZE = old_min
    assert legacy[VOICE_KEY]["value"]["voice_delta_version"] == 1
    assert apply_delta(before, grouped) == apply_delta(before, legacy) == after


def test_a_small_change_stays_in_the_per_key_form():
    before = _voice({f"line_{i}": _decision(f"line_{i}") for i in range(30)})
    after = copy.deepcopy(before)
    after[VOICE_KEY]["value"]["entries"]["line_3"]["name"] = "New"
    change = make_delta(before, after)[VOICE_KEY]["value"]
    assert change["voice_delta_version"] == 1
    assert "groups" not in change["voice_delta"]


def _grouped(**overrides) -> dict:
    group = {"before": None, "after": {"name": "n"}, "ids": ["a", "b"]}
    group.update(overrides)
    return {
        VOICE_KEY: {
            "value": {
                "voice_delta_version": 2,
                "before_present": True,
                "after_present": True,
                "voice_delta": {"groups": [group]},
            }
        }
    }


@pytest.mark.parametrize(
    "bad",
    [
        _grouped(ids=["a", "a"]),
        _grouped(ids=[]),
        _grouped(ids=["a", 7]),
        _grouped(after=None),
        _grouped(after={"name": "n", "entry_id": "a"}),
        _grouped(extra=True),
    ],
)
def test_malformed_voice_groups_are_rejected(bad):
    with pytest.raises(DocumentCorruptError):
        validate_delta(bad)


def test_group_versions_must_match_their_shape():
    plain = _grouped()
    plain[VOICE_KEY]["value"]["voice_delta_version"] = 1
    with pytest.raises(DocumentCorruptError):
        validate_delta(plain)
    empty = _grouped()
    del empty[VOICE_KEY]["value"]["voice_delta"]["groups"]
    with pytest.raises(DocumentCorruptError):
        validate_delta(empty)
    shared = _grouped()
    shared[VOICE_KEY]["value"]["voice_delta"]["entries"] = {"a": [None, {"x": 1}]}
    with pytest.raises(DocumentCorruptError):
        validate_delta(shared)


def test_group_before_state_is_checked_for_every_id():
    stale = _voice({"b": _decision("b")})
    delta = make_delta(
        _voice({}), _voice({f"l{i}": _decision(f"l{i}") for i in range(9)})
    )
    delta[VOICE_KEY]["value"]["voice_delta"]["groups"][0]["ids"].append("b")
    delta[VOICE_KEY]["value"]["voice_delta"]["groups"][0]["ids"].sort()
    with pytest.raises(DocumentCorruptError):
        apply_delta(stale, delta)
