"""Synthetic regressions for leading speaker labels in live summary items."""

import json

import pytest

from scarecrow.live_summary_requests import parse_output
from scarecrow.live_summary_sections import (
    PASS_A_SYSTEM,
    PASS_B_SYSTEM,
    _substitute_names,
)


@pytest.mark.parametrize(
    "item",
    [
        "[S:a] The speaker proposed a date",
        "[S:a] This speaker proposed a date",
        "[S:a]: The speaker proposed a date",
        "[S:a]: This speaker proposed a date",
        "[S:a] proposed a date",
        "[S:a] the SPEAKER proposed a date",
    ],
)
def test_leading_marker_renders_name_separator_without_repeated_speaker(item):
    names = {"a": "Avery"}
    already_colon = "[S:a]: confirmed a date"
    mid_sentence = "The speaker asked [S:a] to propose a date"
    payload = {
        "overview_add": "",
        "key_points": [item, already_colon, mid_sentence],
        "decisions": ["[S:a] The speaker's proposal changed"],
        "action_items": [],
        "open_questions": [],
    }
    parsed = parse_output(
        json.dumps(payload), speaker_ids=set(names), speaker_names=names
    )
    assert parsed is not None
    assert parsed["key_points"] == [
        "[S:a]: proposed a date",
        already_colon,
        "The speaker asked Avery to propose a date",
    ]
    rendered = _substitute_names(parsed, names, lambda identity: identity)
    assert rendered["decisions"] == ["Avery: The speaker's proposal changed"]
    assert rendered["key_points"] == [
        "Avery: proposed a date",
        "Avery: confirmed a date",
        "The speaker asked Avery to propose a date",
    ]


@pytest.mark.parametrize("lead", ["[S:a] ", "[S:a]: "])
@pytest.mark.parametrize(
    "body",
    [
        "The speaker of the House objected",
        "This speaker of the House objected",
        "the SPEAKER OF the House objected",
        "The speaker who chaired objected",
        "This speaker that chaired objected",
        "The speaker whose gavel fell objected",
        "The speaker\tof the House objected",
    ],
)
def test_speaker_heading_a_longer_noun_phrase_is_kept_after_a_marker(lead, body):
    names = {"a": "Avery"}
    payload = {
        "overview_add": "",
        "key_points": [lead + body],
        "decisions": [],
        "action_items": [],
        "open_questions": [],
    }
    parsed = parse_output(
        json.dumps(payload), speaker_ids=set(names), speaker_names=names
    )
    assert parsed is not None
    assert parsed["key_points"] == [f"[S:a]: {body}"]
    rendered = _substitute_names(parsed, names, lambda identity: identity)
    assert rendered["key_points"] == [f"Avery: {body}"]


@pytest.mark.parametrize("prompt", [PASS_A_SYSTEM, PASS_B_SYSTEM])
def test_pass_prompts_forbid_repeating_the_speaker_after_a_marker(prompt):
    assert (
        'An item starting with a [S:id] marker must not also say "the speaker" '
        'or "this speaker".' in prompt
    )


def test_unattributed_items_drop_a_copied_speaker_name_prefix():
    """One named speaker: the model gets no names but may still copy one.

    Owner report 2026-11-12 (class recording): "DrBoateng Week 8 begins..."
    reached the live summary because the name cleanup had an empty name list.
    """
    names = {"sys:1": "DrBoateng"}
    payload = {
        "overview_add": "DrBoateng: The class reviewed week 8",
        "key_points": [
            "DrBoateng Week 8 begins with routing",
            "DrBoateng's slides cover routing",
            "DrBoateng asked about labs",
        ],
        "decisions": ['DrBoateng "Read chapter 4" was quoted', "Week 8 covers routing"],
        "action_items": ["DrBoateng Submit lab 3 by Friday"],
        "open_questions": [],
    }
    parsed = parse_output(
        json.dumps(payload),
        speaker_ids=set(),
        speaker_names={},
        decorative_names=names,
    )
    assert parsed is not None
    assert parsed["overview_add"] == "The class reviewed week 8"
    assert parsed["key_points"] == [
        "Week 8 begins with routing",
        # Possessive, lowercase predicate and quoted bodies keep the name.
        "DrBoateng's slides cover routing",
        "DrBoateng asked about labs",
    ]
    assert parsed["decisions"] == [
        'DrBoateng "Read chapter 4" was quoted',
        "Week 8 covers routing",
    ]
    assert parsed["action_items"] == ["Submit lab 3 by Friday"]


def test_attributed_items_ignore_decorative_names():
    names = {"a": "Avery"}
    payload = {
        "overview_add": "",
        "key_points": ["[S:a] proposed a date"],
        "decisions": [],
        "action_items": [],
        "open_questions": [],
    }
    parsed = parse_output(
        json.dumps(payload),
        speaker_ids=set(names),
        speaker_names=names,
        decorative_names={"b": "Blake"},
    )
    assert parsed is not None
    assert parsed["key_points"] == ["[S:a]: proposed a date"]
