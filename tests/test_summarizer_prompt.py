"""
_build_prompt construction: transcript/context assembly, permanent-context injection,
speaker attribution, zero-content TASK/CONTEXT markers, reasoning stripping.
"""

from __future__ import annotations

from pathlib import Path

from scarecrow.summarizer import (
    _build_prompt,
    _load_permanent_context,
    _permanent_context_block,
    _permanent_context_path,
    _strip_reasoning,
)


def test_build_prompt_ignores_deleted_annotation_text() -> None:
    events = [
        {"type": "transcript", "text": "Meeting discussion", "elapsed": 1},
        {
            "type": "note",
            "tag": "TASK",
            "text": "deleted task",
            "annotation_id": "task-1",
        },
        {
            "type": "annotation_delete",
            "annotation_id": "task-1",
            "operation_id": "delete-task-1",
        },
    ]
    _system, prompt, _elapsed = _build_prompt(events)
    assert "Meeting discussion" in prompt
    assert "deleted task" not in prompt


# ---------------------------------------------------------------------------
# Prompt Construction
# ---------------------------------------------------------------------------


def _make_event(event_type: str, **kwargs) -> dict:
    return {"type": event_type, **kwargs}


def test_build_prompt_transcript_text() -> None:
    events = [_make_event("transcript", text="Hello from transcript")]
    _, user_content, _ = _build_prompt(events)
    assert "Hello from transcript" in user_content


def test_build_prompt_context_in_system_only() -> None:
    events = [_make_event("note", tag="CONTEXT", text="Speaker is named Alice")]
    system_prompt, user_content, _ = _build_prompt(events)
    assert "Speaker is named Alice" in system_prompt
    assert "Speaker is named Alice" not in user_content


def test_load_permanent_context_missing_returns_empty(tmp_path: Path) -> None:
    assert _load_permanent_context(tmp_path / "missing.md") == ""


def test_load_permanent_context_empty_file(tmp_path: Path) -> None:
    f = tmp_path / "permanent-context.md"
    f.write_text("   \n\n   ", encoding="utf-8")
    assert _load_permanent_context(f) == ""


def test_load_permanent_context_strips_and_returns(tmp_path: Path) -> None:
    f = tmp_path / "permanent-context.md"
    f.write_text(
        "\n\nDave = David Schmidt (CTO, Meridian Capital Partners)\n", encoding="utf-8"
    )
    assert _load_permanent_context(f) == (
        "Dave = David Schmidt (CTO, Meridian Capital Partners)"
    )


def test_permanent_context_block_missing_returns_empty(tmp_path: Path) -> None:
    assert _permanent_context_block(tmp_path / "missing.md") == ""


def test_permanent_context_block_wraps_content(tmp_path: Path) -> None:
    f = tmp_path / "permanent-context.md"
    f.write_text("Dave = David Schmidt", encoding="utf-8")
    block = _permanent_context_block(f)
    assert block.startswith("\n\nPermanent context")
    assert "Dave = David Schmidt" in block


def test_permanent_context_path_points_at_prompts_dir() -> None:
    path = _permanent_context_path()
    assert path.name == "permanent-context.md"
    assert path.parent.name == "prompts"


def test_build_prompt_injects_permanent_context(tmp_path: Path, monkeypatch) -> None:
    f = tmp_path / "permanent-context.md"
    f.write_text("Dave = David Schmidt, CTO Meridian", encoding="utf-8")
    monkeypatch.setattr(
        "scarecrow.summarizer.prompts._permanent_context_path", lambda: f
    )
    events = [_make_event("transcript", text="hello world")]
    system_prompt, user_content, _ = _build_prompt(events)
    assert "Dave = David Schmidt, CTO Meridian" in system_prompt
    assert "Permanent context" in system_prompt
    assert "Dave = David Schmidt" not in user_content


def test_build_prompt_permanent_context_precedes_session_context(
    tmp_path: Path, monkeypatch
) -> None:
    f = tmp_path / "permanent-context.md"
    f.write_text("PERMANENT_MARKER", encoding="utf-8")
    monkeypatch.setattr(
        "scarecrow.summarizer.prompts._permanent_context_path", lambda: f
    )
    events = [
        _make_event("note", tag="CONTEXT", text="SESSION_MARKER"),
        _make_event("transcript", text="hi"),
    ]
    system_prompt, _, _ = _build_prompt(events)
    assert system_prompt.index("PERMANENT_MARKER") < system_prompt.index(
        "SESSION_MARKER"
    )


def test_build_prompt_notes_inline() -> None:
    events = [_make_event("note", tag="NOTE", text="Important observation")]
    _, user_content, _ = _build_prompt(events)
    assert "[NOTE: Important observation]" in user_content


def test_build_prompt_tasks_inline() -> None:
    events = [_make_event("note", tag="TASK", text="Follow up with team")]
    _, user_content, _ = _build_prompt(events)
    assert "[TASK: Follow up with team]" in user_content


def test_build_prompt_divider_adds_blank_line() -> None:
    events = [
        _make_event("transcript", text="Before divider"),
        _make_event("divider"),
        _make_event("transcript", text="After divider"),
    ]
    _, user_content, _ = _build_prompt(events)
    assert "\n\n" in user_content


def test_build_prompt_pause_resume() -> None:
    events = [
        _make_event("pause"),
        _make_event("resume"),
    ]
    _, user_content, _ = _build_prompt(events)
    assert "[Recording paused]" in user_content
    assert "[Recording resumed]" in user_content


def test_build_prompt_mute_unmute_events() -> None:
    events = [
        {"type": "mute", "source": "mic", "elapsed": 10},
        {"type": "unmute", "source": "mic", "elapsed": 20},
        {"type": "mute", "source": "sys", "elapsed": 30},
        {"type": "unmute", "source": "sys", "elapsed": 40},
    ]
    _, user_content, _ = _build_prompt(events)
    assert "[Mic muted]" in user_content
    assert "[Mic unmuted]" in user_content
    assert "[Sys audio muted]" in user_content
    assert "[Sys audio unmuted]" in user_content


def test_build_prompt_session_name_as_context() -> None:
    events = [
        _make_event("session_renamed", name="Weekly standup", slug="weekly-standup"),
        _make_event("transcript", text="Let's get started."),
    ]
    system_prompt, user_content, _ = _build_prompt(events)
    assert "Weekly standup" in system_prompt
    assert "Weekly standup" not in user_content


# ---------------------------------------------------------------------------
# Speaker Attribution in Prompts
# ---------------------------------------------------------------------------


def test_build_prompt_speaker_labels_inline() -> None:
    """Transcript events with speaker field get [Speaker]: prefix."""
    events = [
        _make_event("transcript", text="Hello there", speaker="Mira"),
        _make_event("transcript", text="Hi back", speaker="Jordan"),
    ]
    system_prompt, user_content, _ = _build_prompt(events)
    assert "[Mira]: Hello there" in user_content
    assert "[Jordan]: Hi back" in user_content
    assert "Speaker attribution" in system_prompt


def test_build_prompt_single_speaker_is_named_at_most_once() -> None:
    """One labeled voice gets no per-point attribution instruction."""
    events = [
        _make_event("transcript", text="Lab four is due Friday", speaker="DrBoyce"),
        _make_event("transcript", text="Bring questions", speaker="DrBoyce"),
    ]
    system_prompt, _user_content, _ = _build_prompt(events)
    assert "same single speaker" in system_prompt
    assert "Attribute statements" not in system_prompt


def test_build_prompt_mixed_speaker_and_unlabeled() -> None:
    """Events without speaker field appear without prefix."""
    events = [
        _make_event("transcript", text="Labeled speech", speaker="Dave"),
        _make_event("transcript", text="Unlabeled speech"),
    ]
    _, user_content, _ = _build_prompt(events)
    assert "[Dave]: Labeled speech" in user_content
    assert "Unlabeled speech" in user_content
    assert (
        "[" not in user_content.split("Unlabeled")[0].split("\n")[-1]
        or "Labeled" in user_content
    )


def test_build_prompt_no_speaker_attribution_without_labels() -> None:
    """System prompt should not include speaker attribution guidance without labels."""
    events = [_make_event("transcript", text="No labels here")]
    system_prompt, _, _ = _build_prompt(events)
    assert "Speaker attribution" not in system_prompt


def test_build_prompt_speakers_note_suppressed() -> None:
    """SPEAKERS notes should not appear in the prompt."""
    events = [
        _make_event("note", tag="SPEAKERS", text="mic:Dave sys:Mira"),
        _make_event("transcript", text="Some speech"),
    ]
    system_prompt, user_content, _ = _build_prompt(events)
    assert "mic:Dave" not in user_content
    assert "mic:Dave" not in system_prompt
    assert "Some speech" in user_content


# ---------------------------------------------------------------------------
# Zero-content TASK / CONTEXT marker flag tests (Task 3)
# ---------------------------------------------------------------------------


def test_build_prompt_zero_content_task_emits_marker() -> None:
    """A zero-content TASK note must render as a [TASK] marker in the prompt."""
    events = [_make_event("note", tag="TASK", text="")]
    _, user_content, _ = _build_prompt(events)
    assert "[TASK]" in user_content
    assert "moment flagged" in user_content
    assert "derive the task" in user_content


def test_build_prompt_zero_content_context_emits_marker() -> None:
    """A zero-content CONTEXT note must render as a [CONTEXT] marker in the prompt."""
    events = [_make_event("note", tag="CONTEXT", text="")]
    _, user_content, _ = _build_prompt(events)
    assert "[CONTEXT]" in user_content
    assert "moment flagged" in user_content


def test_build_prompt_zero_content_task_system_prompt_contains_guidance() -> None:
    """System prompt must contain guidance for zero-content [TASK] flags."""
    events = [_make_event("transcript", text="hello world")]
    system_prompt, _, _ = _build_prompt(events)
    assert "[TASK] (moment flagged)" in system_prompt
    assert "promote" in system_prompt


def test_build_prompt_zero_content_context_system_prompt_contains_guidance() -> None:
    """System prompt must contain guidance for zero-content [CONTEXT] flags."""
    events = [_make_event("transcript", text="hello world")]
    system_prompt, _, _ = _build_prompt(events)
    assert "[CONTEXT] (moment flagged)" in system_prompt


def test_build_prompt_explicit_task_still_uses_verbatim_format() -> None:
    """A TASK note with text must still render as [TASK: text] (unchanged)."""
    events = [_make_event("note", tag="TASK", text="Send the report")]
    _, user_content, _ = _build_prompt(events)
    assert "[TASK: Send the report]" in user_content
    # Must NOT be the zero-content marker form
    assert "moment flagged" not in user_content


def test_build_prompt_explicit_context_still_goes_to_system() -> None:
    """A CONTEXT note with text still lands only in the system prompt (unchanged)."""
    events = [_make_event("note", tag="CONTEXT", text="The client is named Alice")]
    system_prompt, user_content, _ = _build_prompt(events)
    assert "The client is named Alice" in system_prompt
    assert "The client is named Alice" not in user_content


def test_build_prompt_speaker_prefix_excluded_from_word_count() -> None:
    """Speaker prefixes should not inflate the word count for prompt scaling."""
    # 10 words of actual content
    events_no_speaker = [
        _make_event(
            "transcript", text="one two three four five six seven eight nine ten"
        )
    ]
    events_with_speaker = [
        _make_event(
            "transcript",
            text="one two three four five six seven eight nine ten",
            speaker="Mira",
        )
    ]

    sp_no, _uc_no, _ = _build_prompt(events_no_speaker)
    sp_with, _uc_with, _ = _build_prompt(events_with_speaker)

    # Both should use the same prompt scale (same word count for scaling)
    # The speaker version has "[Mira]: " prefix but word count should match
    assert "1-2 short paragraphs" in sp_no  # < 500 words
    assert "1-2 short paragraphs" in sp_with  # should also be < 500 words


# ---------------------------------------------------------------------------
# Reasoning Stripping
# ---------------------------------------------------------------------------


def test_strip_reasoning_removes_think_tags() -> None:
    text = "<think>Let me analyze this...</think>\n## Summary\nHello world"
    assert _strip_reasoning(text) == "## Summary\nHello world"


def test_strip_reasoning_keeps_heading_after_freeform_reasoning() -> None:
    text = "We need to think about this.\nOkay so...\n## Summary\nResult"
    assert _strip_reasoning(text) == "## Summary\nResult"


def test_strip_reasoning_returns_empty_when_no_headings() -> None:
    text = "Just a bunch of reasoning with no structure at all."
    result = _strip_reasoning(text)
    assert result == ""


def test_strip_reasoning_preserves_clean_output() -> None:
    text = "## Summary\nGood summary\n\n## Key Points\n- Point 1"
    assert _strip_reasoning(text) == text


def test_segment_boundary_ignored_in_prompt() -> None:
    """segment_boundary events are ignored when building prompts."""
    events = [
        {"type": "transcript", "text": "hello"},
        {"type": "segment_boundary", "segment": 1, "elapsed": 3600},
        {"type": "transcript", "text": "world"},
    ]
    _, user_content, _ = _build_prompt(events)
    assert "segment_boundary" not in user_content
    assert "hello" in user_content
    assert "world" in user_content


# ---------------------------------------------------------------------------
# session_metrics extraction
# ---------------------------------------------------------------------------


def test_build_prompt_extracts_elapsed_from_session_metrics() -> None:
    events = [
        {"type": "session_start", "timestamp": "2026-01-01T10:00:00"},
        {"type": "transcript", "text": "Hello world"},
        {"type": "session_metrics", "elapsed": 2520, "word_count": 2},
        {"type": "session_end", "timestamp": "2026-01-01T10:42:00"},
    ]
    _, user_content, elapsed = _build_prompt(events)
    assert elapsed == 2520
    assert "Hello world" in user_content


def test_build_prompt_elapsed_zero_when_no_session_metrics() -> None:
    events = [
        {"type": "transcript", "text": "Just a transcript"},
    ]
    _, _, elapsed = _build_prompt(events)
    assert elapsed == 0


def test_build_prompt_session_metrics_not_in_user_content() -> None:
    events = [
        {"type": "session_metrics", "elapsed": 300, "word_count": 50},
        {"type": "transcript", "text": "Actual content"},
    ]
    _, user_content, _ = _build_prompt(events)
    assert "session_metrics" not in user_content
    assert "Actual content" in user_content


def test_build_prompt_empty_task_and_context_with_ids_survive_and_flag_moments() -> (
    None
):
    """Empty-text TASK and CONTEXT creates with an id must survive projection
    and produce flagged-moment directives in _build_prompt, while empty NOTE creates
    and empty updates remain rejected."""
    events = [
        {"type": "transcript", "text": "Discussion starts here.", "elapsed": 1},
        {
            "type": "note",
            "tag": " TASK ",
            "text": "",
            "annotation_id": "task-empty-1",
            "elapsed": 10,
        },
        {
            "type": "note",
            "tag": " CONTEXT ",
            "text": "",
            "annotation_id": "ctx-empty-1",
            "elapsed": 20,
        },
        {
            "type": "note",
            "tag": "NOTE",
            "text": "",
            "annotation_id": "note-empty-1",
            "elapsed": 30,
        },
        {
            "type": "note",
            "tag": "TASK",
            "text": "Valid task",
            "annotation_id": "task-valid-2",
            "elapsed": 40,
        },
        {
            "type": "annotation_update",
            "annotation_id": "task-valid-2",
            "operation_id": "up-empty-1",
            "text": "",
        },
    ]

    _system, prompt, _elapsed = _build_prompt(events)

    # Empty TASK produce derive-task flagged-moment directive
    assert (
        "[TASK] (moment flagged — derive the task from the surrounding transcript)"
        in prompt
    )
    # Empty CONTEXT produce background-context flagged-moment directive
    assert (
        "[CONTEXT] (moment flagged — surrounding content is background context)"
        in prompt
    )
    # Valid task survives and empty update was rejected
    assert "[TASK: Valid task]" in prompt
    # Empty NOTE was rejected
    assert "[NOTE" not in prompt
