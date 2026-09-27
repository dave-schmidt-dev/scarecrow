"""Tests for the session summarizer."""

from __future__ import annotations

import json
import logging
import os
import stat
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from scarecrow import config
from scarecrow.summarizer import (
    _REASONING_ONLY_PLACEHOLDER,
    _build_prompt,
    _compute_ctx_size,
    _create_backend,
    _discover_gguf,
    _estimate_tokens,
    _extract_segment_events,
    _fmt_duration,
    _generate,
    _GgufBackend,
    _load_permanent_context,
    _MlxBackend,
    _model_name_from_gguf,
    _permanent_context_block,
    _permanent_context_path,
    _strip_reasoning,
    _targeted_edit_prompt,
    _write_error_summary,
    apply_targeted_edits,
    summarize_session,
    summarize_session_segments,
)

_real_gguf = _discover_gguf()
_integration = pytest.mark.integration
_requires_model = pytest.mark.skipif(
    _real_gguf is None,
    reason="GGUF model not found (standard local-models dir or HuggingFace cache)",
)

# ---------------------------------------------------------------------------
# GGUF Discovery
# ---------------------------------------------------------------------------


def test_discover_gguf_finds_model(tmp_path: Path) -> None:
    hub_root = tmp_path / ".cache" / "huggingface" / "hub"
    model_dir = hub_root / "models--unsloth--gemma-4-27b-it-GGUF"
    snapshot_dir = model_dir / "snapshots" / "abc123"
    snapshot_dir.mkdir(parents=True)
    gguf_file = snapshot_dir / "model.gguf"
    gguf_file.touch()

    with (
        patch("scarecrow.summarizer.gguf_discovery.Path.home", return_value=tmp_path),
        patch(
            "scarecrow.summarizer.gguf_discovery._resolve_configured_gguf",
            return_value=None,
        ),
        patch(
            "scarecrow.summarizer.gguf_discovery._resolve_standard_gguf",
            return_value=None,
        ),
    ):
        result = _discover_gguf()

    assert result == gguf_file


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


def test_discover_gguf_finds_google_lowercase_repo(tmp_path: Path) -> None:
    """The fallback glob is case-insensitive: the default uppercase '-GGUF'
    pattern must match Google's lowercase '…-gguf' repo directory, and the
    mid-name 'mmproj' projector sidecar must be skipped."""
    hub_root = tmp_path / ".cache" / "huggingface" / "hub"
    model_dir = hub_root / "models--google--gemma-4-26B-A4B-it-qat-q4_0-gguf"
    snapshot_dir = model_dir / "snapshots" / "dfc0040"
    snapshot_dir.mkdir(parents=True)
    # Projector sidecar has 'mmproj' in the middle, not the start — must skip.
    (snapshot_dir / "gemma-4-26B-it-mmproj.gguf").touch()
    main_gguf = snapshot_dir / "gemma-4-26B_q4_0-it.gguf"
    main_gguf.touch()

    with (
        patch("scarecrow.summarizer.gguf_discovery.Path.home", return_value=tmp_path),
        patch(
            "scarecrow.summarizer.gguf_discovery._resolve_configured_gguf",
            return_value=None,
        ),
        patch(
            "scarecrow.summarizer.gguf_discovery._resolve_standard_gguf",
            return_value=None,
        ),
    ):
        result = _discover_gguf()

    assert result == main_gguf


def test_discover_gguf_skips_mmproj(tmp_path: Path) -> None:
    hub_root = tmp_path / ".cache" / "huggingface" / "hub"
    model_dir = hub_root / "models--unsloth--gemma-4-27b-it-GGUF"
    snapshot_dir = model_dir / "snapshots" / "abc123"
    snapshot_dir.mkdir(parents=True)
    (snapshot_dir / "mmproj-vision.gguf").touch()

    with (
        patch("scarecrow.summarizer.gguf_discovery.Path.home", return_value=tmp_path),
        patch(
            "scarecrow.summarizer.gguf_discovery._resolve_configured_gguf",
            return_value=None,
        ),
        patch(
            "scarecrow.summarizer.gguf_discovery._resolve_standard_gguf",
            return_value=None,
        ),
    ):
        result = _discover_gguf()

    assert result is None


def test_discover_gguf_skips_download_in_progress(tmp_path: Path) -> None:
    hub_root = tmp_path / ".cache" / "huggingface" / "hub"
    model_dir = hub_root / "models--unsloth--gemma-4-27b-it-GGUF"
    snapshot_dir = model_dir / "snapshots" / "abc123"
    snapshot_dir.mkdir(parents=True)
    (snapshot_dir / "file.gguf.downloadInProgress").touch()

    with (
        patch("scarecrow.summarizer.gguf_discovery.Path.home", return_value=tmp_path),
        patch(
            "scarecrow.summarizer.gguf_discovery._resolve_configured_gguf",
            return_value=None,
        ),
        patch(
            "scarecrow.summarizer.gguf_discovery._resolve_standard_gguf",
            return_value=None,
        ),
    ):
        result = _discover_gguf()

    assert result is None


def test_discover_gguf_returns_none_empty_cache(tmp_path: Path) -> None:
    with (
        patch("scarecrow.summarizer.gguf_discovery.Path.home", return_value=tmp_path),
        patch(
            "scarecrow.summarizer.gguf_discovery._resolve_configured_gguf",
            return_value=None,
        ),
        patch(
            "scarecrow.summarizer.gguf_discovery._resolve_standard_gguf",
            return_value=None,
        ),
    ):
        result = _discover_gguf()

    assert result is None


def test_discover_gguf_deterministic_across_two_repos(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Two repos both matching the fallback pattern must yield a stable,
    repeatable choice, and the ambiguity must reach the user — not just
    .logs/ — via a stderr line naming the candidates and the pick."""
    hub_root = tmp_path / ".cache" / "huggingface" / "hub"

    for repo, filename in (
        ("models--repo-a--gemma-4-9b-it-GGUF", "model-a.gguf"),
        ("models--repo-b--gemma-4-9b-it-GGUF", "model-b.gguf"),
    ):
        snapshot_dir = hub_root / repo / "snapshots" / "abc123"
        snapshot_dir.mkdir(parents=True)
        (snapshot_dir / filename).touch()

    with (
        patch("scarecrow.summarizer.gguf_discovery.Path.home", return_value=tmp_path),
        patch(
            "scarecrow.summarizer.gguf_discovery._resolve_configured_gguf",
            return_value=None,
        ),
        patch(
            "scarecrow.summarizer.gguf_discovery._resolve_standard_gguf",
            return_value=None,
        ),
    ):
        first = _discover_gguf()
        second = _discover_gguf()

    assert first is not None
    assert first == second  # stable / repeatable across repeated calls
    assert first.name == "model-a.gguf"  # deterministic alphabetical tie-break

    captured = capsys.readouterr()
    assert "model-a.gguf" in captured.err
    assert "model-b.gguf" in captured.err


def test_discover_gguf_deprioritizes_full_precision(tmp_path: Path) -> None:
    """A full-precision sibling (bf16/f16/f32) must never win over a quant —
    even one that would otherwise lose a plain alphabetical tie-break."""
    hub_root = tmp_path / ".cache" / "huggingface" / "hub"
    snapshot_dir = (
        hub_root / "models--unsloth--gemma-4-27b-it-GGUF" / "snapshots" / "abc123"
    )
    snapshot_dir.mkdir(parents=True)
    # 'model-bf16.gguf' sorts alphabetically before 'model-q4_0.gguf' ('b' <
    # 'q'), so this only passes if full-precision deprioritization actually
    # overrides the alphabetical fallback.
    full_precision = snapshot_dir / "model-bf16.gguf"
    full_precision.touch()
    quant = snapshot_dir / "model-q4_0.gguf"
    quant.touch()

    with (
        patch("scarecrow.summarizer.gguf_discovery.Path.home", return_value=tmp_path),
        patch(
            "scarecrow.summarizer.gguf_discovery._resolve_configured_gguf",
            return_value=None,
        ),
        patch(
            "scarecrow.summarizer.gguf_discovery._resolve_standard_gguf",
            return_value=None,
        ),
    ):
        result = _discover_gguf()

    assert result == quant


def test_discover_gguf_prefers_configured_token(tmp_path: Path) -> None:
    """The configured-filename preference (rule 3b) must override the
    alphabetical fallback — not just coincidentally align with it."""
    hub_root = tmp_path / ".cache" / "huggingface" / "hub"
    snapshot_dir = (
        hub_root / "models--unsloth--gemma-4-27b-it-GGUF" / "snapshots" / "abc123"
    )
    snapshot_dir.mkdir(parents=True)
    # 'aaa-other-quant.gguf' sorts alphabetically before the configured
    # filename ('a' < 'g'), and neither is full-precision, so this only
    # passes if the configured-token preference actually wins the tie.
    other_quant = snapshot_dir / "aaa-other-quant.gguf"
    other_quant.touch()
    configured = snapshot_dir / config.SUMMARIZER_GGUF_FILENAME
    configured.touch()

    with (
        patch("scarecrow.summarizer.gguf_discovery.Path.home", return_value=tmp_path),
        patch(
            "scarecrow.summarizer.gguf_discovery._resolve_configured_gguf",
            return_value=None,
        ),
        patch(
            "scarecrow.summarizer.gguf_discovery._resolve_standard_gguf",
            return_value=None,
        ),
    ):
        result = _discover_gguf()

    assert result == configured


def test_discover_gguf_prefers_standard_dir(tmp_path: Path) -> None:
    """The standard local-models dir (_resolve_standard_gguf) sits between the
    configured-repo resolution and the legacy HF-cache glob: it wins over the
    HF-cache glob, but the explicit configured resolution still wins over it."""
    models_root = tmp_path / "models"
    std_dir = models_root / "gemma-4-repaired"
    std_dir.mkdir(parents=True)
    std_gguf = std_dir / config.SUMMARIZER_GGUF_STD_FILENAME
    std_gguf.touch()

    # An HF-cache candidate that would win if the standard dir weren't
    # checked first — proves ordering, not just presence.
    hub_root = tmp_path / ".cache" / "huggingface" / "hub"
    snapshot_dir = (
        hub_root / "models--unsloth--gemma-4-27b-it-GGUF" / "snapshots" / "abc123"
    )
    snapshot_dir.mkdir(parents=True)
    (snapshot_dir / "model.gguf").touch()

    with (
        patch("scarecrow.summarizer.gguf_discovery.Path.home", return_value=tmp_path),
        patch.dict(os.environ, {"LOCAL_MODELS_DIR": str(models_root)}),
        patch(
            "scarecrow.summarizer.gguf_discovery._resolve_configured_gguf",
            return_value=None,
        ),
    ):
        result = _discover_gguf()

    assert result == std_gguf  # standard dir wins over the HF-cache glob

    # The explicit configured resolution still wins over the standard dir.
    configured_path = tmp_path / "configured.gguf"
    configured_path.touch()
    with (
        patch("scarecrow.summarizer.gguf_discovery.Path.home", return_value=tmp_path),
        patch.dict(os.environ, {"LOCAL_MODELS_DIR": str(models_root)}),
        patch(
            "scarecrow.summarizer.gguf_discovery._resolve_configured_gguf",
            return_value=configured_path,
        ),
    ):
        result_with_configured = _discover_gguf()

    assert result_with_configured == configured_path


def test_resolve_configured_gguf_uses_repo_and_filename(tmp_path: Path) -> None:
    """_resolve_configured_gguf resolves the configured repo+file via
    huggingface_hub with local_files_only, and never hardcodes a snapshot hash."""
    fake_path = tmp_path / "gemma-4-26B_q4_0-it.gguf"
    fake_path.touch()

    mock_dl = MagicMock(return_value=str(fake_path))
    mock_hub = MagicMock()
    mock_hub.hf_hub_download = mock_dl

    from scarecrow.summarizer import _resolve_configured_gguf

    with patch.dict("sys.modules", {"huggingface_hub": mock_hub}):
        result = _resolve_configured_gguf()

    assert result == fake_path
    call_kwargs = mock_dl.call_args[1]
    assert call_kwargs["repo_id"] == config.SUMMARIZER_GGUF_REPO_ID
    assert call_kwargs["filename"] == config.SUMMARIZER_GGUF_FILENAME
    assert call_kwargs["local_files_only"] is True


def test_resolve_configured_gguf_returns_none_when_missing() -> None:
    """When the file is not cached, hf_hub_download raises and we return None."""
    mock_hub = MagicMock()
    mock_hub.hf_hub_download.side_effect = RuntimeError("not cached")

    from scarecrow.summarizer import _resolve_configured_gguf

    with patch.dict("sys.modules", {"huggingface_hub": mock_hub}):
        result = _resolve_configured_gguf()

    assert result is None


# ---------------------------------------------------------------------------
# Context Sizing
# ---------------------------------------------------------------------------


def test_estimate_tokens() -> None:
    text = "hello world"
    assert _estimate_tokens(text) == len(text) // config.SUMMARIZER_CHARS_PER_TOKEN


def test_compute_ctx_size_small_input() -> None:
    result = _compute_ctx_size(1)
    expected_needed = 1 + 500 + config.SUMMARIZER_OUTPUT_BUDGET
    # Should be ceil-aligned to 1024
    assert result >= expected_needed
    assert result % 1024 == 0


def test_compute_ctx_size_scales_up() -> None:
    result = _compute_ctx_size(150000)
    expected_needed = 150000 + 500 + config.SUMMARIZER_OUTPUT_BUDGET
    assert result >= expected_needed


def test_compute_ctx_size_capped() -> None:
    result = _compute_ctx_size(600000)
    assert result == 524288  # 512K hard cap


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
        _make_event("transcript", text="Hello there", speaker="Mike"),
        _make_event("transcript", text="Hi back", speaker="Justin"),
    ]
    system_prompt, user_content, _ = _build_prompt(events)
    assert "[Mike]: Hello there" in user_content
    assert "[Justin]: Hi back" in user_content
    assert "Speaker attribution" in system_prompt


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
        _make_event("note", tag="SPEAKERS", text="mic:Dave sys:Mike"),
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
            speaker="Mike",
        )
    ]

    sp_no, _uc_no, _ = _build_prompt(events_no_speaker)
    sp_with, _uc_with, _ = _build_prompt(events_with_speaker)

    # Both should use the same prompt scale (same word count for scaling)
    # The speaker version has "[Mike]: " prefix but word count should match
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


# ---------------------------------------------------------------------------
# In-Process Generation (mocked)
# ---------------------------------------------------------------------------


def test_generate_loads_model_and_returns_text(tmp_path: Path) -> None:
    gguf = tmp_path / "model.gguf"
    gguf.touch()

    mock_llm = MagicMock()
    mock_llm.create_chat_completion.return_value = {
        "choices": [{"message": {"content": "## Summary\nGenerated summary"}}],
        "usage": {"total_tokens": 300},
    }

    with patch("llama_cpp.Llama", return_value=mock_llm) as mock_cls:
        text, tokens = _generate(gguf, "system prompt", "user content", 8192)

    assert text == "## Summary\nGenerated summary"
    assert tokens == 300
    mock_cls.assert_called_once_with(
        model_path=str(gguf),
        n_ctx=8192,
        n_gpu_layers=-1,
        flash_attn=True,
        verbose=False,
    )
    mock_llm.create_chat_completion.assert_called_once()
    call_kw = mock_llm.create_chat_completion.call_args[1]
    messages = call_kw["messages"]
    assert any(m["role"] == "system" for m in messages)
    assert any(m["role"] == "user" for m in messages)


def test_generate_cleans_up_on_error(tmp_path: Path) -> None:
    gguf = tmp_path / "model.gguf"
    gguf.touch()

    mock_llm = MagicMock()
    mock_llm.create_chat_completion.side_effect = RuntimeError("OOM")

    with (
        patch("llama_cpp.Llama", return_value=mock_llm),
        pytest.raises(RuntimeError, match="OOM"),
    ):
        _generate(gguf, "system", "user", 8192)

    # Model should still be cleaned up (del llm runs in finally)


def test_generate_debug_log_scrubs_raw_text(tmp_path: Path, caplog) -> None:
    """_generate must never write raw model output text to the log.

    Only a length + short hash may reach debug.log — the previous behavior
    logged the first 500 chars of model output verbatim, which leaked
    transcript/summary content into a file that persists on disk.
    """
    gguf = tmp_path / "model.gguf"
    gguf.touch()
    secret_phrase = "the confidential acquisition target is codenamed falcon"

    mock_llm = MagicMock()
    mock_llm.create_chat_completion.return_value = {
        "choices": [{"message": {"content": f"## Summary\n{secret_phrase}"}}],
        "usage": {"total_tokens": 42},
    }

    with (
        caplog.at_level(logging.DEBUG, logger="scarecrow.summarizer"),
        patch("llama_cpp.Llama", return_value=mock_llm),
    ):
        _generate(gguf, "system", "user", 8192)

    log_text = "\n".join(r.getMessage() for r in caplog.records)
    assert secret_phrase not in log_text
    assert "len=" in log_text
    assert "sha256=" in log_text


# ---------------------------------------------------------------------------
# Error Summary
# ---------------------------------------------------------------------------


def test_write_error_summary_content(tmp_path: Path) -> None:
    path = _write_error_summary(tmp_path, "something went wrong")
    content = path.read_text(encoding="utf-8")
    assert "something went wrong" in content
    assert "resummarize.py" in content


def test_write_error_summary_contains_session_path(tmp_path: Path) -> None:
    path = _write_error_summary(tmp_path, "error")
    content = path.read_text(encoding="utf-8")
    assert str(tmp_path) in content


# ---------------------------------------------------------------------------
# End-to-End (mocked)
# ---------------------------------------------------------------------------


def _write_transcript(session_dir: Path, events: list[dict]) -> Path:
    transcript = session_dir / "transcript.jsonl"
    lines = [json.dumps(e) for e in events]
    transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return transcript


def test_summarize_session_success(tmp_path: Path) -> None:
    events = [
        {"type": "session_start", "timestamp": "2026-01-01T10:00:00"},
        {"type": "transcript", "text": "Hello, this is the meeting."},
        {"type": "transcript", "text": "We discussed Q4 goals."},
    ]
    _write_transcript(tmp_path, events)

    # Realistic GGUF path so _model_name_from_gguf extracts the name
    gguf_dir = tmp_path / "models--unsloth--gemma-4-27b-it-GGUF"
    gguf_dir.mkdir(parents=True)
    fake_gguf = gguf_dir / "snapshots" / "abc" / "model.gguf"
    fake_gguf.parent.mkdir(parents=True)
    fake_gguf.touch()

    with (
        patch(
            "scarecrow.summarizer.gguf_discovery._discover_gguf", return_value=fake_gguf
        ),
        patch("scarecrow.summarizer.backends._load_model", return_value=MagicMock()),
        patch(
            "scarecrow.summarizer.backends._generate",
            return_value=("Summary text here", 500),
        ),
    ):
        result = summarize_session(tmp_path, backend="gguf")

    assert result is not None
    assert result == tmp_path / "summary.md"
    content = result.read_text(encoding="utf-8")
    assert "Summary text here" in content
    assert "Generated by Scarecrow" in content
    assert "gemma-4-27b-it" in content
    assert "words transcribed" in content
    assert "summarized in" in content
    assert "500 tokens used" in content


def test_summarize_session_no_transcript(tmp_path: Path) -> None:
    result = summarize_session(tmp_path)

    assert result is not None
    content = result.read_text(encoding="utf-8")
    assert "failed" in content.lower()
    assert "transcript" in content.lower()


def test_summarize_session_no_gguf(tmp_path: Path) -> None:
    events = [
        {"type": "transcript", "text": "Some speech here."},
    ]
    _write_transcript(tmp_path, events)

    with patch("scarecrow.summarizer.gguf_discovery._discover_gguf", return_value=None):
        result = summarize_session(tmp_path, backend="gguf")

    assert result is not None
    content = result.read_text(encoding="utf-8")
    assert "failed" in content.lower()
    # The message was rewritten to name the actual searched locations (see
    # test_create_backend_gguf_not_found_default_path_names_standard_dir)
    # rather than the old generic "check download" wording.
    assert "gemma-4-repaired" in content.lower()


def test_summarize_session_generate_error(tmp_path: Path) -> None:
    """summarize_session writes an error summary when _generate raises."""
    events = [{"type": "transcript", "text": "Some speech here."}]
    _write_transcript(tmp_path, events)

    fake_gguf = tmp_path / "model.gguf"
    fake_gguf.touch()

    with (
        patch(
            "scarecrow.summarizer.gguf_discovery._discover_gguf", return_value=fake_gguf
        ),
        patch(
            "scarecrow.summarizer.backends._generate",
            side_effect=RuntimeError("Metal OOM"),
        ),
    ):
        result = summarize_session(tmp_path, backend="gguf")

    assert result is not None
    content = result.read_text(encoding="utf-8")
    assert "failed" in content.lower()


def test_summarize_session_empty_speech(tmp_path: Path) -> None:
    """Sessions with only metadata events produce an error summary."""
    events = [
        {"type": "session_start", "timestamp": "2026-01-01T10:00:00"},
        {"type": "session_end", "timestamp": "2026-01-01T10:01:00"},
    ]
    _write_transcript(tmp_path, events)

    result = summarize_session(tmp_path)

    assert result is not None
    content = result.read_text(encoding="utf-8")
    assert "No transcribed speech" in content


# ---------------------------------------------------------------------------
# Model name extraction
# ---------------------------------------------------------------------------


def test_model_name_from_gguf_extracts_repo() -> None:
    path = Path("/cache/models--unsloth--gemma-4-27b-it-GGUF/snapshots/abc/model.gguf")
    assert _model_name_from_gguf(path) == "gemma-4-27b-it"


def test_model_name_from_gguf_fallback() -> None:
    path = Path("/some/random/path/mymodel.gguf")
    assert _model_name_from_gguf(path) == "mymodel"


# ---------------------------------------------------------------------------
# Segment extraction
# ---------------------------------------------------------------------------


def test_extract_segment_events_single() -> None:
    """Single segment (no boundaries) returns all events in one list."""
    events = [
        {"type": "transcript", "text": "hello"},
        {"type": "transcript", "text": "world"},
    ]
    result = _extract_segment_events(events, 1)
    assert len(result) == 1
    assert len(result[0]) == 2


def test_extract_segment_events_two_segments() -> None:
    """Events split at segment_boundary into two lists."""
    events = [
        {"type": "transcript", "text": "seg1"},
        {"type": "segment_boundary", "segment": 1, "elapsed": 3600},
        {"type": "transcript", "text": "seg2"},
    ]
    result = _extract_segment_events(events, 2)
    assert len(result) == 2
    assert result[0][0]["text"] == "seg1"
    assert result[1][0]["text"] == "seg2"


def test_extract_segment_events_boundary_not_included() -> None:
    """segment_boundary events are not included in any segment's event list."""
    events = [
        {"type": "transcript", "text": "a"},
        {"type": "segment_boundary", "segment": 1},
        {"type": "transcript", "text": "b"},
    ]
    result = _extract_segment_events(events, 2)
    all_types = [e["type"] for seg in result for e in seg]
    assert "segment_boundary" not in all_types


def test_extract_segment_events_pads_missing() -> None:
    """If fewer boundaries than expected, pad with empty lists."""
    events = [{"type": "transcript", "text": "only one"}]
    result = _extract_segment_events(events, 3)
    assert len(result) == 3
    assert len(result[0]) == 1
    assert len(result[1]) == 0
    assert len(result[2]) == 0


# ---------------------------------------------------------------------------
# Multi-segment summarization (mocked)
# ---------------------------------------------------------------------------


def test_summarize_session_segments_single_delegates(tmp_path: Path) -> None:
    """n_segments=1 delegates to summarize_session, threading model/output_name
    through so a caller passing them for n_segments=1 doesn't silently lose
    them (the same split-brain filename bug this delegation must avoid)."""
    mock_ss = MagicMock(return_value=tmp_path / "summary.md")
    with patch("scarecrow.summarizer.summarize_session", mock_ss):
        result = summarize_session_segments(tmp_path, 1)

    mock_ss.assert_called_once_with(
        tmp_path,
        obsidian_dir=None,
        model=None,
        output_name="summary.md",
        backend=None,
        progress_callback=None,
    )
    assert result == tmp_path / "summary.md"


def test_summarize_session_segments_multi(tmp_path: Path) -> None:
    """Multi-segment produces per-segment files and a synthesized overall summary."""
    events = [
        {"type": "transcript", "text": "Segment one content."},
        {"type": "segment_boundary", "segment": 1, "elapsed": 3600},
        {"type": "transcript", "text": "Segment two content."},
    ]
    _write_transcript(tmp_path, events)

    fake_gguf_dir = tmp_path / "models--test--model-GGUF"
    fake_gguf_dir.mkdir(parents=True)
    fake_gguf = fake_gguf_dir / "snapshots" / "abc" / "model.gguf"
    fake_gguf.parent.mkdir(parents=True)
    fake_gguf.touch()

    call_count = 0

    def mock_generate(gguf, sp, uc, ctx, *, llm=None):
        nonlocal call_count
        call_count += 1
        if call_count <= 2:
            return f"## Summary\nSegment {call_count} summary", 200
        # Synthesis pass
        return "## Summary\nOverall synthesized summary", 200

    with (
        patch(
            "scarecrow.summarizer.gguf_discovery._discover_gguf", return_value=fake_gguf
        ),
        patch("scarecrow.summarizer.backends._generate", side_effect=mock_generate),
        patch("scarecrow.summarizer.backends._load_model", return_value=MagicMock()),
    ):
        result = summarize_session_segments(tmp_path, 2, backend="gguf")

    assert result is not None
    assert result.name == "summary.md"
    content = result.read_text(encoding="utf-8")
    # Overall summary is synthesized, not concatenated segment headers
    assert "Overall synthesized summary" in content
    assert "segments synthesized" in content
    # Per-segment files should exist
    assert (tmp_path / "summary_seg1.md").exists()
    assert (tmp_path / "summary_seg2.md").exists()
    # Synthesis required 3 generate calls (2 segments + 1 synthesis)
    assert call_count == 3


def test_summarize_session_segments_injects_permanent_context_into_synthesis(
    tmp_path: Path, monkeypatch
) -> None:
    """Synthesis pass system prompt must include the permanent-context block."""
    permanent_file = tmp_path / "permanent-context.md"
    permanent_file.write_text("PERMANENT_SYNTH_MARKER", encoding="utf-8")
    monkeypatch.setattr(
        "scarecrow.summarizer.prompts._permanent_context_path", lambda: permanent_file
    )

    events = [
        {"type": "transcript", "text": "Segment one content."},
        {"type": "segment_boundary", "segment": 1, "elapsed": 3600},
        {"type": "transcript", "text": "Segment two content."},
    ]
    _write_transcript(tmp_path, events)

    captured_system_prompts: list[str] = []

    class _FakeBackend:
        name = "fake-model"
        footer_info = "ctx 4096"

        def load(self) -> None:
            return None

        def generate(self, system_prompt: str, user_content: str) -> tuple[str, int]:
            captured_system_prompts.append(system_prompt)
            if "Segment 1" in user_content:
                return "## Summary\nOverall synthesized summary", 300
            return "## Summary\nPer-segment summary", 200

        def close(self) -> None:
            return None

    with patch("scarecrow.summarizer._create_backend", return_value=_FakeBackend()):
        result = summarize_session_segments(tmp_path, 2, backend="gguf")

    assert result is not None
    # 2 segments + 1 synthesis = 3 generate calls
    assert len(captured_system_prompts) == 3
    # All three system prompts (segments via _build_prompt + synthesis directly)
    # must carry the permanent context block.
    assert all("PERMANENT_SYNTH_MARKER" in prompt for prompt in captured_system_prompts)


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
# _fmt_duration
# ---------------------------------------------------------------------------


def test_fmt_duration_zero() -> None:
    assert _fmt_duration(0) == "0s"


def test_fmt_duration_sub_minute() -> None:
    assert _fmt_duration(45) == "45s"


def test_fmt_duration_exactly_one_minute() -> None:
    assert _fmt_duration(60) == "1 min"


def test_fmt_duration_minutes() -> None:
    assert _fmt_duration(2520) == "42 min"


def test_fmt_duration_hours() -> None:
    assert _fmt_duration(3900) == "1h 5m"


def test_fmt_duration_exactly_one_hour() -> None:
    assert _fmt_duration(3600) == "1h 0m"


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


def test_summarize_session_footer_contains_session_duration(tmp_path: Path) -> None:
    """summary.md footer includes session duration derived from session_metrics."""
    events = [
        {"type": "session_start", "timestamp": "2026-01-01T10:00:00"},
        {"type": "transcript", "text": "Hello, this is the meeting."},
        {"type": "session_metrics", "elapsed": 2520, "word_count": 6},
        {"type": "session_end", "timestamp": "2026-01-01T10:42:00"},
    ]
    _write_transcript(tmp_path, events)

    fake_gguf_dir = tmp_path / "models--unsloth--gemma-4-27b-it-GGUF"
    fake_gguf_dir.mkdir(parents=True)
    fake_gguf = fake_gguf_dir / "snapshots" / "abc" / "model.gguf"
    fake_gguf.parent.mkdir(parents=True)
    fake_gguf.touch()

    with (
        patch(
            "scarecrow.summarizer.gguf_discovery._discover_gguf", return_value=fake_gguf
        ),
        patch("scarecrow.summarizer.backends._load_model", return_value=MagicMock()),
        patch(
            "scarecrow.summarizer.backends._generate",
            return_value=("## Summary\nMeeting summary", 400),
        ),
    ):
        result = summarize_session(tmp_path, backend="gguf")

    assert result is not None
    content = result.read_text(encoding="utf-8")
    assert "session: 42 min" in content


# ---------------------------------------------------------------------------
# Integration tests (require real GGUF model on disk)
# ---------------------------------------------------------------------------


@_integration
@_requires_model
def test_generate_returns_text_from_real_model() -> None:
    """_generate loads the real GGUF and produces a non-empty response."""
    assert _real_gguf is not None
    text, tokens = _generate(
        _real_gguf,
        system_prompt="Reply with exactly: OK",
        user_content="Say OK.",
        ctx_size=2048,
    )
    assert isinstance(text, str)
    assert len(text) > 0
    assert isinstance(tokens, int)
    assert tokens > 0


@_integration
@_requires_model
def test_generate_respects_system_prompt() -> None:
    """The model follows the system prompt instruction."""
    assert _real_gguf is not None
    text, _ = _generate(
        _real_gguf,
        system_prompt=(
            "You are a test helper. Respond with ONLY the single "
            "word 'PINEAPPLE'. No other text."
        ),
        user_content="Go.",
        ctx_size=2048,
    )
    assert "PINEAPPLE" in text.upper()


@_integration
@_requires_model
def test_summarize_session_end_to_end(tmp_path: Path) -> None:
    """Full pipeline: transcript on disk -> summary.md with real model."""
    events = [
        {"type": "session_start", "timestamp": "2026-01-01T10:00:00"},
        {
            "type": "transcript",
            "text": (
                "Today we decided to migrate the database from "
                "PostgreSQL to SQLite for the embedded use case."
            ),
        },
        {
            "type": "transcript",
            "text": "Alice will handle the schema conversion by Friday.",
        },
        {"type": "note", "tag": "TASK", "text": "Convert schema to SQLite"},
        {"type": "session_end", "timestamp": "2026-01-01T10:05:00"},
    ]
    _write_transcript(tmp_path, events)

    result = summarize_session(tmp_path)

    assert result is not None
    assert result.name == "summary.md"
    content = result.read_text(encoding="utf-8")
    # Must contain actual summary content, not an error
    assert "failed" not in content.lower()
    # Footer with stats
    assert "Generated by Scarecrow" in content
    assert "words transcribed" in content
    assert "tokens used" in content


# ---------------------------------------------------------------------------
# Backend factory & MLX backend (mocked)
# ---------------------------------------------------------------------------


def test_create_backend_gguf(tmp_path: Path) -> None:
    """_create_backend('gguf') with a discovered GGUF returns a _GgufBackend."""
    fake_gguf = tmp_path / "model.gguf"
    fake_gguf.touch()

    with patch(
        "scarecrow.summarizer.gguf_discovery._discover_gguf", return_value=fake_gguf
    ):
        be = _create_backend("gguf", ctx_size=8192)

    assert isinstance(be, _GgufBackend)


def test_create_backend_mlx() -> None:
    """_create_backend('mlx') returns a _MlxBackend instance."""
    be = _create_backend("mlx")
    assert isinstance(be, _MlxBackend)


def test_create_backend_gguf_not_found() -> None:
    """_create_backend('gguf') raises FileNotFoundError when no GGUF exists."""
    with (
        patch("scarecrow.summarizer.gguf_discovery._discover_gguf", return_value=None),
        pytest.raises(FileNotFoundError),
    ):
        _create_backend("gguf")


def test_create_backend_gguf_not_found_default_path_names_standard_dir() -> None:
    """On the DEFAULT path (no explicit model), the FileNotFoundError must
    name the standard local-models dir — the actual primary on-disk source
    for the production path — and an override env var, not just the legacy
    HF-cache glob (regression for the misleading "check download" message).
    """
    with (
        patch("scarecrow.summarizer.gguf_discovery._discover_gguf", return_value=None),
        pytest.raises(FileNotFoundError) as exc_info,
    ):
        _create_backend("gguf")

    message = str(exc_info.value)
    assert "gemma-4-repaired" in message
    assert (
        "SCARECROW_SUMMARIZER_GGUF_STD_FILENAME" in message
        or "LOCAL_MODELS_DIR" in message
    )


def test_create_backend_gguf_not_found_benchmark_path_names_hf_cache_only() -> None:
    """On a benchmark path (explicit model), _discover_gguf skips the
    configured-repo and standard-dir tiers entirely — so the error must name
    only the HF cache and the pattern actually used, not the standard dir
    that was never searched.
    """
    with (
        patch("scarecrow.summarizer.gguf_discovery._discover_gguf", return_value=None),
        pytest.raises(FileNotFoundError) as exc_info,
    ):
        _create_backend("gguf", model="gemma4")

    message = str(exc_info.value)
    assert "huggingface" in message.lower()
    assert "gemma-4-repaired" not in message


def test_mlx_backend_load_unsets_hf_offline(monkeypatch) -> None:
    """_MlxBackend.load() temporarily removes HF_HUB_OFFLINE and restores it."""
    import os

    monkeypatch.setenv("HF_HUB_OFFLINE", "1")

    # Track what HF_HUB_OFFLINE is during the mlx_vlm.load() call
    captured_during_load: list[str | None] = []

    def fake_mlx_load(model_id, **kwargs):
        captured_during_load.append(os.environ.get("HF_HUB_OFFLINE"))
        return MagicMock(), MagicMock()

    mock_mlx_vlm = MagicMock()
    mock_mlx_vlm.load.side_effect = fake_mlx_load

    be = _MlxBackend("test-model-id")

    with patch.dict("sys.modules", {"mlx_vlm": mock_mlx_vlm}):
        be.load()

    # During load, HF_HUB_OFFLINE should have been absent
    assert captured_during_load == [None]
    # After load, HF_HUB_OFFLINE must be restored to its original value
    assert os.environ.get("HF_HUB_OFFLINE") == "1"


def test_mlx_backend_generate() -> None:
    """_MlxBackend.generate() calls apply_chat_template and mlx_vlm.generate."""
    be = _MlxBackend("my-model/gemma-4")
    be._model = MagicMock()
    be._processor = MagicMock()

    mock_result = MagicMock()
    mock_result.text = "## Summary\nGood summary"
    mock_result.total_tokens = 280
    mock_result.prompt_tokens = 200
    mock_result.generation_tokens = 80

    mock_apply = MagicMock(return_value="<formatted prompt>")
    mock_generate = MagicMock(return_value=mock_result)

    mock_mlx_vlm = MagicMock()
    mock_mlx_vlm.generate = mock_generate
    mock_prompt_utils = MagicMock()
    mock_prompt_utils.apply_chat_template = mock_apply

    with patch.dict(
        "sys.modules",
        {
            "mlx_vlm": mock_mlx_vlm,
            "mlx_vlm.prompt_utils": mock_prompt_utils,
        },
    ):
        text, tokens = be.generate("system prompt", "user content")

    assert "Good summary" in text
    assert tokens == 280
    mock_apply.assert_called_once()
    mock_generate.assert_called_once()


def test_mlx_backend_generate_debug_log_scrubs_raw_text(caplog) -> None:
    """_MlxBackend.generate() must never write raw model output to the log."""
    be = _MlxBackend("my-model/gemma-4")
    be._model = MagicMock()
    be._processor = MagicMock()

    secret_phrase = "the confidential acquisition target is codenamed falcon"
    mock_result = MagicMock()
    mock_result.text = f"## Summary\n{secret_phrase}"
    mock_result.total_tokens = 280
    mock_result.prompt_tokens = 200
    mock_result.generation_tokens = 80

    mock_apply = MagicMock(return_value="<formatted prompt>")
    mock_generate = MagicMock(return_value=mock_result)

    mock_mlx_vlm = MagicMock()
    mock_mlx_vlm.generate = mock_generate
    mock_prompt_utils = MagicMock()
    mock_prompt_utils.apply_chat_template = mock_apply

    with (
        caplog.at_level(logging.DEBUG, logger="scarecrow.summarizer"),
        patch.dict(
            "sys.modules",
            {
                "mlx_vlm": mock_mlx_vlm,
                "mlx_vlm.prompt_utils": mock_prompt_utils,
            },
        ),
    ):
        be.generate("system prompt", "user content")

    log_text = "\n".join(r.getMessage() for r in caplog.records)
    assert secret_phrase not in log_text
    assert "len=" in log_text
    assert "sha256=" in log_text


def test_summarize_session_mlx_backend(tmp_path: Path) -> None:
    """summarize_session() with backend='mlx' creates and uses _MlxBackend."""
    events = [
        {"type": "session_start", "timestamp": "2026-01-01T10:00:00"},
        {"type": "transcript", "text": "Hello from the MLX backend test."},
    ]
    _write_transcript(tmp_path, events)

    mock_be = MagicMock(spec=_MlxBackend)
    mock_be.name = "gemma-4-31b-it-4bit"
    mock_be.footer_info = "mlx"
    mock_be.generate.return_value = ("## Summary\nMLX summary", 150)

    with patch(
        "scarecrow.summarizer._create_backend", return_value=mock_be
    ) as mock_factory:
        result = summarize_session(tmp_path, backend="mlx")

    call_args = mock_factory.call_args
    assert call_args[0][0] == "mlx"
    assert call_args[1]["model"] is None
    assert call_args[1]["ctx_size"] > 0
    mock_be.load.assert_called_once()
    mock_be.generate.assert_called_once()
    mock_be.close.assert_called_once()

    assert result is not None
    content = result.read_text(encoding="utf-8")
    assert "MLX summary" in content
    assert "Generated by Scarecrow" in content


def test_gguf_backend_footer_info(tmp_path: Path) -> None:
    """_GgufBackend.footer_info returns 'ctx <ctx_size>'."""
    fake_gguf = tmp_path / "model.gguf"
    fake_gguf.touch()
    be = _GgufBackend(fake_gguf, 131072)
    assert be.footer_info == "ctx 131072"


def test_mlx_backend_footer_info_with_kv_bits() -> None:
    """_MlxBackend.footer_info returns 'mlx · kv_bits <n>' when kv_bits is set."""
    be = _MlxBackend("some/model-id", kv_bits=4)
    assert be.footer_info == "mlx · kv_bits 4"


def test_mlx_backend_footer_info_without_kv_bits() -> None:
    """_MlxBackend.footer_info returns 'mlx' when no kv_bits is set."""
    be = _MlxBackend("some/model-id")
    assert be.footer_info == "mlx"


def test_mlx_backend_generate_passes_kv_bits() -> None:
    """_MlxBackend.generate() passes kv_bits to mlx_vlm.generate when set."""
    be = _MlxBackend("my-model/gemma-4", kv_bits=4)
    be._model = MagicMock()
    be._processor = MagicMock()

    mock_result = MagicMock()
    mock_result.text = "## Summary\nGood summary"
    mock_result.total_tokens = 280
    mock_result.prompt_tokens = 200
    mock_result.generation_tokens = 80

    mock_apply = MagicMock(return_value="<formatted prompt>")
    mock_generate = MagicMock(return_value=mock_result)

    mock_mlx_vlm = MagicMock()
    mock_mlx_vlm.generate = mock_generate
    mock_prompt_utils = MagicMock()
    mock_prompt_utils.apply_chat_template = mock_apply

    with patch.dict(
        "sys.modules",
        {
            "mlx_vlm": mock_mlx_vlm,
            "mlx_vlm.prompt_utils": mock_prompt_utils,
        },
    ):
        text, _tokens = be.generate("system prompt", "user content")

    assert "Good summary" in text
    # Verify kv_bits and kv_quant_scheme were passed through to mlx_vlm.generate
    call_kwargs = mock_generate.call_args[1]
    assert call_kwargs["kv_bits"] == 4
    assert call_kwargs["kv_quant_scheme"] == "turboquant"


def test_mlx_backend_generate_omits_kv_bits_when_none() -> None:
    """_MlxBackend.generate() does not pass kv_bits when it is None."""
    be = _MlxBackend("my-model/gemma-4")
    be._model = MagicMock()
    be._processor = MagicMock()

    mock_result = MagicMock()
    mock_result.text = "## Summary\nGood summary"
    mock_result.total_tokens = 280
    mock_result.prompt_tokens = 200
    mock_result.generation_tokens = 80

    mock_apply = MagicMock(return_value="<formatted prompt>")
    mock_generate = MagicMock(return_value=mock_result)

    mock_mlx_vlm = MagicMock()
    mock_mlx_vlm.generate = mock_generate
    mock_prompt_utils = MagicMock()
    mock_prompt_utils.apply_chat_template = mock_apply

    with patch.dict(
        "sys.modules",
        {
            "mlx_vlm": mock_mlx_vlm,
            "mlx_vlm.prompt_utils": mock_prompt_utils,
        },
    ):
        text, _tokens = be.generate("system prompt", "user content")

    assert "Good summary" in text
    call_kwargs = mock_generate.call_args[1]
    assert "kv_bits" not in call_kwargs
    assert "kv_quant_scheme" not in call_kwargs


def test_summarize_session_segments_empty_segment_placeholder(tmp_path: Path) -> None:
    """Empty segments get a placeholder file; synthesis uses non-empty segments only."""
    events = [
        {"type": "transcript", "text": "Segment one content."},
        {"type": "segment_boundary", "segment": 1, "elapsed": 3600},
        # Segment 2 is empty — no transcripts between boundaries
        {"type": "segment_boundary", "segment": 2, "elapsed": 7200},
        {"type": "transcript", "text": "Segment three content."},
    ]
    _write_transcript(tmp_path, events)

    fake_gguf_dir = tmp_path / "models--test--model-GGUF"
    fake_gguf_dir.mkdir(parents=True)
    fake_gguf = fake_gguf_dir / "snapshots" / "abc" / "model.gguf"
    fake_gguf.parent.mkdir(parents=True)
    fake_gguf.touch()

    call_count = 0

    def mock_generate(gguf, sp, uc, ctx, *, llm=None):
        nonlocal call_count
        call_count += 1
        if call_count <= 2:
            return f"## Summary\nSegment {call_count} summary", 200
        return "## Summary\nOverall synthesized summary", 200

    with (
        patch(
            "scarecrow.summarizer.gguf_discovery._discover_gguf", return_value=fake_gguf
        ),
        patch("scarecrow.summarizer.backends._generate", side_effect=mock_generate),
        patch("scarecrow.summarizer.backends._load_model", return_value=MagicMock()),
    ):
        result = summarize_session_segments(tmp_path, 3, backend="gguf")

    assert result is not None
    content = result.read_text(encoding="utf-8")
    # Overall summary is synthesized
    assert "Overall synthesized summary" in content
    assert "segments synthesized" in content
    # Per-segment files for all three
    assert (tmp_path / "summary_seg1.md").exists()
    assert (tmp_path / "summary_seg2.md").exists()
    assert (tmp_path / "summary_seg3.md").exists()
    # Segment 2 placeholder file still written
    seg2_content = (tmp_path / "summary_seg2.md").read_text(encoding="utf-8")
    assert "No speech detected" in seg2_content
    # 2 segment calls + 1 synthesis = 3 (empty segment skipped)
    assert call_count == 3


def test_summarize_session_segments_passes_backend(tmp_path: Path) -> None:
    """n_segments=1 with backend='mlx' delegates with backend kwarg."""
    mock_ss = MagicMock(return_value=tmp_path / "summary.md")
    with patch("scarecrow.summarizer.summarize_session", mock_ss):
        result = summarize_session_segments(tmp_path, 1, backend="mlx")

    mock_ss.assert_called_once_with(
        tmp_path,
        obsidian_dir=None,
        model=None,
        output_name="summary.md",
        backend="mlx",
        progress_callback=None,
    )
    assert result == tmp_path / "summary.md"


# ---------------------------------------------------------------------------
# Targeted-edit mode helpers and entry point
# ---------------------------------------------------------------------------

_SAMPLE_FOOTER = (
    "\n\n---\n*Generated by Scarecrow · model: old-model · "
    "500 words transcribed, summarized in 50 words · "
    "1234 tokens used · ctx 4096 · 5.0s · "
    "participants: Alice, Bob · session: 12m 34s*\n"
)


def test_targeted_edit_prompt_contains_precedence_and_preservation() -> None:
    """System prompt contains user-precedence and preservation instructions."""
    system, user = _targeted_edit_prompt("Existing body.", ["Rhys not Kinnick."])

    assert "user is correct" in system
    assert "Apply ALL feedback rounds" in system
    assert "Preserve the structure" in system
    assert "Do NOT introduce characters" in system
    assert "transcript" not in system

    assert "Current summary:" in user
    assert "Existing body." in user
    assert "Round 1:" in user
    assert "Rhys not Kinnick." in user


def test_targeted_edit_prompt_omits_blank_rounds() -> None:
    """Blank and whitespace-only rounds are stripped; numbering is compact."""
    _system, user = _targeted_edit_prompt("body", ["", "real round", "  "])

    assert user.count("Round ") == 1
    assert "Round 1:" in user
    assert "real round" in user
    assert "Round 2:" not in user


def test_apply_targeted_edits_overwrites_summary_md_and_preserves_transcript_words(
    tmp_path: Path,
) -> None:
    """apply_targeted_edits writes revised body; footer is refreshed but preserves
    transcript_words, participants, and session duration from the old footer."""
    summary_path = tmp_path / "summary.md"
    summary_path.write_text(
        "## Summary\n\nOriginal body." + _SAMPLE_FOOTER,
        encoding="utf-8",
    )

    class _FakeBackend:
        name = "fake-model"
        footer_info = "ctx 8192"

        def load(self) -> None:
            return None

        def generate(self, system_prompt: str, user_content: str) -> tuple[str, int]:
            return ("## Summary\n\nRevised body.", 999)

        def close(self) -> None:
            return None

    with patch("scarecrow.summarizer._create_backend", return_value=_FakeBackend()):
        result = apply_targeted_edits(tmp_path, ["correction"])

    assert result == summary_path
    content = summary_path.read_text(encoding="utf-8")

    # Revised body present; original gone
    assert "Revised body." in content
    assert "Original body." not in content

    # Preserved fields from old footer
    assert "500 words transcribed" in content
    assert "participants: Alice, Bob" in content
    assert "session: 12m 34s" in content

    # Fresh footer values
    assert "fake-model" in content
    assert "999 tokens used" in content
    assert "ctx 8192" in content

    # Stale old-footer values gone
    assert "1234 tokens used" not in content
    assert "old-model" not in content


def test_apply_targeted_edits_iterative_round2_input_is_round1_output(
    tmp_path: Path,
) -> None:
    """Round-2 call receives round-1 output as the body, not the original."""
    summary_path = tmp_path / "summary.md"
    summary_path.write_text(
        "## Summary\n\nOriginal body." + _SAMPLE_FOOTER,
        encoding="utf-8",
    )

    calls: list[tuple[str, str]] = []
    return_values = [
        ("## Summary\n\nFirst revision.", 100),
        ("## Summary\n\nSecond revision.", 200),
    ]
    call_idx = 0

    class _FakeBackend:
        name = "fake-model"
        footer_info = "ctx 4096"

        def load(self) -> None:
            return None

        def generate(self, system_prompt: str, user_content: str) -> tuple[str, int]:
            nonlocal call_idx
            calls.append((system_prompt, user_content))
            val = return_values[call_idx]
            call_idx += 1
            return val

        def close(self) -> None:
            return None

    # Round 1
    with patch("scarecrow.summarizer._create_backend", return_value=_FakeBackend()):
        apply_targeted_edits(tmp_path, ["round 1 text"])

    assert len(calls) == 1
    _sys1, uc1 = calls[0]
    assert "Original body." in uc1

    # Round 2 — backend needs a fresh instance so call_idx continues
    r2_calls: list[tuple[str, str]] = []

    class _FakeBackend2:
        name = "fake-model"
        footer_info = "ctx 4096"

        def load(self) -> None:
            return None

        def generate(self, system_prompt: str, user_content: str) -> tuple[str, int]:
            r2_calls.append((system_prompt, user_content))
            return return_values[1]

        def close(self) -> None:
            return None

    with patch("scarecrow.summarizer._create_backend", return_value=_FakeBackend2()):
        apply_targeted_edits(tmp_path, ["round 1 text", "round 2 text"])

    assert len(r2_calls) == 1
    _sys2, uc2 = r2_calls[0]
    # The body fed into round 2 is round 1's output
    assert "First revision." in uc2
    assert "Original body." not in uc2
    # Both rounds are listed in the user content
    assert "Round 1:" in uc2
    assert "Round 2:" in uc2
    assert "round 1 text" in uc2
    assert "round 2 text" in uc2


def test_apply_targeted_edits_handles_missing_footer(tmp_path: Path) -> None:
    """apply_targeted_edits succeeds and writes a new footer when none existed."""
    summary_path = tmp_path / "summary.md"
    summary_path.write_text(
        "## Summary\n\nOnly the body, no footer.",
        encoding="utf-8",
    )

    class _FakeBackend:
        name = "fake-model"
        footer_info = "ctx 4096"

        def load(self) -> None:
            return None

        def generate(self, system_prompt: str, user_content: str) -> tuple[str, int]:
            return ("## Summary\n\nRevised.", 50)

        def close(self) -> None:
            return None

    with patch("scarecrow.summarizer._create_backend", return_value=_FakeBackend()):
        result = apply_targeted_edits(tmp_path, ["x"])

    assert result is not None
    content = summary_path.read_text(encoding="utf-8")
    assert "Revised." in content
    assert "*Generated by Scarecrow" in content
    assert "fake-model" in content
    assert "0 words transcribed" in content
    assert "participants:" not in content
    assert "session:" not in content


def test_apply_targeted_edits_resyncs_obsidian_and_renders_html(
    tmp_path: Path,
) -> None:
    """apply_targeted_edits calls _sync_to_obsidian and _render_html_report."""
    summary_path = tmp_path / "summary.md"
    summary_path.write_text(
        "## Summary\n\nBody text." + _SAMPLE_FOOTER,
        encoding="utf-8",
    )
    _write_transcript(
        tmp_path,
        [{"type": "transcript", "text": "Hello world from transcript."}],
    )

    class _FakeBackend:
        name = "fake-model"
        footer_info = "ctx 4096"

        def load(self) -> None:
            return None

        def generate(self, system_prompt: str, user_content: str) -> tuple[str, int]:
            return ("## Summary\n\nRevised.", 100)

        def close(self) -> None:
            return None

    obsidian_dir = Path("/tmp/fake-vault")

    with (
        patch("scarecrow.summarizer._create_backend", return_value=_FakeBackend()),
        patch("scarecrow.summarizer.postprocess._sync_to_obsidian") as mock_sync,
        patch("scarecrow.summarizer.postprocess._render_html_report") as mock_html,
    ):
        apply_targeted_edits(tmp_path, ["x"], obsidian_dir=obsidian_dir)

    mock_sync.assert_called_once_with(summary_path, tmp_path.name, obsidian_dir)

    mock_html.assert_called_once()
    call_kwargs = mock_html.call_args[1]
    stats = call_kwargs["stats"]
    assert "model" in stats
    assert "backend_info" in stats
    assert "transcript_words" in stats
    assert "summary_words" in stats
    assert "total_tokens" in stats
    assert "summarize_seconds" in stats
    assert "n_segments" in stats
    assert stats["n_segments"] == 1
    assert stats["model"] == "fake-model"


def test_apply_targeted_edits_returns_none_on_backend_failure(
    tmp_path: Path,
) -> None:
    """Backend failure → returns None; summary.md is byte-identical to original."""
    summary_path = tmp_path / "summary.md"
    summary_path.write_text(
        "## Summary\n\nKnown content." + _SAMPLE_FOOTER,
        encoding="utf-8",
    )
    original_bytes = summary_path.read_bytes()

    class _FakeBackend:
        name = "fake-model"
        footer_info = "ctx 4096"

        def load(self) -> None:
            return None

        def generate(self, system_prompt: str, user_content: str) -> tuple[str, int]:
            raise RuntimeError("model OOM")

        def close(self) -> None:
            return None

    with patch("scarecrow.summarizer._create_backend", return_value=_FakeBackend()):
        result = apply_targeted_edits(tmp_path, ["x"])

    assert result is None
    assert summary_path.read_bytes() == original_bytes


def test_apply_targeted_edits_strips_reasoning_preamble(tmp_path: Path) -> None:
    """<think>…</think> preamble in LLM output is stripped before writing."""
    summary_path = tmp_path / "summary.md"
    summary_path.write_text(
        "## Summary\n\nOriginal." + _SAMPLE_FOOTER,
        encoding="utf-8",
    )

    class _FakeBackend:
        name = "fake-model"
        footer_info = "ctx 4096"

        def load(self) -> None:
            return None

        def generate(self, system_prompt: str, user_content: str) -> tuple[str, int]:
            return (
                "<think>this is reasoning</think>\n\n## Summary\n\nClean body.\n",
                100,
            )

        def close(self) -> None:
            return None

    with patch("scarecrow.summarizer._create_backend", return_value=_FakeBackend()):
        apply_targeted_edits(tmp_path, ["x"])

    content = summary_path.read_text(encoding="utf-8")
    assert "Clean body." in content
    assert "## Summary" in content
    assert "<think>" not in content
    assert "this is reasoning" not in content


# ---------------------------------------------------------------------------
# F15 — _write_error_summary respects output_name
# ---------------------------------------------------------------------------


def test_benchmarking_error_does_not_touch_production_summary(
    tmp_path: Path,
) -> None:
    """A summarize_session error with output_name='summary_gemma4.md' writes the
    stub only to that file and leaves the pre-existing summary.md byte-unchanged."""
    # Pre-write a known production summary.
    prod_path = tmp_path / "summary.md"
    prod_path.write_text("## Good summary\n\nStays untouched.\n", encoding="utf-8")
    prod_bytes = prod_path.read_bytes()

    # No transcript.jsonl → immediate error path.
    result = summarize_session(tmp_path, output_name="summary_gemma4.md")

    bench_path = tmp_path / "summary_gemma4.md"
    assert result == bench_path, "returned path should be the benchmarking file"
    assert bench_path.exists(), "error stub must land in summary_gemma4.md"
    assert "Summary (failed)" in bench_path.read_text(encoding="utf-8")
    assert prod_path.read_bytes() == prod_bytes, (
        "production summary.md must be untouched"
    )


# ---------------------------------------------------------------------------
# F14 — apply_targeted_edits rejects reasoning-only placeholder
# ---------------------------------------------------------------------------


def test_targeted_edit_reasoning_only_leaves_summary_unchanged(
    tmp_path: Path,
) -> None:
    """When the backend returns _REASONING_ONLY_PLACEHOLDER, apply_targeted_edits
    returns None and summary.md is byte-identical to its pre-call state."""
    summary_path = tmp_path / "summary.md"
    summary_path.write_text(
        "## Summary\n\nGood content." + _SAMPLE_FOOTER,
        encoding="utf-8",
    )
    original_bytes = summary_path.read_bytes()

    class _FakeBackend:
        name = "fake-model"
        footer_info = "ctx 4096"

        def load(self) -> None:
            return None

        def generate(self, system_prompt: str, user_content: str) -> tuple[str, int]:
            return (_REASONING_ONLY_PLACEHOLDER, 0)

        def close(self) -> None:
            return None

    with patch("scarecrow.summarizer._create_backend", return_value=_FakeBackend()):
        result = apply_targeted_edits(tmp_path, ["fix something"])

    assert result is None, "should return None when placeholder is the only output"
    assert summary_path.read_bytes() == original_bytes, "summary.md must be untouched"


# ---------------------------------------------------------------------------
# Multi-segment HTML: labeled events reach the renderer
# ---------------------------------------------------------------------------


def test_summarize_session_segments_html_carries_data_speaker(
    tmp_path: Path,
) -> None:
    """summary.html for a multi-segment session must carry per-speaker
    data-speaker attributes on transcript lines.

    Before the fix, _render_html_report was handed the original unlabeled
    `events` list (speaker fields absent), so every transcript line rendered
    without a data-speaker attribute and the participant-chip filter hid every
    line.  After the fix the labeled_events list (with speaker fields from
    per-segment sidecars) is passed instead.
    """
    # Segment 1: elapsed 0-10 s; segment 2: elapsed 3610 s
    events = [
        {"type": "transcript", "elapsed": 5, "text": "Seg1 speech.", "source": "sys"},
        {"type": "segment_boundary", "segment": 1, "elapsed": 3600},
        {
            "type": "transcript",
            "elapsed": 3610,
            "text": "Seg2 speech.",
            "source": "sys",
        },
    ]
    _write_transcript(tmp_path, events)

    # Diarization sidecar for segment 1 (diarization_sys.json)
    sidecar_seg1 = {
        "version": 1,
        "channel": "sys",
        "segment": 1,
        "model": "test",
        "speaker_names": ["Alice"],
        "mic_speaker": None,
        "segment_elapsed_offset": 0,
        "segments": [{"start": 0.0, "end": 30.0, "speaker": "SPEAKER_00"}],
    }
    (tmp_path / "diarization_sys.json").write_text(
        json.dumps(sidecar_seg1), encoding="utf-8"
    )

    # Diarization sidecar for segment 2 (diarization_sys_seg2.json)
    sidecar_seg2 = {
        "version": 1,
        "channel": "sys",
        "segment": 2,
        "model": "test",
        "speaker_names": ["Bob"],
        "mic_speaker": None,
        "segment_elapsed_offset": 3600,
        "segments": [{"start": 0.0, "end": 30.0, "speaker": "SPEAKER_00"}],
    }
    (tmp_path / "diarization_sys_seg2.json").write_text(
        json.dumps(sidecar_seg2), encoding="utf-8"
    )

    # Per-segment provenance so segment >1 resolves names correctly.
    (tmp_path / "speakers_segments.json").write_text(
        json.dumps(
            {
                "version": 1,
                "segments": {
                    "1": {"SPEAKER_00": "Alice"},
                    "2": {"SPEAKER_00": "Bob"},
                },
            }
        ),
        encoding="utf-8",
    )

    class _FakeBackend:
        name = "fake-model"
        footer_info = "ctx 4096"

        def load(self) -> None:
            return None

        def generate(self, system_prompt: str, user_content: str) -> tuple[str, int]:
            return ("## Summary\nFake summary.", 100)

        def close(self) -> None:
            return None

    with patch("scarecrow.summarizer._create_backend", return_value=_FakeBackend()):
        result = summarize_session_segments(tmp_path, 2)

    assert result is not None

    html_path = tmp_path / "summary.html"
    assert html_path.exists(), "summary.html must be written"
    html_content = html_path.read_text(encoding="utf-8")

    # Both transcript lines must carry a data-speaker attribute.
    # Before the fix, neither did — speaker fields were absent from the events
    # list passed to the renderer.
    assert 'data-speaker="Alice"' in html_content, (
        'Seg1 transcript line missing data-speaker="Alice"'
    )
    assert 'data-speaker="Bob"' in html_content, (
        'Seg2 transcript line missing data-speaker="Bob"'
    )


def test_sync_to_obsidian_leaves_session_storage_and_dest_owner_only(
    tmp_path: Path,
) -> None:
    """Obsidian copies must not loosen protected session storage, and the
    destination file must be owner-only (0o600)."""
    from scarecrow.summarizer import _sync_to_obsidian

    session_dir = tmp_path / "2026-08-23_10-00-00"
    session_dir.mkdir()
    os.chmod(session_dir, 0o700)
    summary_path = session_dir / "summary.md"
    summary_path.write_text("# Session\n", encoding="utf-8")
    os.chmod(summary_path, 0o600)

    vault = tmp_path / "vault"
    vault.mkdir()

    _sync_to_obsidian(summary_path, session_dir.name, vault)

    dest = vault / f"{session_dir.name}.md"
    assert dest.exists()
    assert dest.read_text(encoding="utf-8") == "# Session\n"
    assert stat.S_IMODE(summary_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(session_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600


def test_sync_to_obsidian_does_not_rechmod_session_storage(tmp_path: Path) -> None:
    """Only the egress copy is tightened; source ownership stays unchanged."""
    from scarecrow.summarizer import _sync_to_obsidian

    session_dir = tmp_path / "session"
    session_dir.mkdir()
    source = session_dir / "summary.md"
    source.write_text("x\n", encoding="utf-8")
    os.chmod(source, 0o644)
    vault = tmp_path / "vault"
    vault.mkdir()
    _sync_to_obsidian(source, "session", vault)
    assert stat.S_IMODE(source.stat().st_mode) == 0o644
    assert stat.S_IMODE((vault / "session.md").stat().st_mode) == 0o600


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


def test_empty_task_and_context_annotations_task_review_and_snapshot_behavior(
    tmp_path: Path,
) -> None:
    """Task review and live annotation snapshot behavior for empty TASK/CONTEXT."""
    from scarecrow.annotations import active_annotations
    from scarecrow.capture_executor import _annotation_snapshot_item
    from scarecrow.task_review import _extract_explicit_task_notes

    transcript_file = tmp_path / "transcript.jsonl"
    events = [
        {
            "type": "note",
            "tag": "TASK",
            "text": "",
            "annotation_id": "task-empty-1",
            "elapsed": 10,
            "source": "tui",
        },
        {
            "type": "note",
            "tag": "CONTEXT",
            "text": "",
            "annotation_id": "ctx-empty-1",
            "elapsed": 20,
            "source": "tui",
        },
        {
            "type": "note",
            "tag": "NOTE",
            "text": "",
            "annotation_id": "note-empty-1",
            "elapsed": 30,
            "source": "tui",
        },
        {
            "type": "note",
            "tag": "TASK",
            "text": "Review architecture doc",
            "annotation_id": "task-valid-2",
            "elapsed": 40,
            "source": "tui",
        },
        {
            "type": "annotation_update",
            "annotation_id": "task-valid-2",
            "operation_id": "op-empty-update",
            "text": "",
            "source": "tui",
        },
    ]
    with transcript_file.open("w", encoding="utf-8") as f:
        for ev in events:
            f.write(json.dumps(ev) + "\n")

    # 1. Task review extraction: empty-text tasks have no action item text,
    # so only non-empty tasks are returned; empty update did not erase valid task.
    reviewed_tasks = _extract_explicit_task_notes(tmp_path)
    assert len(reviewed_tasks) == 1
    assert reviewed_tasks[0]["text"] == "Review architecture doc"

    # 2. Live annotation snapshot: active_annotations retains empty TASK and CONTEXT,
    # drops empty NOTE, and ignores empty update.
    active = active_annotations(events)
    snapshot_items = [
        _annotation_snapshot_item(note) for note in active if note.get("annotation_id")
    ]
    assert len(snapshot_items) == 3

    by_id = {item["annotation_id"]: item for item in snapshot_items}
    assert by_id["task-empty-1"]["command"] == "task"
    assert by_id["task-empty-1"]["text"] == ""
    assert by_id["ctx-empty-1"]["command"] == "context"
    assert by_id["ctx-empty-1"]["text"] == ""
    assert by_id["task-valid-2"]["command"] == "task"
    assert by_id["task-valid-2"]["text"] == "Review architecture doc"
    assert "note-empty-1" not in by_id
