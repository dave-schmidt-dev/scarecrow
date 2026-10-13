"""Deterministic name-spelling reconciliation of review tasks (synthetic data)."""

from __future__ import annotations

import json

from scarecrow.entity_reconcile import Reconciliation, reconcile_task_names

# "Alderwood" x6 and "Aldermoor" x2, every occurrence mid-sentence.
_DOMINANT_BODY = (
    "## Summary\n\n"
    "The team reviewed the Alderwood migration and the Alderwood budget.\n"
    "- Costs for Alderwood rose after the Alderwood vendor change.\n"
    "- Finance asked whether Alderwood and the Aldermoor office share a lease.\n"
    "- Legal will compare the Alderwood terms with the Aldermoor draft.\n"
)

# "Alderwood" x3 and "Aldermoor" x3: neither spelling dominates.
_TIED_BODY = (
    "The crew visited the Alderwood site and the Aldermoor site.\n"
    "Pricing for Alderwood matched pricing for Aldermoor.\n"
    "Both the Alderwood lead and the Aldermoor lead attended.\n"
)


def test_dominant_body_spelling_rewrites_task_variant_only() -> None:
    body = _DOMINANT_BODY
    tasks = ["Send the Aldermoor rollout plan to finance"]

    result = reconcile_task_names(tasks, body=body)

    assert result.tasks == ["Send the Alderwood rollout plan to finance"]
    assert result.substitutions == [
        {"from": "Aldermoor", "to": "Alderwood", "source": "body"}
    ]
    assert body == _DOMINANT_BODY
    assert body.count("Aldermoor") == 2
    assert not hasattr(result, "body")
    assert json.loads(json.dumps(result.substitutions)) == result.substitutions


def test_repeated_variant_is_listed_once_and_keeps_possessive() -> None:
    tasks = [
        "Confirm Aldermoor's lease dates with legal",
        "Share the Aldermoor budget and the Aldermoor terms",
    ]

    result = reconcile_task_names(tasks, body=_DOMINANT_BODY)

    assert result.tasks == [
        "Confirm Alderwood's lease dates with legal",
        "Share the Alderwood budget and the Alderwood terms",
    ]
    assert result.substitutions == [
        {"from": "Aldermoor", "to": "Alderwood", "source": "body"}
    ]


def test_count_tie_returns_no_substitution() -> None:
    tasks = ["Send the Aldermoor rollout plan to finance", "Book the Aldermore venue"]

    result = reconcile_task_names(tasks, body=_TIED_BODY)

    assert result.tasks == tasks
    assert result.substitutions == []


def test_equidistant_sources_tie_returns_no_substitution() -> None:
    roster = ["Jonas Alderwood", "Mira Aldermoor"]
    tasks = ["Email Alderwoor about badge access"]

    result = reconcile_task_names(tasks, roster=roster)

    assert result.tasks == tasks
    assert result.substitutions == []


def test_unknown_token_returns_no_substitution() -> None:
    tasks = ["Ask Zephyrine about the Brightwater invoice"]

    result = reconcile_task_names(
        tasks, roster=["Priya Raman"], notes=["Kickoff with Priya"], body=_DOMINANT_BODY
    )

    assert result.tasks == tasks
    assert result.substitutions == []


def test_empty_source_set_returns_no_substitution() -> None:
    tasks = ["Send the Aldermoor rollout plan to finance"]

    assert reconcile_task_names(tasks) == Reconciliation(tasks=tasks)
    result = reconcile_task_names(tasks, roster=[], notes=[], body="")
    assert result.tasks == tasks
    assert result.substitutions == []


def test_single_body_mention_is_not_enough_evidence() -> None:
    body = "The team reviewed the Alderwood migration.\n"
    tasks = ["Send the Aldermoor rollout plan to finance"]

    result = reconcile_task_names(tasks, body=body)

    assert result.tasks == tasks
    assert result.substitutions == []


def test_roster_spelling_wins_over_a_repeated_body_variant() -> None:
    body = (
        "We met Jonathon early. Intake belongs to Jonathon now.\n"
        "Later the group thanked Jonathon.\n"
    )
    tasks = ["Ask Jonathon for the intake list"]

    result = reconcile_task_names(
        tasks, roster=[None, "", "Jonathan Whitaker"], body=body
    )

    assert result.tasks == ["Ask Jonathan for the intake list"]
    assert result.substitutions == [
        {"from": "Jonathon", "to": "Jonathan", "source": "roster"}
    ]


def test_speakers_note_spelling_matches_a_shared_stem() -> None:
    tasks = ["Ping Kowalchuk about badge access"]

    result = reconcile_task_names(tasks, notes=["mic:Dave sys:Kowalczyk"])

    assert result.tasks == ["Ping Kowalczyk about badge access"]
    assert result.substitutions == [
        {"from": "Kowalchuk", "to": "Kowalczyk", "source": "notes"}
    ]


def test_title_abbreviation_does_not_hide_a_note_name() -> None:
    tasks = ["Book time with Okonkow next week"]

    result = reconcile_task_names(tasks, notes=['sys:"Dr. Okonkwo",Jane'])

    assert result.tasks == ["Book time with Okonkwo next week"]
    assert result.substitutions == [
        {"from": "Okonkow", "to": "Okonkwo", "source": "notes"}
    ]


def test_short_common_words_never_become_roster_names() -> None:
    tasks = ["Make sure the Date field is set", "Ask Mike to Make the call"]

    result = reconcile_task_names(tasks, roster=["Mike Ferris", "Dave Ortiz"])

    assert result.tasks == tasks
    assert result.substitutions == []


def test_inflections_of_one_word_are_not_spelling_variants() -> None:
    body = (
        "Everyone saw the Scheduled Review slip.\n"
        "Next week the Scheduled Review moves again.\n"
    )
    tasks = [
        "Confirm the Schedule with ops",
        "Share the Reviews with ops",
        "Move the Sheduled Review",
    ]

    result = reconcile_task_names(tasks, body=body)

    assert result.tasks == [*tasks[:2], "Move the Scheduled Review"]
    assert result.substitutions == [
        {"from": "Sheduled", "to": "Scheduled", "source": "body"}
    ]


def test_word_seen_in_lowercase_is_not_a_glossary_term() -> None:
    body = (
        "The Planning group met. Then the Planning budget closed.\n"
        "Afterwards the Planning lead left; planning resumes Monday.\n"
    )
    tasks = ["Update the Plannign tracker"]

    result = reconcile_task_names(tasks, body=body)

    assert result.tasks == tasks
    assert result.substitutions == []
    control = reconcile_task_names(tasks, body=body.replace("; planning", "."))
    assert control.tasks == ["Update the Planning tracker"]


def test_sentence_initial_task_word_is_left_alone() -> None:
    tasks = ["Aldermoor needs a new lease. Ask about Aldermoor rates."]

    result = reconcile_task_names(tasks, body=_DOMINANT_BODY)

    assert result.tasks == ["Aldermoor needs a new lease. Ask about Alderwood rates."]
    assert result.substitutions == [
        {"from": "Aldermoor", "to": "Alderwood", "source": "body"}
    ]


def test_input_sequences_are_not_modified() -> None:
    tasks = ["Send the Aldermoor rollout plan to finance"]
    roster = ["Priya Raman"]
    notes = ["Kickoff with Priya"]

    result = reconcile_task_names(
        tasks, roster=roster, notes=notes, body=_DOMINANT_BODY
    )

    assert tasks == ["Send the Aldermoor rollout plan to finance"]
    assert roster == ["Priya Raman"]
    assert notes == ["Kickoff with Priya"]
    assert result.tasks is not tasks
