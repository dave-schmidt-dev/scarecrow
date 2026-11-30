"""Synthetic regressions for repeated speaker names in live summary items."""

import json
import threading
from copy import deepcopy
from pathlib import Path

import pytest

from scarecrow.live_summary_activity import LiveSummaryActivityMixin
from scarecrow.live_summary_annotations import LiveSummaryAnnotationMixin
from scarecrow.live_summary_context import (
    context_rebase_prompt,
    strip_leading_speaker_prefix,
)
from scarecrow.live_summary_requests import parse_output
from scarecrow.live_summary_sections import _replace_placeholders, _substitute_names
from tests._live_summary_scheduler_rig import (
    FakeChild,
    append_event,
    batch,
    make_session,
    scheduler_for,
    start,
    transcript_event,
    wait_for,
    words,
)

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


def test_mixed_case_name_is_not_removed_as_a_duplicate():
    item = "[S:a] aVeRy notes that the budget slipped."
    canonical = _canonicalize(item, AVERY)
    assert canonical == "[S:a]: aVeRy notes that the budget slipped."
    assert _render(canonical, AVERY) == "Avery: aVeRy notes that the budget slipped."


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


def test_duplicate_leading_ids_are_removed_instead_of_becoming_body_names():
    assert (
        _canonicalize("[S:a] [S:a] Avery opens class.", AVERY) == "[S:a] opens class."
    )
    assert (
        _canonicalize("[S:a], [S:a]: Avery opens class.", AVERY) == "[S:a] opens class."
    )


@pytest.mark.parametrize("meeting_type", ["absent", None, "general", "class", "work"])
def test_publish_content_first_keeps_named_subjects_and_stored_ids(
    tmp_path: Path, meeting_type
):
    class Publisher(LiveSummaryActivityMixin):
        def __init__(self):
            self._lock = threading.RLock()
            self._session_dir = tmp_path
            self._clock = lambda: 10.0
            self.events = []
            self._emit_callback = self.events.append
            self._warnings = set()
            self._summary_gaps = []
            self._overlays = {}
            self._activity = None
            self._revision = 0
            self._content_updated_at = 0.0
            self._display_source = None
            self._stored_state = {}
            self._status = "idle"
            self._last_refresh = 0.0

        @staticmethod
        def _name_index():
            return {"a": "Avery", "b": "Blake"}, lambda identity: identity

    sections = {
        "overview": "[S:a]: Avery opens class.",
        "key_points": [
            {"id": "item-1", "text": "[S:a]: Avery opens class.", "t": 1.0},
            {
                "id": "item-2",
                "text": "[S:a], [S:b]: Avery spoke with Blake.",
                "t": 2.0,
            },
            {
                "id": "item-3",
                "text": "[S:a]: Avery's class meets Friday.",
                "t": 3.0,
            },
            {
                "id": "item-4",
                "text": "[S:a]'s class begins Monday.",
                "t": 4.0,
            },
            {"id": "item-5", "text": "[S:missing] Unmapped item.", "t": 5.0},
            {
                "id": "item-6",
                "text": "[S:a]: A key distinction is confidentiality.",
                "attribution": {"speaker_ids": ["a"], "label": "Avery", "body": "old"},
            },
            {"id": "item-7", "text": "Avery: The exam is Friday."},
        ],
        "decisions": [],
        "action_items": [],
        "open_questions": [],
    }
    publisher = Publisher()
    if meeting_type != "absent":
        publisher._meeting_type = meeting_type
    before = json.dumps(sections, sort_keys=True)
    publisher._publish(sections, sections, "running")

    published = json.loads((tmp_path / "live_summary.json").read_text())
    display = published["sections"]
    assert display["overview"] == "Avery opens class."
    single, joint, possessive, canonical_possessive, unmapped, point, legacy = display[
        "key_points"
    ]
    assert single["text"] == "Avery opens class."
    assert "attribution" not in single
    assert joint["text"] == "Avery spoke with Blake."
    assert "attribution" not in joint
    assert possessive["text"] == "Avery's class meets Friday."
    assert "attribution" not in possessive
    assert canonical_possessive["text"] == "Avery's class begins Monday."
    assert "attribution" not in canonical_possessive
    # An unnamed marker is dropped at render, never shown raw.
    assert unmapped["text"] == "Unmapped item."
    assert "attribution" not in unmapped
    assert point == {"id": "item-6", "text": "A key distinction is confidentiality."}
    assert legacy == {"id": "item-7", "text": "The exam is Friday."}
    assert publisher.events[-1]["sections"] == display
    assert json.dumps(sections, sort_keys=True) == before
    assert json.dumps(published["stored_state"], sort_keys=True) == before


def test_lowercase_common_words_matching_speaker_names_remain_attributed_bodies():
    names = {"w": "Will", "m": "May", "r": "Mark"}
    cases = [
        ("w", "will not attend the review."),
        ("m", "may need to reschedule."),
        ("r", "mark the exam dates."),
    ]
    for identity, body in cases:
        canonical = _canonicalize(f"[S:{identity}] {body}", names)
        assert canonical == f"[S:{identity}]: {body}"
        rendered = _substitute_names(
            {"key_points": [{"text": canonical}]},
            names,
            lambda speaker_id: speaker_id,
            include_attribution=True,
        )
        [item] = rendered["key_points"]
        assert item["text"] == f"{names[identity]}: {body}"
        assert item["attribution"] == {
            "speaker_ids": [identity],
            "label": names[identity],
            "body": body,
        }


def test_substitute_names_keeps_legacy_default_without_attribution_metadata():
    result = _substitute_names(
        {"key_points": [{"text": "[S:a] Avery opens class."}]},
        AVERY,
        lambda identity: identity,
    )
    [item] = result["key_points"]
    assert item["text"] == "Avery opens class."
    assert "attribution" not in item


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "[S:a]: A key distinction is confidentiality.",
            "A key distinction is confidentiality.",
        ),
        (
            "Avery: A key distinction is confidentiality.",
            "A key distinction is confidentiality.",
        ),
        ("[S:a], [S:b]: The exam is Friday.", "The exam is Friday."),
        ("[S:a] opens class.", "Avery opens class."),
        ("[S:a] Students asked about Lab 4.", "Students asked about Lab 4."),
        ("Avery opens class.", "Avery opens class."),
        ("Avery The wildcard selects columns.", "The wildcard selects columns."),
        (
            "Avery After every import, verify the count.",
            "After every import, verify the count.",
        ),
        ("Avery There are three export options.", "There are three export options."),
        ("Avery and Blake open class.", "Avery and Blake open class."),
        ("Avery's class starts Monday.", "Avery's class starts Monday."),
        ('Avery The query is "SELECT".', 'Avery The query is "SELECT".'),
        ("Avery SQL queries select columns.", "SQL queries select columns."),
        (
            "Avery Categorical columns have distinct values.",
            "Categorical columns have distinct values.",
        ),
        ("Avery Multiplication uses an asterisk.", "Multiplication uses an asterisk."),
        ("Avery I completed the course.", "Avery I completed the course."),
        ("[S:a]: Avery opens class.", "Avery opens class."),
        ("[S:a]: Blake asks Avery a question.", "Blake asks Avery a question."),
        ("[S:a]'s class starts Monday.", "Avery's class starts Monday."),
        ("[S:a]: Avery's class starts Monday.", "Avery's class starts Monday."),
        ("[S:a]: Avery and Blake open class.", "Avery and Blake open class."),
        ('[S:a]: "Read chapter four."', 'Avery: "Read chapter four."'),
        (
            "Avery: \u2018Read chapter four.\u2019",
            "Avery: \u2018Read chapter four.\u2019",
        ),
        ('[S:a]: said "Read chapter four."', 'Avery: said "Read chapter four."'),
        ("[S:a]: 'Read chapter four.'", "Avery: 'Read chapter four.'"),
        ("[S:a]: > Read chapter four.", "Avery: > Read chapter four."),
        ("[S:a]: Review Avery's notes.", "Review Avery's notes."),
        ("[S:missing]: The exam is Friday.", "The exam is Friday."),
        ("Unknown: The exam is Friday.", "Unknown: The exam is Friday."),
    ],
)
def test_content_first_strips_only_known_separable_labels(text, expected):
    source = {"overview": text, "key_points": [{"id": "p", "text": text, "t": 2}]}
    original = deepcopy(source)
    display = _substitute_names(
        source,
        {"a": "Avery", "b": "Blake"},
        lambda identity: identity,
        include_attribution=True,
        content_first=True,
    )
    assert display["overview"] == expected
    assert display["key_points"] == [{"id": "p", "text": expected, "t": 2}]
    strings = _substitute_names(
        {"key_points": [text]},
        {"a": "Avery", "b": "Blake"},
        lambda identity: identity,
        content_first=True,
    )
    assert strings["key_points"] == [expected]
    assert source == original


def test_plain_full_name_subject_is_kept_without_rewriting_stored_text():
    source = {"key_points": [{"text": "Avery Johnson teaches SQL."}]}
    original = deepcopy(source)
    display = _substitute_names(
        source, {"a": "Avery Johnson"}, lambda identity: identity, content_first=True
    )
    assert display == original
    assert source == original


def test_content_first_preserves_ambiguous_labels_and_other_section_owners():
    names = {"a": "Avery", "b": "Avery"}
    source = {
        "key_points": [
            {"text": "Avery: Review notes.", "attribution": {"label": "old"}}
        ],
        "overview": "Avery: Review notes.",
        "action_items": [{"text": "[S:a]: Submit homework."}],
        "decisions": [{"text": "[S:a]: Friday agreed."}],
        "open_questions": [{"text": "[S:a]: Which chapter?"}],
    }
    legacy = _substitute_names(
        source, names, lambda identity: identity, include_attribution=True
    )
    display = _substitute_names(
        source,
        names,
        lambda identity: identity,
        include_attribution=True,
        content_first=True,
    )
    assert display["overview"] == "Avery: Review notes."
    assert display["key_points"] == [{"text": "Avery: Review notes."}]
    for section in ("action_items", "decisions", "open_questions"):
        assert display[section] == legacy[section]
        assert display[section][0]["attribution"]["speaker_ids"] == ["a"]
    assert "attribution" in source["key_points"][0]


def test_content_first_alias_rename_and_rebase_preserve_canonical_source():
    def canonical(identity):
        return "a" if identity == "old" else identity

    text = LiveSummaryAnnotationMixin._attribute_names(
        "A key distinction.", ["a"], AVERY
    )
    source = {
        "overview": text,
        "key_points": [
            {
                "id": "p",
                "text": "[S:old]: A key distinction.",
                "source_links": ["entry-1"],
            },
            {"id": "q", "text": "[S:old]'s notes are due."},
        ],
    }
    before = json.dumps(source, sort_keys=True)
    for name in ("Avery", "Renamed"):
        display = _substitute_names(
            source,
            {"a": name},
            canonical,
            include_attribution=True,
            content_first=True,
        )
        assert display["overview"] == "A key distinction."
        assert display["key_points"][0] == {
            "id": "p",
            "text": "A key distinction.",
            "source_links": ["entry-1"],
        }
        assert display["key_points"][1]["text"] == f"{name}'s notes are due."
    assert json.dumps(source, sort_keys=True) == before


def test_live_summary_tailing_updates_meeting_type_for_prompt(tmp_path: Path) -> None:
    directory = make_session(tmp_path)
    append_event(directory, {"type": "session_start", "meeting_type": "general"})
    summary = json.dumps(batch("first"))
    child = FakeChild([summary, summary, summary])
    scheduler, _ = scheduler_for(child, refresh_interval=0.1)
    events: list = []
    start(scheduler, directory, events)
    try:
        append_event(directory, transcript_event(words(75)))
        wait_for(lambda: events)
        assert scheduler._meeting_type == "general"
        assert len(child.prompts) == 1
        system_prompt_0, _ = child.prompts[0]
        assert "Meeting type summary priorities:" not in system_prompt_0

        # Append meeting_type event
        append_event(
            directory,
            {
                "type": "meeting_type",
                "meeting_type": "class",
                "elapsed": 12,
                "timestamp": "2026-10-27T19:00:00",
            },
        )
        append_event(directory, transcript_event(words(75)))
        wait_for(lambda: len(events) >= 2)
        assert scheduler._meeting_type == "class"
        assert len(child.prompts) >= 2
        system_prompt_1, _ = child.prompts[1]
        assert "Meeting type summary priorities:" in system_prompt_1
        assert "tests, exams, quizzes" in system_prompt_1
    finally:
        scheduler.end()
