"""Live-summary note overlays must not echo points already shown.

Owner report 2026-12-21: adding people to Participants repeated summary points,
because the roster (a SPEAKERS annotation) got a note pass that echoed the
summary it was shown.
"""

from scarecrow.live_summary_annotations import compose
from tests._live_summary_scheduler_rig import note_event
from tests.test_live_summary import FakeChild
from tests.test_live_summary_activity import bound


def test_compose_drops_note_items_that_echo_shown_points():
    """A note's pass B output can echo the summary it was shown (2026-12-21)."""
    stored = {
        "overview": "",
        "key_points": [
            {"text": "Final edits are due today.", "t": 0.0, "id": "a"},
            {"text": "[S:ls:3]: Vendor replies are slow.", "t": 45.0, "id": "b"},
        ],
        "decisions": [],
        "action_items": [],
        "open_questions": [{"text": "Why is the case late?", "t": 0.0, "id": "q"}],
    }
    note = {
        "n": {
            "sections": {
                "key_points": [
                    {"text": "final edits are due today", "t": 29.0, "id": "n1"},
                    {"text": "Vendor replies are slow.", "t": 29.0, "id": "n2"},
                    {
                        "text": "[S:ls:4]: Vendor replies are slow.",
                        "t": 29.0,
                        "id": "n3",
                    },
                    {"text": "The audit starts Monday.", "t": 29.0, "id": "n4"},
                ],
                "open_questions": [
                    {"text": "Why is the case late?", "t": 29.0, "id": "n5"}
                ],
            }
        },
        "m": {
            "sections": {
                "key_points": [{"text": "The audit starts Monday.", "t": 40.0}]
            }
        },
    }
    shown = compose(stored, note)
    assert [item["id"] for item in shown["key_points"]] == ["a", "b", "n3", "n4"]
    assert [item["id"] for item in shown["open_questions"]] == ["q"]


def test_participants_and_name_never_get_a_note_pass(tmp_path):
    """The Participants roster is a SPEAKERS note; summarizing it as a note
    echoed shown points (2026-12-21). Only notes and tasks get the pass."""
    scheduler, _, _, _, _ = bound(tmp_path, FakeChild())
    scheduler._annotation_events = [
        note_event('sys:"Justin","Rachel"', "roster", "SPEAKERS"),
        note_event("Weekly sync", "title", "NAME"),
        note_event("Interview between AP and Sam.", "ctx", "CONTEXT"),
        note_event("Send the follow-up.", "task", "TASK"),
        note_event("Budget looks tight.", "note", "NOTE"),
    ]
    scheduler._sync_annotations()
    assert sorted(scheduler._overlays) == ["note", "task"]
