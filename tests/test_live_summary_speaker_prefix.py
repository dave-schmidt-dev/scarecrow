"""Synthetic regressions for leading speaker labels in live summary items."""

import json
import unicodedata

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


ROSTER_NAMES = {"ls:7": "Dave", "ls:8": "Riley", "ls:w": "Will", "ls:m": "Mark"}


def _pass_a_action(item):
    payload = {
        "overview_add": "",
        "key_points": [],
        "decisions": [],
        "action_items": [item],
        "open_questions": [],
    }
    parsed = parse_output(
        json.dumps(payload),
        speaker_ids=set(ROSTER_NAMES),
        speaker_names=ROSTER_NAMES,
    )
    assert parsed is not None
    [text] = parsed["action_items"]
    return text


@pytest.mark.parametrize("item", ["Dave [S:ls:7] to rescind the offer"])
def test_attributed_leading_bare_name_becomes_marker_without_doubling(item):
    stored = _pass_a_action(item)
    assert stored == "[S:ls:7]: to rescind the offer"
    assert _pass_a_action(stored) == stored
    display = _substitute_names(
        {"action_items": [{"text": stored}]}, ROSTER_NAMES, lambda sid: sid
    )
    [rendered] = display["action_items"]
    assert "Dave Dave" not in rendered["text"]
    assert rendered["text"] == "Dave: to rescind the offer"


@pytest.mark.parametrize(
    "item",
    [
        "Will will ship Friday",
        "Mark mark the dates",
        "Dave to rescind the offer",
        "Dave Johnson joins Friday",
        # A repeated bare name cannot be told from a real name or a question.
        "Dave Dave to rescind the offer",
        "Dave Dave: to rescind the offer",
        "Will Will Smith attend?",
        "Dave Dave Jr. will send it",
        "Will Will attend?",
    ],
)
def test_attributed_single_bare_name_and_ordinary_words_stay_text(item):
    assert _pass_a_action(item) == item


def test_later_marker_after_its_own_name_is_named_once():
    stored = _pass_a_action("[S:ls:8] asked Dave [S:ls:7] to rescind the offer")
    assert stored == "[S:ls:8]: asked Dave to rescind the offer"


def test_render_collapses_marker_after_identical_name_only():
    sections = {
        "action_items": [
            "Dave [S:ls:7] to rescind the offer",
            "Riley [S:ls:7] to review",
        ]
    }
    display = _substitute_names(sections, ROSTER_NAMES, lambda sid: sid)
    assert display["action_items"] == [
        "Dave to rescind the offer",
        "Riley Dave to review",
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("[S:ls:mic]: Budget is due Friday", "Budget is due Friday"),
        ("[S:ls:mic] to send the draft", "to send the draft"),
        ("Review [S:ls:mic] notes", "Review notes"),
        ("Sent by [S:ls:mic].", "Sent by."),
        ("Ask [S:ls:mic], then proceed", "Ask, then proceed"),
        ("[S:ls:mic], [S:ls:7]: Budget agreed", "Dave: Budget agreed"),
        ("[S:ls:7], [S:ls:mic]: Budget agreed", "Dave: Budget agreed"),
    ],
)
def test_unnamed_marker_is_dropped_never_shown_raw(text, expected):
    display = _substitute_names(
        {"key_points": [text], "overview": text}, ROSTER_NAMES, lambda sid: sid
    )
    assert display["key_points"] == [expected]
    assert display["overview"] == expected
    assert "[S:" not in json.dumps(display)


def test_pre_roster_source_marker_resolves_to_single_homed_member(tmp_path):
    from scarecrow.live_speaker_labels import append_op
    from tests._live_summary_scheduler_rig import (
        FakeChild,
        append_event,
        make_session,
        scheduler_for,
        sidecar,
        transcript_event,
        wait_for,
    )
    from tests.test_live_summary import words

    directory = make_session(tmp_path)
    append_event(directory, transcript_event(words(6), "mic"))
    append_event(directory, transcript_event(words(6), "sys"))
    entries = [("line_0", "mic"), ("line_1", "sys")]
    append_op(
        directory,
        {
            "op": "roster",
            "members": [
                {"id": "ls:7", "name": "Dave", "home": "mic"},
                {"id": "ls:8", "name": "Riley", "home": "sys"},
            ],
        },
        entries=entries,
    )
    scheduler, _ = scheduler_for(FakeChild(), refresh_interval=3600)
    scheduler.begin(directory)
    sections = {
        "overview": "",
        "key_points": ["[S:ls:mic]: Budget is due Friday"],
        "decisions": ["[S:ls:sys]: Ship Monday"],
        "action_items": ["[S:ls:mic] to send the draft"],
        "open_questions": [],
    }
    try:
        wait_for(lambda: len(scheduler._entries) == 2)
        _, canonical = scheduler._name_index()
        assert canonical("ls:mic") == "ls:7"
        assert canonical("ls:sys") == "ls:8"
        scheduler._publish(sections, sections, "ok")
        display = sidecar(directory)["sections"]
        # Key points publish content-first, so the resolved label is hidden.
        assert display["key_points"] == ["Budget is due Friday"]
        assert display["decisions"] == ["Riley: Ship Monday"]
        assert display["action_items"] == ["Dave to send the draft"]
        assert "[S:" not in json.dumps(display)
    finally:
        scheduler.end()


def test_source_marker_stays_unmapped_when_two_members_share_its_home(tmp_path):
    from scarecrow.live_speaker_labels import append_op
    from tests._live_summary_scheduler_rig import (
        FakeChild,
        append_event,
        make_session,
        scheduler_for,
        transcript_event,
        wait_for,
    )
    from tests.test_live_summary import words

    directory = make_session(tmp_path)
    append_event(directory, transcript_event(words(6), "mic"))
    entries = [("line_0", "mic")]
    append_op(
        directory,
        {
            "op": "roster",
            "members": [
                {"id": "ls:7", "name": "Dave", "home": "mic"},
                {"id": "ls:9", "name": "Sam", "home": "mic"},
            ],
        },
        entries=entries,
    )
    scheduler, _ = scheduler_for(FakeChild(), refresh_interval=3600)
    scheduler.begin(directory)
    try:
        wait_for(lambda: len(scheduler._entries) == 1)
        names, canonical = scheduler._name_index()
        assert canonical("ls:mic") == "ls:mic"
        rendered = _substitute_names(
            {"key_points": ["[S:ls:mic]: Budget is due Friday"]}, names, canonical
        )
        assert rendered["key_points"] == ["Budget is due Friday"]
    finally:
        scheduler.end()


NAMED_FIXTURE = {
    **ROSTER_NAMES,
    "ls:f": "Jos\u00e9",
    "ls:mj": "Mary Jane",
    "ls:j": "Jane",
}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Collapse only by identity: the exact name (NFC) or the same marker.
        ("Dave [S:ls:7] to review", "Dave to review"),
        ("Jose\u0301 [S:ls:f] to review", "Jos\u00e9 to review"),
        ("Riley [S:ls:7] [S:ls:7] to review", "Riley Dave to review"),
        ("[S:ls:8]: [S:ls:7] [S:ls:7] to review", "Riley: Dave to review"),
        ("Ask [S:ls:7][S:ls:7] to review", "Ask Dave to review"),
        # Never by case-folded or suffix text.
        ("dave [S:ls:7] to review", "dave Dave to review"),
        ("How will [S:ls:w] send the draft?", "How will Will send the draft?"),
        ("Ask [S:ls:mj] [S:ls:j] to review", "Ask Mary Jane Jane to review"),
    ],
)
def test_render_collapse_is_by_identity_only(text, expected):
    display = _substitute_names(
        {"action_items": [{"text": text}]},
        NAMED_FIXTURE,
        lambda sid: sid,
        include_attribution=True,
    )
    [rendered] = display["action_items"]
    assert unicodedata.normalize("NFC", rendered["text"]) == expected
    assert "[S:" not in json.dumps(display)


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        ("[S:ls:8]: [S:ls:7] [S:ls:7] to review", "[S:ls:8]: Dave to review"),
        ("[S:ls:8]: Ask [S:ls:7][S:ls:7] to review", "[S:ls:8]: Ask Dave to review"),
        ("[S:ls:8]: How will [S:ls:w] send it?", "[S:ls:8]: How will Will send it?"),
    ],
)
def test_pass_a_later_markers_collapse_by_identity_only(item, expected):
    assert _pass_a_action(item) == expected


def test_pass_a_unmapped_marker_in_leading_list_leaves_no_stray_comma():
    stored = _pass_a_action("[S:ls:8], [S:x]: Budget agreed")
    assert stored == "[S:ls:8]: Budget agreed"
    display = _substitute_names({"decisions": [stored]}, ROSTER_NAMES, lambda sid: sid)
    assert display["decisions"] == ["Riley: Budget agreed"]
    assert _pass_a_action("[S:x], [S:ls:8]: Budget agreed") == stored


def test_note_item_body_marker_never_published_raw():
    display = _substitute_names(
        {"action_items": [{"text": "[S:ls:8]: Ask [S:x] to review"}]},
        ROSTER_NAMES,
        lambda sid: sid,
        include_attribution=True,
    )
    [item] = display["action_items"]
    assert item["text"] == "Riley: Ask to review"
    assert item["attribution"]["body"] == "Ask to review"
    named = _substitute_names(
        {"action_items": [{"text": "[S:ls:8]: Ask [S:ls:7] to review"}]},
        ROSTER_NAMES,
        lambda sid: sid,
        include_attribution=True,
    )
    assert named["action_items"][0]["text"] == "Riley: Ask Dave to review"
    assert "[S:" not in json.dumps(named)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Chris, [S:x] said", "Chris, said"),
        ("The budget, [S:x] said, was final.", "The budget, said, was final."),
        ("[S:x], [S:y]: Budget agreed", "Budget agreed"),
    ],
)
def test_unnamed_marker_keeps_surrounding_commas_outside_marker_lists(text, expected):
    display = _substitute_names({"key_points": [text]}, ROSTER_NAMES, lambda s: s)
    assert display["key_points"] == [expected]


def test_configured_mic_owner_keeps_own_marker_under_mic_roster(tmp_path):
    from scarecrow.live_source_entries import current_source_entries
    from scarecrow.live_speaker_labels import append_op, read_ops, speaker_entries
    from scarecrow.live_speaker_roster import roster_op_from_names
    from scarecrow.live_summary_sections import speaker_name_map
    from scarecrow.session import Session
    from tests._live_summary_scheduler_rig import FakeChild, scheduler_for, wait_for

    session = Session(
        base_dir=tmp_path, name="meeting", mic_speaker_default_identity="Dave"
    )
    scheduler = None
    try:
        for index, source in enumerate(("mic", "mic", "sys")):
            assert session.append_event(
                {
                    "type": "transcript",
                    "source": source,
                    "elapsed": float(index + 1),
                    "text": "one two three four five six",
                }
            )
        entries = current_source_entries(session.session_dir)
        # Pin a line to the configured Mic owner, then add a roster whose only
        # Mic member is someone else.
        append_op(
            session.session_dir,
            {
                "op": "assign",
                "entry_id": entries[0].entry_id,
                "speaker_id": "ls:mic",
                "scope": "turn",
            },
            entries=speaker_entries(entries),
        )
        ops, _ = read_ops(session.session_dir)
        append_op(
            session.session_dir,
            roster_op_from_names([("Riley", "mic"), ("Sam", "sys")], ops),
            entries=speaker_entries(entries),
        )
        scheduler, _ = scheduler_for(FakeChild(), refresh_interval=3600)
        scheduler.begin(session.session_dir)
        wait_for(lambda: len(scheduler._entries) == 3)
        names, canonical = scheduler._name_index()
        assert names["ls:mic"] == "Dave"
        assert canonical("ls:mic") == "ls:mic"
        prompt_names = speaker_name_map(names, canonical)
        assert prompt_names["ls:mic"] == "Dave"
        assert prompt_names[canonical("ls:sys")] == "Sam"
        riley = next(sid for sid, name in names.items() if name == "Riley")
        assert prompt_names[riley] == "Riley"
        rendered = _substitute_names(
            {"action_items": ["[S:ls:mic] to send the draft"]}, names, canonical
        )
        assert rendered["action_items"] == ["Dave to send the draft"]
    finally:
        if scheduler is not None:
            scheduler.end()
        session.finalize()
