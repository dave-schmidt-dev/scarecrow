"""_create_backend factory and GGUF backend classes (mocked)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from scarecrow.summarizer import (
    _create_backend,
    _GgufBackend,
    summarize_session_segments,
)
from tests._summarizer_support import _write_transcript

# ---------------------------------------------------------------------------
# Backend factory (mocked)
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


def test_removed_mlx_backend_reads_as_gguf(tmp_path: Path) -> None:
    """The removed 'mlx' name builds the GGUF backend; unknown names raise."""
    fake_gguf = tmp_path / "model.gguf"
    fake_gguf.touch()
    with patch(
        "scarecrow.summarizer.gguf_discovery._discover_gguf", return_value=fake_gguf
    ):
        assert isinstance(_create_backend("mlx", ctx_size=8192), _GgufBackend)
    with pytest.raises(ValueError, match="Unknown summarizer backend"):
        _create_backend("bogus", ctx_size=8192)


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


def test_gguf_backend_footer_info(tmp_path: Path) -> None:
    """_GgufBackend.footer_info returns 'ctx <ctx_size>'."""
    fake_gguf = tmp_path / "model.gguf"
    fake_gguf.touch()
    be = _GgufBackend(fake_gguf, 131072)
    assert be.footer_info == "ctx 131072"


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
    """n_segments=1 with an explicit backend delegates with backend kwarg."""
    mock_ss = MagicMock(return_value=tmp_path / "summary.md")
    with patch("scarecrow.summarizer.summarize_session", mock_ss):
        result = summarize_session_segments(tmp_path, 1, backend="ollama")

    mock_ss.assert_called_once_with(
        tmp_path,
        obsidian_dir=None,
        model=None,
        output_name="summary.md",
        backend="ollama",
        progress_callback=None,
    )
    assert result == tmp_path / "summary.md"
