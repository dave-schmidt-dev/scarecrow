"""Bounded jobs, strict contracts and finite poison/transport handling."""

import json
import logging

import pytest

from scarecrow.live_summary_context import (
    OVERVIEW_REWRITE_CHARS,
    OVERVIEW_SEGMENT_CHARS,
)
from scarecrow.live_summary_labels import (
    MAX_REJECT_RECORDS,
    REJECTS_FILENAME,
    append_reject_record,
)
from scarecrow.live_summary_requests import (
    INPUT_BYTES,
    MAX_CONTENT_ATTEMPTS,
    MAX_CONTEXT_REWRITES,
    MAX_TRANSPORT_ATTEMPTS,
    OUTPUT_BYTES,
    bounded_seed,
    context_rebase_schema,
    diagnose_output,
    output_schema,
    parse_context_rebase_output,
    parse_output,
    select_batch,
)
from scarecrow.live_summary_sections import (
    PASS_A_SYSTEM,
    PASS_A_SYSTEM_UNATTRIBUTED,
    _build_pass_a_prompt,
    _Line,
    key_point_cap,
)
from tests.test_live_summary import FakeChild, batch, sections
from tests.test_live_summary_activity import bound


@pytest.mark.parametrize(
    "mutation",
    ["missing", "extra", "long", "count", "type", "length", "duplicate", "fence"],
)
def test_independent_parser_rejects_contract_violations(mutation):
    value = batch("")
    metadata = {}
    if mutation == "missing":
        del value["overview_add"]
    elif mutation == "extra":
        value["extra"] = []
    elif mutation == "long":
        value["key_points"] = ["x" * 241]
    elif mutation == "count":
        value["decisions"] = ["d"] * 4
    elif mutation == "type":
        value["action_items"] = [1]
    elif mutation == "length":
        metadata = {"finish_reason": "length"}
    raw = json.dumps(value)
    if mutation == "duplicate":
        raw = raw.replace(
            '"overview_add": ""', '"overview_add": "", "overview_add": ""'
        )
    elif mutation == "fence":
        raw = f"```json\n{raw}\n```"
    assert parse_output(raw, metadata=metadata) is None
    assert parse_output(json.dumps(batch(""))) == batch("")
    assert parse_output(" " * 9000) is None


def test_batch_bytes_and_counts_shrink_without_slicing_entry_identity():
    lines = [_Line(f"line_{n}", "mic", "é" * 100, n) for n in range(100)]
    first, second, third = [select_batch(lines, n) for n in range(3)]
    assert 0 < len(third) < len(second) < len(first) <= 16
    for batch_lines in (first, second, third):
        assert (
            sum(
                len(line.text.encode()) + len(line.entry_id.encode()) + 96
                for line in batch_lines
            )
            <= INPUT_BYTES
        )
        assert all(line.text == "é" * 100 for line in batch_lines)
    assert select_batch([_Line("huge", "mic", "x" * INPUT_BYTES)]) == []


def test_poison_batch_quarantine_allows_later_progress_and_retains_child(tmp_path):
    child = FakeChild(
        ["broken"] * MAX_CONTENT_ATTEMPTS + [json.dumps(batch("Later covered"))]
    )
    scheduler, clock, _, _, events = bound(tmp_path, child)
    prior = sections("Keep original")
    scheduler._stored_state = prior
    scheduler._pending_lines = [
        _Line(f"line_{n}", "mic", "word " * 60, n) for n in range(10)
    ]
    scheduler._entries = [
        (line.entry_id, line.source) for line in scheduler._pending_lines
    ]
    prompt_lengths = []
    for _ in range(MAX_CONTENT_ATTEMPTS):
        scheduler._refresh_once(scheduler._generation)
        prompt_lengths.append(len(child.prompts[-1][1]))
        clock.advance(10)
    assert prompt_lengths[0] > prompt_lengths[1] > prompt_lengths[2]
    assert not child.closed
    assert scheduler._summary_gaps[0]["count"] < 10
    assert scheduler._pending_lines
    assert "summary_gap" in events[-1]["warnings"]
    assert scheduler._stored_state == prior
    scheduler._refresh_once(scheduler._generation)
    assert scheduler._stored_state["overview"] == "Keep original Later covered"
    assert "summary_gap" in events[-1]["warnings"]
    assert child.max_active == 1


def test_timeout_drops_child_before_replacement_and_does_not_poison(tmp_path):
    dead = FakeChild([TimeoutError("late")])
    replacement = FakeChild([json.dumps(batch("Replacement"))])
    scheduler, _, _, signals, _ = bound(tmp_path, dead)
    scheduler._pending_lines = [_Line("line_0", "mic", "new words", 4)]
    scheduler._entries = [("line_0", "mic")]
    scheduler._refresh_once(scheduler._generation)
    assert dead.closed and scheduler._child is None
    assert signals and scheduler._content_failures == 0
    scheduler._spawn_fn = lambda _: replacement
    scheduler._refresh_once(scheduler._generation)
    assert scheduler._stored_state["overview"] == "Replacement"
    assert scheduler._child is replacement and not replacement.closed


def test_transport_and_grammar_structural_failures_are_finite(tmp_path):
    scheduler, _, _, _, _ = bound(tmp_path)
    scheduler._pending_lines = [_Line("a", "mic", "new", 0)]
    children = []

    def spawn(_):
        child = FakeChild([EOFError("gone")])
        children.append(child)
        return child

    scheduler._spawn_fn = spawn
    for _ in range(MAX_TRANSPORT_ATTEMPTS):
        scheduler._refresh_once(scheduler._generation)
    assert scheduler._child_failed
    assert scheduler._content_failures == 0
    assert len(children) == MAX_TRANSPORT_ATTEMPTS
    assert all(child.closed for child in children)
    assert not scheduler._trigger_ready()


def test_grammar_schema_is_explicitly_capped_and_constructible_without_model():
    from llama_cpp import LlamaGrammar

    for annotation in (False, True):
        schema = output_schema(annotation=annotation)
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == set(schema["properties"])
        assert schema["properties"]["key_points"]["maxItems"] == 3
        assert schema["properties"]["key_points"]["items"]["maxLength"] == 240
        assert (
            LlamaGrammar.from_json_schema(json.dumps(schema), verbose=False) is not None
        )


def test_context_rebase_schema_and_parser_keep_identity_contract():
    from llama_cpp import LlamaGrammar

    schema = context_rebase_schema()
    assert schema["properties"]["rewrites"]["maxItems"] == MAX_CONTEXT_REWRITES
    assert schema["additionalProperties"] is False
    assert LlamaGrammar.from_json_schema(json.dumps(schema), verbose=False) is not None
    history = sections("Old overview")
    history["key_points"] = [{"id": "point-1", "text": "Old point", "t": 17}]
    result = {
        "overview": "Interview between the host and guest.",
        "overview_speaker_ids": ["ls:mic", "ls:sys"],
        "rewrites": [
            {
                "id": "point-1",
                "section": "key_points",
                "text": "They discuss the convention.",
                "speaker_ids": ["ls:sys"],
            }
        ],
    }
    names = {"ls:mic": "AP", "ls:sys": "Matt"}
    parsed = parse_context_rebase_output(json.dumps(result), history, names)
    assert parsed == result
    continuation = context_rebase_schema(include_overview=False)
    assert continuation["required"] == ["rewrites"]
    assert set(continuation["properties"]) == {"rewrites"}
    continuation_result = {"rewrites": result["rewrites"]}
    assert (
        parse_context_rebase_output(
            json.dumps(continuation_result),
            history,
            names,
            include_overview=False,
        )
        == continuation_result
    )
    assert (
        parse_context_rebase_output(
            json.dumps({**result, "overview_speaker_ids": ["ls:unknown"]}),
            history,
            names,
        )
        is None
    )
    assert (
        parse_context_rebase_output(
            json.dumps(
                {
                    **result,
                    "rewrites": [{**result["rewrites"][0], "id": "new-item"}],
                }
            ),
            history,
            names,
        )
        is None
    )
    # An unmapped marker cannot render, so it is stripped and the text kept.
    assert parse_output(
        json.dumps(batch("[S:ls:unknown] Unsupported speaker.")),
        speaker_ids={"ls:mic"},
    ) == batch("Unsupported speaker.")
    ordinary_name = batch("AP discusses the event.")
    assert (
        parse_output(
            json.dumps(ordinary_name),
            speaker_ids={"ls:mic"},
            speaker_names={"ls:mic": "AP"},
        )
        == ordinary_name
    )
    assert (
        parse_output(
            json.dumps(batch("[S:ls:mic] discusses the event.")),
            speaker_ids={"ls:mic"},
            speaker_names={"ls:mic": "AP"},
        )
        is not None
    )


@pytest.mark.parametrize("speaker_id,name", [("ls:mic", "Mic"), ("ls:1", "1")])
def test_pass_a_parser_checks_names_after_removing_known_markers(speaker_id, name):
    speaker_names = {speaker_id: name}
    speaker_ids = {speaker_id}

    marked = batch(f"[S:{speaker_id}] discussed the event.")
    assert parse_output(
        json.dumps(marked), speaker_ids=speaker_ids, speaker_names=speaker_names
    ) == batch(f"[S:{speaker_id}]: discussed the event.")

    literal_name = batch(f"{name}: discussed the event.")
    assert parse_output(
        json.dumps(literal_name),
        speaker_ids=speaker_ids,
        speaker_names=speaker_names,
    ) == batch(f"[S:{speaker_id}]: discussed the event.")

    unknown_marker = batch("[S:ls:unknown] discusses the event.")
    assert parse_output(
        json.dumps(unknown_marker),
        speaker_ids=speaker_ids,
        speaker_names=speaker_names,
    ) == batch("discusses the event.")


@pytest.mark.parametrize("word", ["Will", "May", "Mark"])
def test_pass_a_accepts_common_speaker_names_as_ordinary_prose(word):
    value = batch(f"we will ship Friday; {word} may attend.")
    assert (
        parse_output(
            json.dumps(value),
            speaker_ids={"ls:will", "ls:mic"},
            speaker_names={"ls:will": word, "ls:mic": "AP"},
        )
        == value
    )


def test_pass_a_canonicalizes_explicit_name_and_degrades_unsupported_labels():
    names = {"ls:will": "Will"}
    named = batch("Will: We will ship Friday.")
    assert parse_output(
        json.dumps(named), speaker_ids=set(names), speaker_names=names
    ) == batch("[S:ls:will]: We will ship Friday.")
    # Unsupported and ambiguous labels lose the label, never the batch.
    assert parse_output(
        json.dumps(batch("Unidentified: We will ship Friday.")),
        speaker_ids=set(names),
        speaker_names=names,
    ) == batch("We will ship Friday.")
    assert parse_output(
        json.dumps(batch("Will: We will ship Friday.")),
        speaker_ids={"ls:will", "ls:2"},
        speaker_names={"ls:will": "Will", "ls:2": "Will"},
    ) == batch("We will ship Friday.")

    ordinary_labels = batch("Decision: ship Friday. Deadline: May 5.")
    assert (
        parse_output(
            json.dumps(ordinary_labels),
            speaker_ids=set(names),
            speaker_names=names,
        )
        == ordinary_labels
    )


def test_context_rebase_canonicalizes_only_matching_leading_speaker_markers():
    history = sections("Prior overview")
    history["key_points"] = [{"id": "point-1", "text": "Prior text", "t": 17}]
    names = {"ls:mic": "Mic", "ls:1": "1"}
    result = {
        "overview": "[S:ls:mic]: Interview about the convention.",
        "overview_speaker_ids": ["ls:mic"],
        "rewrites": [
            {
                "id": "point-1",
                "section": "key_points",
                "text": "[S:ls:1] Confirm delivery by Friday.",
                "speaker_ids": ["ls:1"],
            }
        ],
    }
    assert parse_context_rebase_output(json.dumps(result), history, names) == {
        "overview": "Interview about the convention.",
        "overview_speaker_ids": ["ls:mic"],
        "rewrites": [
            {
                "id": "point-1",
                "section": "key_points",
                "text": "Confirm delivery by Friday.",
                "speaker_ids": ["ls:1"],
            }
        ],
    }

    mismatched = json.loads(json.dumps(result))
    mismatched["rewrites"][0]["speaker_ids"] = ["ls:mic"]
    assert parse_context_rebase_output(json.dumps(mismatched), history, names) is None

    embedded = json.loads(json.dumps(result))
    embedded["rewrites"][0]["text"] = "Confirm [S:ls:1] delivery by Friday."
    assert parse_context_rebase_output(json.dumps(embedded), history, names) is None

    prose_names = json.loads(json.dumps(result))
    prose_names["rewrites"][0]["text"] = (
        "We will ship Friday; May and Mark are still mentioned in the transcript."
    )
    prose_names["rewrites"][0]["speaker_ids"] = []
    assert parse_context_rebase_output(json.dumps(prose_names), history, names) == {
        **prose_names,
        "overview": "Interview about the convention.",
    }

    ordinary_labels = json.loads(json.dumps(result))
    ordinary_labels["rewrites"][0]["text"] = "Decision: ship Friday. Deadline: May 5."
    ordinary_labels["rewrites"][0]["speaker_ids"] = []
    assert (
        parse_context_rebase_output(json.dumps(ordinary_labels), history, names)[
            "rewrites"
        ][0]["text"]
        == "Decision: ship Friday. Deadline: May 5."
    )

    named = json.loads(json.dumps(result))
    named["rewrites"][0]["text"] = "Matt: Confirm delivery by Friday."
    named["rewrites"][0]["speaker_ids"] = ["ls:1"]
    named_names = {"ls:mic": "Mic", "ls:1": "Matt"}
    parsed_named = parse_context_rebase_output(json.dumps(named), history, named_names)
    assert parsed_named is not None
    assert parsed_named["rewrites"][0]["text"] == "Confirm delivery by Friday."
    named["rewrites"][0]["speaker_ids"] = ["ls:mic"]
    assert parse_context_rebase_output(json.dumps(named), history, named_names) is None

    unsupported = json.loads(json.dumps(result))
    unsupported["rewrites"][0]["text"] = "Unidentified: Confirm delivery by Friday."
    unsupported["rewrites"][0]["speaker_ids"] = []
    assert parse_context_rebase_output(json.dumps(unsupported), history, names) is None

    unknown = json.loads(json.dumps(result))
    unknown["overview"] = "[S:ls:unknown]: Interview about the convention."
    unknown["overview_speaker_ids"] = ["ls:unknown"]
    assert parse_context_rebase_output(json.dumps(unknown), history, names) is None


def test_context_rebase_overview_schema_accepts_bounded_segment_rewrites():
    schema = context_rebase_schema(overview_max_chars=OVERVIEW_REWRITE_CHARS)
    assert schema["properties"]["overview"]["maxLength"] == 960
    assert OVERVIEW_SEGMENT_CHARS < OVERVIEW_REWRITE_CHARS

    result = {
        # Multibyte text over the cap in bytes stays valid: the cap counts chars.
        "overview": "é" * 900,
        "overview_speaker_ids": [],
        "rewrites": [],
    }
    assert (
        parse_context_rebase_output(
            json.dumps(result, ensure_ascii=False),
            {
                "overview": "segment",
                "key_points": [],
                "decisions": [],
                "action_items": [],
                "open_questions": [],
            },
            {},
            overview_max_chars=OVERVIEW_REWRITE_CHARS,
        )
        == result
    )
    result["overview"] = "x" * (OVERVIEW_REWRITE_CHARS + 1)
    assert (
        parse_context_rebase_output(
            json.dumps(result),
            {
                "overview": "segment",
                "key_points": [],
                "decisions": [],
                "action_items": [],
                "open_questions": [],
            },
            {},
            overview_max_chars=OVERVIEW_REWRITE_CHARS,
        )
        is None
    )


def test_seed_is_bounded_and_full_history_is_not_mutated():
    state = sections("Topic")
    state["key_points"] = [
        {"id": str(i), "text": f"Point {i}: " + "x" * 230, "t": i} for i in range(2000)
    ]
    state["action_items"] = [{"text": "Commitment", "t": 1}]
    seed = bounded_seed(state)
    assert len(json.dumps(seed).encode()) <= 12000
    assert seed["action_items"] == state["action_items"]
    assert seed["key_points"][-1] == state["key_points"][-1]
    assert len(state["key_points"]) == 2000


def test_human_edit_resets_poison_attempts_for_replaced_pending_content(tmp_path):
    child = FakeChild(["bad", "bad", "bad"])
    scheduler, _, _, _, _ = bound(tmp_path, child)
    scheduler._pending_lines = [_Line("line_0", "mic", "Before", 0)]
    scheduler._refresh_once(scheduler._generation)
    scheduler._refresh_once(scheduler._generation)
    assert scheduler._content_failures == 2
    scheduler._pending_lines = [_Line("line_0", "mic", "Human correction", 0)]
    scheduler._refresh_once(scheduler._generation)
    assert scheduler._content_failures == 1
    assert scheduler._summary_gaps == []
    assert not child.closed


def test_empty_speaker_map_accepts_markers_and_strips_them():
    value = {
        **batch("[S:ls:1] opened [S:ls:2] the call"),
        "key_points": ["[S:ls:1]: Ship Friday.", "[S:ls:2] Budget agreed [S:ls:3]"],
        "decisions": ["[S:ls:9]"],
    }
    parsed = parse_output(json.dumps(value), speaker_ids=set(), speaker_names={})
    assert parsed["overview_add"] == "opened the call"
    assert parsed["key_points"] == ["Ship Friday.", "Budget agreed"]
    assert parsed["decisions"] == []  # a marker-only item is empty, so dropped
    assert parse_output(json.dumps(batch("[S:ls:1] kept")), speaker_ids=set()) == batch(
        "kept"
    )


def test_mapped_marker_survives_while_unmapped_marker_is_stripped():
    names = {"ls:1": "Alice"}
    value = batch("")
    value["key_points"] = ["[S:ls:1] Ship Friday.", "[S:ls:7] [S:ls:1] Ship Monday."]
    parsed = parse_output(
        json.dumps(value), speaker_ids=set(names), speaker_names=names
    )
    assert parsed["key_points"] == ["[S:ls:1]: Ship Friday.", "[S:ls:1]: Ship Monday."]


def test_diagnose_output_reports_the_true_rejection_category():
    ok = json.dumps(batch(""))
    assert diagnose_output(None) == (None, "non_string")
    assert diagnose_output("no json here")[1] == "missing_json_object"
    assert diagnose_output("{broken}")[1] == "malformed_json"
    assert diagnose_output(json.dumps({"a": 1}))[1] == "missing_section_keys"
    assert diagnose_output(ok, metadata={"finish_reason": "length"})[1] == (
        "truncated_output"
    )
    long = json.dumps({**batch(""), "key_points": ["x" * 241]})
    assert diagnose_output(long)[1] == "invalid_section_shape"
    labelled = json.dumps(batch("Speaker 1: said something"))
    assert diagnose_output(labelled, speaker_ids=set()) == (
        batch("said something"),
        None,
    )
    assert diagnose_output(ok, speaker_ids=set())[1] is None


def test_pass_a_prompt_renders_markers_only_for_mapped_speakers():
    lines = [_Line("a", "mic", "hello there", 1), _Line("b", "sys", "reply", 2)]
    speakers = {"a": "ls:1", "b": "ls:2"}
    unmapped = _build_pass_a_prompt(None, lines, speakers, {})
    assert "[S:" not in unmapped and "speaker ID/name map" not in unmapped
    mapped = _build_pass_a_prompt(None, lines, speakers, {"ls:1": "Alice"})
    assert "[S:ls:1] hello there" in mapped
    assert "[S:ls:2]" not in mapped and "reply" in mapped
    assert "[S:id]" in PASS_A_SYSTEM
    assert "[S:id]" not in PASS_A_SYSTEM_UNATTRIBUTED
    assert "never write [S:...] markers" in PASS_A_SYSTEM_UNATTRIBUTED


def test_systematic_rejection_is_bounded_then_quarantined(tmp_path, caplog):
    # An over-long item is valid JSON that fails the section shape every time.
    sentinel = "SYNTHETIC-REJECT-SENTINEL "
    bad = json.dumps({**batch(""), "key_points": [sentinel + "x" * 240]})
    child = FakeChild([bad] * MAX_CONTENT_ATTEMPTS + [json.dumps(batch("Next"))])
    scheduler, clock, _, _, events = bound(tmp_path, child)
    scheduler._pending_lines = [
        _Line(f"line_{n}", "mic", f"topic{n} " * 50, n) for n in range(10)
    ]
    scheduler._entries = [
        (line.entry_id, line.source) for line in scheduler._pending_lines
    ]
    for _ in range(MAX_CONTENT_ATTEMPTS):
        scheduler._refresh_once(scheduler._generation)
        clock.advance(60)
    prompts = [prompt for _, prompt in child.prompts]
    assert len(prompts) == MAX_CONTENT_ATTEMPTS
    assert all("topic0 " in prompt for prompt in prompts)  # one anchor
    assert len(prompts[0]) > len(prompts[1]) > len(prompts[2])  # each shrinks
    [gap] = scheduler._summary_gaps
    assert gap["first_entry_id"] == "line_0"
    assert scheduler._pending_lines[0].entry_id == f"line_{gap['count']}"
    assert {"invalid_output", "summary_gap", "summary_validation_rejected"} <= set(
        events[-1]["warnings"]
    )
    records = (tmp_path / REJECTS_FILENAME).read_text().splitlines()
    assert [json.loads(record)["raw"] for record in records] == [bad] * 3
    assert {json.loads(record)["category"] for record in records} == {
        "invalid_section_shape"
    }
    assert sentinel not in caplog.text
    scheduler._refresh_once(scheduler._generation)
    assert "topic0 " not in child.prompts[-1][1]
    assert f"topic{gap['count']} " in child.prompts[-1][1]
    assert scheduler._stored_state["overview"] == "Next"
    assert "summary_validation_rejected" not in scheduler._warnings
    assert scheduler._rejection_streak == 0 and scheduler._last_rejection is None


def test_unmapped_marker_output_is_accepted_end_to_end(tmp_path):
    marked = batch("[S:ls:mic] opened the call")
    marked["key_points"] = ["[S:ls:mic] Ship Friday."]
    child = FakeChild([json.dumps(marked)])
    scheduler, _, _, _, _ = bound(tmp_path, child)
    scheduler._pending_lines = [_Line("line_0", "mic", "new words", 4)]
    scheduler._entries = [("line_0", "mic")]
    scheduler._refresh_once(scheduler._generation)
    assert scheduler._stored_state["overview"] == "opened the call"
    assert scheduler._stored_state["key_points"][0]["text"] == "Ship Friday."
    assert child.prompts[0][0] == PASS_A_SYSTEM_UNATTRIBUTED
    assert "invalid_output" not in scheduler._warnings


def test_one_named_speaker_asks_for_no_attribution(tmp_path):
    # A class: one named lecturer plus a few lines diarized to an unnamed voice.
    child = FakeChild([json.dumps(batch("Lab 4 is due Friday."))])
    scheduler, _, _, _, _ = bound(tmp_path, child)
    scheduler._entries = [("line_0", "sys"), ("line_1", "sys")]
    scheduler._speaker_ops = [
        _detect("ls:1", "DrBoyce"),
        {**_detect("ls:3"), "entry_id": "line_1"},
    ]
    scheduler._pending_lines = [
        _Line("line_0", "sys", "lab four is due", 1),
        _Line("line_1", "sys", "on friday", 2),
    ]
    scheduler._refresh_once(scheduler._generation)
    system, prompt = child.prompts[0]
    assert system == PASS_A_SYSTEM_UNATTRIBUTED
    assert "[S:" not in prompt and "DrBoyce" not in prompt


@pytest.mark.parametrize(
    ("words", "cap"), [(1, 1), (149, 1), (150, 2), (299, 2), (300, 3), (900, 3)]
)
def test_key_point_cap_scales_with_words(words, cap):
    assert key_point_cap([_Line("a", "sys", "w " * words, 1)]) == cap


def test_short_update_keeps_one_key_point(tmp_path, caplog):
    reply = batch("")
    reply["key_points"] = ["First point.", "Second point.", "Third point."]
    reply["action_items"] = ["Submit lab 4.", "Read chapter 6."]
    child = FakeChild([json.dumps(reply)])
    scheduler, _, _, _, _ = bound(tmp_path, child)
    scheduler._entries = [("line_0", "sys")]
    scheduler._pending_lines = [_Line("line_0", "sys", "short lecture line", 4)]
    with caplog.at_level(logging.DEBUG, logger="scarecrow.live_summary_requests"):
        scheduler._refresh_once(scheduler._generation)
    assert "Return at most 1 key_points" in child.prompts[0][1]
    stored = scheduler._stored_state
    assert [item["text"] for item in stored["key_points"]] == ["First point."]
    # Commitments are never trimmed to fit the allowance.
    assert len(stored["action_items"]) == 2
    assert "kept 1 of 3 key points" in caplog.text
    assert "Second point" not in caplog.text


def _detect(speaker_id, name=None, **extra):
    op = {"op": "detect", "entry_id": "line_0", "speaker_id": speaker_id}
    op.update(confidence=1.0, **extra)
    if name:
        op["name"] = name
    return op


def test_name_index_admits_only_high_tier_automatic_and_human_names(tmp_path):
    scheduler, _, _, _, _ = bound(tmp_path)
    scheduler._entries = [("line_0", "mic"), ("line_1", "sys"), ("line_2", "sys")]
    scheduler._speaker_ops = [
        _detect("ls:1", "Alice"),  # high-tier library name
        {**_detect("ls:2", "Provisional"), "provisional": True},
        {**_detect("ls:3"), "entry_id": "line_1"},  # low tier: never named
        {**_detect("ls:4", "Auto"), "entry_id": "line_2"},
        {"op": "label", "speaker_id": "ls:4", "name": "Human Label"},
    ]
    names, _ = scheduler._name_index()
    assert names == {"ls:1": "Alice", "ls:4": "Human Label"}


def test_automatic_library_speaker_keeps_attribution_with_content_first_display(
    tmp_path,
):
    marked = batch("")
    marked["key_points"] = ["[S:ls:1] Ship Friday.", "[S:ls:mic] Stripped."]
    marked["decisions"] = ["[S:ls:1] Confirm Friday."]
    child = FakeChild([json.dumps(marked)])
    scheduler, _, _, _, events = bound(tmp_path, child)
    # A second named voice keeps attribution meaningful.
    scheduler._entries = [("line_0", "mic"), ("line_1", "sys")]
    scheduler._speaker_ops = [
        _detect("ls:1", "Alice"),
        {**_detect("ls:2", "Blake"), "entry_id": "line_1"},
    ]
    # Long enough to allow two key points.
    scheduler._pending_lines = [_Line("line_0", "mic", "new words " * 80, 4)]
    scheduler._refresh_once(scheduler._generation)
    system, prompt = child.prompts[0]
    assert system == PASS_A_SYSTEM
    assert "[S:ls:1] new words" in prompt and "Alice" in prompt
    points = [item["text"] for item in scheduler._stored_state["key_points"]]
    assert points == ["[S:ls:1]: Ship Friday.", "Stripped."]
    assert scheduler._stored_state["decisions"][0]["text"] == (
        "[S:ls:1]: Confirm Friday."
    )
    names, canonical = scheduler._name_index()
    assert names == {"ls:1": "Alice", "ls:2": "Blake"}
    assert canonical("ls:1") == "ls:1"
    displayed = events[-1]["sections"]
    assert [item["text"] for item in displayed["key_points"]] == [
        "Ship Friday.",
        "Stripped.",
    ]
    assert all("attribution" not in item for item in displayed["key_points"])
    assert displayed["decisions"][0]["text"] == "Alice: Confirm Friday."
    shown = json.dumps(events[-1])
    assert "[S:" not in shown
    assert "invalid_output" not in scheduler._warnings


NAMES = {"ls:1": "Alex", "ls:2": "Blair", "ls:3": "Blair", "ls:4": "Casey"}
KNOWN = {"ls:1", "ls:2", "ls:3"}  # ls:4 has a name but is not a known ID


@pytest.mark.parametrize(
    "item,expected",
    [
        ("Ship Friday [S:ls:1] agreed.", "Ship Friday Alex agreed."),
        ("[S:ls:1] Ship Friday, per [S:ls:1].", "[S:ls:1]: Ship Friday, per Alex."),
        ("Blair: Ship Friday.", "Ship Friday."),  # ambiguous label
        ("Casey: Ship Friday.", "Ship Friday."),  # unmapped label
        ("Speaker 2: Ship Friday.", "Ship Friday."),
        ("Unidentified: Ship Friday.", "Ship Friday."),
    ],
)
def test_pass_a_degrades_former_speaker_label_rejections(item, expected):
    value = {**batch(item), "key_points": [item, "[S:ls:9]", "[S:ls:1]:"]}
    parsed, category = diagnose_output(
        json.dumps(value), speaker_ids=KNOWN, speaker_names=NAMES
    )
    assert category is None
    assert parsed["overview_add"] == expected
    assert parsed["key_points"] == [expected]  # marker-only items are dropped
    marker_only = json.dumps(batch("[S:ls:9]"))
    assert parse_output(marker_only, speaker_ids=KNOWN) == batch("")


def test_mixed_reply_keeps_valid_markers_and_degrades_invalid_items():
    value = {
        **batch("[S:ls:1] opened the call"),
        "key_points": ["[S:ls:2] Budget agreed.", "Unknown speaker: Hire two."],
        "decisions": ["Alex: Ship Friday with [S:ls:2]."],
        "action_items": ["Blair: Draft the plan.", "[S:ls:4] Send notes."],
    }
    parsed, category = diagnose_output(
        json.dumps(value), speaker_ids=KNOWN, speaker_names=NAMES
    )
    assert category is None
    assert parsed == {
        **batch("[S:ls:1]: opened the call"),
        "key_points": ["[S:ls:2]: Budget agreed.", "Hire two."],
        "decisions": ["[S:ls:1]: Ship Friday with Blair."],
        "action_items": ["Draft the plan.", "Send notes."],
    }


def test_reject_file_is_local_capped_and_never_raises(tmp_path, caplog):
    for n in range(MAX_REJECT_RECORDS + 5):
        append_reject_record(tmp_path, "malformed_json", f"reply {n}", OUTPUT_BYTES)
    append_reject_record(tmp_path, "non_string", None, OUTPUT_BYTES)
    append_reject_record(tmp_path, "output_too_large", "é" * 9000, OUTPUT_BYTES)
    assert [path.name for path in tmp_path.iterdir()] == [REJECTS_FILENAME]
    records = [
        json.loads(line)
        for line in (tmp_path / REJECTS_FILENAME).read_text().splitlines()
    ]
    assert len(records) == MAX_REJECT_RECORDS
    assert records[0]["raw"] == "reply 7"
    assert records[-2]["category"] == "non_string" and records[-2]["raw"] is None
    assert records[-2]["pass"] == "A" and isinstance(records[-2]["t"], float)
    assert set(records[-1]) == {"t", "pass", "category", "raw"}
    assert len(records[-1]["raw"].encode()) <= OUTPUT_BYTES
    assert records[-1]["raw"].startswith("é")
    append_reject_record(None, "malformed_json", "ignored", OUTPUT_BYTES)
    append_reject_record(tmp_path / "gone", "malformed_json", "SECRET", OUTPUT_BYTES)
    assert "reject record not written" in caplog.text
    assert "SECRET" not in caplog.text
    assert not (tmp_path / "gone").exists()
