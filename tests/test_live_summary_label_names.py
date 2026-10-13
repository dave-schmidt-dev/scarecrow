"""Synthetic regressions for repeated speaker names in live summary items."""

import json

from scarecrow.live_summary_annotations import LiveSummaryAnnotationMixin
from scarecrow.live_summary_context import (
    context_rebase_prompt,
    strip_leading_speaker_prefix,
)
from scarecrow.live_summary_requests import parse_output
from scarecrow.live_summary_sections import _replace_placeholders

AVERY = {"a": "Avery"}


def _batch(item):
    return {
        "overview_add": "",
        "key_points": [item],
        "decisions": [],
        "action_items": [],
        "open_questions": [],
    }


def _canonicalize(item, names):
    parsed = parse_output(
        json.dumps(_batch(item)), speaker_ids=set(names), speaker_names=names
    )
    assert parsed is not None
    [text] = parsed["key_points"]
    return text


def _render(text, names):
    return _replace_placeholders(text, names, lambda identity: identity)


def test_marker_with_same_name_renders_without_repetition():
    item = "[S:a] Avery notes that the budget slipped."
    text = _canonicalize(item, AVERY)
    assert text == "[S:a] notes that the budget slipped."
    assert _render(text, AVERY) == "Avery notes that the budget slipped."


def test_colon_marker_with_same_name_renders_without_repetition():
    item = "[S:a]: Avery notes that the budget slipped."
    text = _canonicalize(item, AVERY)
    assert text == "[S:a] notes that the budget slipped."
    assert _render(text, AVERY) == "Avery notes that the budget slipped."


def test_explicit_same_name_label_drops_the_repeat():
    item = "Avery: Avery noted the deadline."
    text = _canonicalize(item, AVERY)
    assert text == "[S:a] noted the deadline."
    assert _render(text, AVERY) == "Avery noted the deadline."


def test_possessive_keeps_the_apostrophe_after_the_marker():
    item = "[S:a] Avery's plan slipped."
    text = _canonicalize(item, AVERY)
    assert text == "[S:a]'s plan slipped."
    assert _render(text, AVERY) == "Avery's plan slipped."


def test_possessive_marker_is_idempotent_and_survives_rename():
    for apostrophe in ("'", "\u2019"):
        item = f"[S:a] Avery{apostrophe}s plan slipped."
        canonical = f"[S:a]{apostrophe}s plan slipped."
        once = _canonicalize(item, AVERY)
        twice = _canonicalize(once, AVERY)
        renamed = _canonicalize(twice, {"a": "Blake"})

        assert once == canonical
        assert twice == canonical
        assert renamed == canonical
        assert _render(renamed, {"a": "Blake"}) == f"Blake{apostrophe}s plan slipped."


def test_possessive_marker_is_preserved_in_context_rebase_admission():
    for apostrophe in ("'", "\u2019"):
        canonical = _canonicalize(f"[S:a] Avery{apostrophe}s plan slipped.", AVERY)
        body, speaker_ids = strip_leading_speaker_prefix(canonical)
        item = {"id": "item-1", "section": "key_points", "text": canonical}
        job = {
            "chunks": [{"items": [item]}],
            "covered_items": [item],
            "speaker_names": AVERY,
            "context_data": [],
            "tail": [],
            "speaker_changes": [],
            "overview_existing_ids": [],
        }

        prompt, target_state = context_rebase_prompt(job, 0)

        assert speaker_ids == ["a"]
        assert body == f"{apostrophe}s plan slipped."
        assert prompt is not None
        assert target_state["key_points"] == [
            {
                "id": "item-1",
                "text": body,
                "t": None,
                "speaker_ids": ["a"],
            }
        ]


def test_attribute_names_keeps_single_possessive_marker_adjacent():
    for apostrophe in ("'", "\u2019"):
        text = f"{apostrophe}s plan slipped."
        assert (
            LiveSummaryAnnotationMixin._attribute_names(text, ["a"], AVERY)
            == f"[S:a]{text}"
        )

    assert (
        LiveSummaryAnnotationMixin._attribute_names("Plan slipped.", ["a"], AVERY)
        == "[S:a]: Plan slipped."
    )
    assert (
        LiveSummaryAnnotationMixin._attribute_names(
            "'s plan slipped.", ["a", "b"], {"a": "Avery", "b": "Blake"}
        )
        == "[S:a], [S:b]: 's plan slipped."
    )
    assert (
        LiveSummaryAnnotationMixin._attribute_names("'s plan slipped.", ["x"], AVERY)
        == "'s plan slipped."
    )


def test_a_different_speakers_name_is_left_alone():
    names = {"a": "Avery", "b": "Blake"}
    item = "[S:a] Blake asked about the budget."
    text = _canonicalize(item, names)
    assert text == "[S:a]: Blake asked about the budget."
    assert _render(text, names) == "Avery: Blake asked about the budget."


def test_a_name_that_only_prefixes_a_longer_word_is_left_alone():
    item = "[S:a] Averyville expansion approved."
    text = _canonicalize(item, AVERY)
    assert text == "[S:a]: Averyville expansion approved."
    assert "Averyville" in _render(text, AVERY)


def test_the_name_match_is_case_insensitive():
    item = "[S:a] aVeRy notes that the budget slipped."
    assert _canonicalize(item, AVERY) == "[S:a] notes that the budget slipped."


def test_multiple_leading_markers_do_not_trigger_the_name_rule():
    names = {"a": "Avery", "b": "Blake"}
    item = "[S:a], [S:b] Avery notes that the budget slipped."
    text = _canonicalize(item, names)
    assert text == "[S:a], [S:b]: Avery notes that the budget slipped."
    assert _render(text, names) == (
        "Avery, Blake: Avery notes that the budget slipped."
    )


def test_a_rename_after_canonicalization_renders_the_new_name():
    item = "[S:a] Avery owns the follow-up."
    text = _canonicalize(item, AVERY)
    assert text == "[S:a] owns the follow-up."
    assert _render(text, {"a": "Blake"}) == "Blake owns the follow-up."


def test_stripped_form_accepts_marker_then_single_space():
    body, ids = strip_leading_speaker_prefix("[S:a] notes the budget.")
    assert ids == ["a"]
    assert body == "notes the budget."
