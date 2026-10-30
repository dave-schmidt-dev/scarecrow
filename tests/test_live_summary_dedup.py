"""Tests for deterministic, conservative live summary point deduplication.

Covers:
- Exact duplicates across the whole section
- Known near-duplicate patterns (stopword variations, phrasing)
- Within-batch duplicate and near-duplicate suppression
- Protection for changed numbers, negation, owners, entities, quotes, new facts
- Bounded to 20 recent points for near-duplicates
- Section isolation
- Stable timestamps and preserved item identities (no text merging under old IDs)
- Legacy row ID assignment before filtering
- Rebase publication deduplication, reconnect, and replay ID retention
"""

from __future__ import annotations

import json
from pathlib import Path

from scarecrow.live_summary_dedup import (
    deduplicate_section_items,
    is_duplicate_point,
    is_exact_duplicate,
    is_near_duplicate,
    item_ids,
)
from scarecrow.live_summary_sections import (
    _LIST_KEYS,
    _Line,
    append_new_items,
)
from tests.test_live_summary import FakeChild, sections
from tests.test_live_summary_activity import bound


def test_exact_duplicate_across_whole_section() -> None:
    # Exact duplicate matches anywhere in the section, beyond 20 items.
    prior = [
        {"id": f"item-{i}", "text": f"Distinct point number {i}", "t": float(i)}
        for i in range(25)
    ]
    prior.insert(0, {"id": "target", "text": "Deploy the service on Friday.", "t": 0.0})

    # Exact match with sentence-initial casing, whitespace and a final period.
    candidate = "  deploy the service on Friday.  "
    assert is_duplicate_point(candidate, prior)
    assert is_exact_duplicate(candidate, prior[0]["text"])


def test_near_duplicate_pattern_emits_once() -> None:
    # The known near-duplicate pattern
    # (stopword variations, articles, grammatical filler)
    state, added = append_new_items(
        None,
        {"key_points": ["The team agreed to launch the beta next Tuesday."]},
        10.0,
    )
    assert len(state["key_points"]) == 1
    assert len(added["key_points"]) == 1

    # Candidate with omitted article "the"
    state, added = append_new_items(
        state,
        {"key_points": ["Team agreed to launch beta next Tuesday."]},
        20.0,
    )
    assert len(state["key_points"]) == 1
    assert len(added["key_points"]) == 0
    # Original text and earliest timestamp are retained
    assert (
        state["key_points"][0]["text"]
        == "The team agreed to launch the beta next Tuesday."
    )
    assert state["key_points"][0]["t"] == 10.0


def test_within_batch_duplicates_and_near_duplicates() -> None:
    batch_input = {
        "key_points": [
            "Budget is capped at $40,000 for Q3.",
            "budget is capped at $40,000 for Q3.",  # exact duplicate
            "The budget is capped at $40,000 for Q3.",  # omitted article
        ]
    }
    state, added = append_new_items(None, batch_input, 15.0)
    assert len(state["key_points"]) == 1
    assert len(added["key_points"]) == 1
    assert state["key_points"][0]["text"] == "Budget is capped at $40,000 for Q3."
    assert state["key_points"][0]["t"] == 15.0


def test_changed_numbers_remain_separate() -> None:
    cases = [
        ("Budget is $40k.", "Budget is $50k."),
        ("Budget is $40k.", "Budget is $40K."),
        ("Release version 2.0.", "Release version 2.1."),
        ("Allow two retries on timeout.", "Allow three retries on timeout."),
        ("Meeting starts at 1st floor.", "Meeting starts at 2nd floor."),
    ]
    for text_a, text_b in cases:
        assert not is_near_duplicate(text_b, text_a), (
            f"Expected {text_b} to differ from {text_a}"
        )
        state, _added = append_new_items(None, {"key_points": [text_a, text_b]}, 10.0)
        assert len(state["key_points"]) == 2, f"Failed for {text_a} vs {text_b}"


def test_changed_meaning_words_signs_units_and_unicode_remain_separate() -> None:
    cases = [
        ("Deploy after review.", "Deploy before review."),
        ("We will deploy Friday.", "We might deploy Friday."),
        ("All accounts are ready.", "Some accounts are ready."),
        ("We approved the change.", "They approved the change."),
        ("A approved the release.", "Approved the release."),
        ("B approved the release.", "A approved the release."),
        ("Compare A to B.", "Compare to B."),
        ("The Who performed Friday.", "Who performed Friday."),
        ("Move the load by +5 kg.", "Move the load by -5 kg."),
        ("Raise the limit to 5 kg.", "Raise the limit to 5 lb."),
        ("A résumé is required.", "A resume is required."),
        ("A café is open.", "A cafe is open."),
    ]
    for text_a, text_b in cases:
        assert not is_near_duplicate(text_b, text_a), (
            f"Merged {text_a!r} and {text_b!r}"
        )
        assert not is_duplicate_point(text_b, [text_a])


def test_changed_negation_remains_separate() -> None:
    cases = [
        ("We will deploy on Friday.", "We will not deploy on Friday."),
        ("Migration completed without errors.", "Migration completed with errors."),
        ("Alice can attend the sync.", "Alice cannot attend the sync."),
    ]
    for text_a, text_b in cases:
        assert not is_near_duplicate(text_b, text_a)
        state, _ = append_new_items(None, {"decisions": [text_a, text_b]}, 12.0)
        assert len(state["decisions"]) == 2


def test_changed_owners_and_people_remain_separate() -> None:
    # Speaker marker differences
    marked_a = "[S:ls:mic]: Finalize the architecture draft."
    marked_b = "[S:ls:sys]: Finalize the architecture draft."
    assert not is_near_duplicate(marked_b, marked_a)
    assert not is_exact_duplicate(marked_b, marked_a)

    state, _ = append_new_items(None, {"action_items": [marked_a, marked_b]}, 5.0)
    assert len(state["action_items"]) == 2

    # Different people in text
    person_a = "Alice will lead the client presentation."
    person_b = "Bob will lead the client presentation."
    assert not is_near_duplicate(person_b, person_a)
    state, _ = append_new_items(None, {"action_items": [person_a, person_b]}, 5.0)
    assert len(state["action_items"]) == 2


def test_new_facts_and_quoted_distinctions_remain_separate() -> None:
    # New facts added in candidate
    base_point = "Deploy to staging environment."
    extended_point = "Deploy to staging environment and execute migration."
    assert not is_near_duplicate(extended_point, base_point)

    state, _ = append_new_items(None, {"key_points": [base_point, extended_point]}, 8.0)
    assert len(state["key_points"]) == 2

    # Quoted distinctions
    quote_a = 'Use the "fast" engine.'
    quote_b = 'Use the "accurate" engine.'
    assert not is_near_duplicate(quote_b, quote_a)
    state, _ = append_new_items(None, {"decisions": [quote_a, quote_b]}, 8.0)
    assert len(state["decisions"]) == 2

    quoted_article_a = 'Say "the plan" aloud.'
    quoted_article_b = 'Say "plan" aloud.'
    assert not is_near_duplicate(quoted_article_b, quoted_article_a)

    quoted_differences = [
        ('Use "A  B" as the key.', 'Use "A B" as the key.'),
        ('Use "Fast" engine.', 'Use "fast" engine.'),
        ('Use "fast!" engine.', 'Use "fast?" engine.'),
    ]
    for text_a, text_b in quoted_differences:
        assert not is_exact_duplicate(text_a, text_b)
        assert not is_near_duplicate(text_a, text_b)
        assert not is_duplicate_point(text_b, [text_a])

    contraction = "We can't deploy Friday."
    assert is_exact_duplicate(contraction, contraction)
    assert is_near_duplicate(contraction, "We can't deploy Friday")
    assert not is_duplicate_point("We can't deploy Friday.", ["We can deploy Friday."])

    for unmatched in ('Use "A B as the key.', "Use A B'."):
        assert not is_exact_duplicate(unmatched, unmatched)
        assert not is_near_duplicate(unmatched, unmatched)
        assert not is_duplicate_point(unmatched, [unmatched])


def test_section_isolation() -> None:
    text = "Confirm the release schedule."
    state, _ = append_new_items(None, {"key_points": [text]}, 1.0)
    state, _ = append_new_items(state, {"decisions": [text]}, 2.0)
    state, _ = append_new_items(state, {"action_items": [text]}, 3.0)
    state, _ = append_new_items(state, {"open_questions": [text]}, 4.0)

    for section in _LIST_KEYS:
        assert len(state[section]) == 1
        assert state[section][0]["text"] == text


def test_near_duplicate_bounded_to_20_recent_points() -> None:
    # Point 0 is older than the last 20 points
    prior = [
        {
            "id": "p0",
            "text": "The team agreed to launch the beta next Tuesday.",
            "t": 0.0,
        }
    ]
    # Add 20 intervening distinct points
    for i in range(1, 21):
        prior.append(
            {"id": f"p{i}", "text": f"Unrelated discussion point {i}.", "t": float(i)}
        )

    assert len(prior) == 21
    # Candidate is a near-duplicate of p0, but NOT an exact duplicate
    candidate = "Team agreed to launch beta next Tuesday."
    # Because p0 is beyond the 20 most recent items, check does not drop it
    assert not is_duplicate_point(candidate, prior)

    # However, an EXACT duplicate of p0 is still dropped across the whole section
    exact_candidate = "The team agreed to launch the beta next Tuesday."
    assert is_duplicate_point(exact_candidate, prior)


def test_legacy_rows_assigned_ids_before_filtering() -> None:
    # State containing legacy rows lacking an "id" field
    legacy_state = {
        "overview": "",
        "key_points": [
            {"text": "First legacy point", "t": 1.0},
            {"text": "Second legacy point", "t": 2.0},
        ],
        "decisions": [],
        "action_items": [],
        "open_questions": [],
    }
    state, _ = append_new_items(
        legacy_state,
        {"key_points": ["First legacy point", "Third point"]},
        5.0,
    )
    # The duplicate "First legacy point" was dropped
    assert len(state["key_points"]) == 3
    # The retained legacy rows retain their assigned IDs deterministically
    expected_first_id = item_ids(legacy_state, "transcript")["key_points"][0]["id"]
    expected_second_id = item_ids(legacy_state, "transcript")["key_points"][1]["id"]
    assert state["key_points"][0]["id"] == expected_first_id
    assert state["key_points"][1]["id"] == expected_second_id


def test_context_rebase_deduplicates_without_changing_post_stop_bytes(
    tmp_path: Path,
) -> None:
    # Context rebasing may replace only its live sidecar, never post-stop output.
    summary_path = tmp_path / "summary.md"
    summary_path.write_bytes(b"## Summary\nFrozen post-stop summary.\n")
    bundle = tmp_path / "summary_versions" / "selected"
    bundle.mkdir(parents=True)
    citations_path = bundle / "citations.json"
    citation_status_path = bundle / "citation_status.json"
    citations_path.write_bytes(b'{"items":[],"frozen":true}\n')
    citation_status_path.write_bytes(b'{"status":"cited","frozen":true}\n')
    post_stop_bytes = {
        path: path.read_bytes()
        for path in (summary_path, citations_path, citation_status_path)
    }

    # Rewriting a later item to match an earlier point keeps the earlier row.
    p1 = {"id": "point-1", "text": "AP opened the session.", "t": 10.0}
    p2 = {"id": "point-2", "text": "Previous point about introduction.", "t": 20.0}
    prior = sections("Old overview")
    prior["key_points"] = [p1, p2]

    # Rebase rewrites point-2 to near-duplicate point-1
    rebase_payload = {
        "overview": "Overview of meeting.",
        "overview_speaker_ids": [],
        "rewrites": [
            {
                "id": "point-2",
                "section": "key_points",
                "text": "AP opened session.",  # near-duplicate of point-1
                "speaker_ids": [],
            }
        ],
    }

    child = FakeChild([json.dumps(rebase_payload, ensure_ascii=False)])
    scheduler, _, _, _, _ = bound(tmp_path, child)
    scheduler._session_dir = tmp_path
    scheduler._stored_state = prior
    scheduler._all_lines = [
        _Line("line-1", "mic", "AP opens interview.", 1.0),
        _Line("line-2", "sys", "Matt responds.", 2.0),
    ]
    scheduler._entries = [("line-1", "mic"), ("line-2", "sys")]
    scheduler._included_entries = {"line-1", "line-2"}
    scheduler._annotation_events = [
        {"type": "note", "tag": "CONTEXT", "text": "Context note.", "elapsed": 0.0}
    ]

    scheduler._update_display(scheduler._generation)

    stored = scheduler._stored_state
    # Point-2 was dropped as a near-duplicate rewrite of Point-1
    assert len(stored["key_points"]) == 1
    assert stored["key_points"][0]["id"] == "point-1"
    assert stored["key_points"][0]["t"] == 10.0
    assert stored["key_points"][0]["text"] == "AP opened the session."
    persisted = json.loads((tmp_path / "live_summary.json").read_bytes())
    assert persisted["stored_state"]["key_points"] == stored["key_points"]

    from scarecrow.native_runtime.live_summary_handler import (
        handle_live_summary_snapshot,
    )

    emitted: list[tuple[str, dict]] = []

    class FakeCoordinator:
        def _capture_session_id(self) -> str:
            return str(tmp_path)

        def _emit(self, event_name, **kwargs) -> None:
            emitted.append((str(event_name), kwargs))

    reply = handle_live_summary_snapshot(FakeCoordinator(), {})
    assert reply == {"ok": True, "revision": persisted["revision"]}
    replayed = emitted[0][1]["sections"]["key_points"]
    assert replayed[0]["id"] == stored["key_points"][0]["id"]
    assert {path: path.read_bytes() for path in post_stop_bytes} == post_stop_bytes


def test_rebase_drops_later_unchanged_item_matching_earlier_rewrite(
    tmp_path: Path,
) -> None:
    prior = sections("Old overview")
    prior["key_points"] = [
        {"id": "rewrite-first", "text": "Old point about launch.", "t": 10.0},
        {"id": "unchanged-later", "text": "The team approved the launch.", "t": 20.0},
    ]
    rebase_payload = {
        "overview": "Overview of meeting.",
        "overview_speaker_ids": [],
        "rewrites": [
            {
                "id": "rewrite-first",
                "section": "key_points",
                "text": "Team approved launch.",
                "speaker_ids": [],
            }
        ],
    }
    child = FakeChild([json.dumps(rebase_payload, ensure_ascii=False)])
    scheduler, _, _, _, _ = bound(tmp_path, child)
    scheduler._session_dir = tmp_path
    scheduler._stored_state = prior
    scheduler._all_lines = [
        _Line("line-1", "mic", "The team approved launch.", 1.0),
        _Line("line-2", "sys", "Matt responds.", 2.0),
    ]
    scheduler._entries = [("line-1", "mic"), ("line-2", "sys")]
    scheduler._included_entries = {"line-1", "line-2"}
    scheduler._annotation_events = [
        {"type": "note", "tag": "CONTEXT", "text": "Context note.", "elapsed": 0.0}
    ]

    scheduler._update_display(scheduler._generation)

    retained = scheduler._stored_state["key_points"]
    assert retained == [
        {"id": "rewrite-first", "text": "Team approved launch.", "t": 10.0}
    ]


def test_rebase_keeps_earliest_timestamp_and_its_identity() -> None:
    rows = [
        {"id": "later-row", "text": "Team approved the launch.", "t": 20.0},
        {"id": "earlier-row", "text": "The team approved launch.", "t": 10.0},
    ]
    retained = deduplicate_section_items(
        rows, rewritten_ids={"later-row", "earlier-row"}
    )
    assert retained == [
        {"id": "earlier-row", "text": "The team approved launch.", "t": 10.0}
    ]


def test_retained_ids_survive_reconnect_snapshot(tmp_path: Path) -> None:
    # Verifies that live summary sidecar retains item IDs and reconnect reads them
    from scarecrow.native_runtime.live_summary_handler import (
        handle_live_summary_snapshot,
    )

    session_dir = tmp_path / "test_session"
    session_dir.mkdir(parents=True, exist_ok=True)

    items = [
        {"id": "id-alpha-12345678901234", "text": "First key decision.", "t": 10.0},
        {"id": "id-bravo-12345678901234", "text": "Second action item.", "t": 20.0},
    ]
    sidecar_data = {
        "schema": 2,
        "revision": 3,
        "updated_at": 100.0,
        "status": "ok",
        "sections": {
            "overview": "Test overview.",
            "key_points": items,
            "decisions": [],
            "action_items": [],
            "open_questions": [],
        },
        "stored_state": {
            "overview": "Test overview.",
            "key_points": items,
            "decisions": [],
            "action_items": [],
            "open_questions": [],
        },
        "warnings": [],
        "summary_gaps": [],
        "annotation_status": [],
    }
    sidecar_path = session_dir / "live_summary.json"
    sidecar_path.write_text(json.dumps(sidecar_data), encoding="utf-8")

    class FakeCoordinator:
        def __init__(self) -> None:
            self.emitted: list[tuple[str, dict]] = []

        def _capture_session_id(self) -> str:
            return str(session_dir)

        def _emit(self, event_name, **kwargs) -> None:
            self.emitted.append((str(event_name), kwargs))

    coordinator = FakeCoordinator()
    result = handle_live_summary_snapshot(coordinator, {"session_id": str(session_dir)})
    assert result == {"ok": True, "revision": 3}
    assert coordinator.emitted
    # Verify emitted sections retain exact IDs
    live_event = coordinator.emitted[0][1]
    retained_items = live_event["sections"]["key_points"]
    assert len(retained_items) == 2
    assert retained_items[0]["id"] == "id-alpha-12345678901234"
    assert retained_items[1]["id"] == "id-bravo-12345678901234"
