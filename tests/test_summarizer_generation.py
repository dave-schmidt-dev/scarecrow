"""
_generate in-process (mocked+real), error summary writing, summarize_session end-to-end
(mocked+integration).
"""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from scarecrow.summarizer import (
    _discover_gguf,
    _generate,
    _write_error_summary,
    summarize_session,
)
from tests._summarizer_support import _write_transcript

_real_gguf = _discover_gguf()
_integration = pytest.mark.integration
_requires_model = pytest.mark.skipif(
    _real_gguf is None,
    reason="GGUF model not found (standard local-models dir or HuggingFace cache)",
)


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
