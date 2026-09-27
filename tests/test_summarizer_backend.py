"""_create_backend factory and MLX/GGUF backend classes (mocked)."""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from scarecrow.summarizer import (
    _create_backend,
    _GgufBackend,
    _MlxBackend,
    summarize_session,
    summarize_session_segments,
)
from tests._summarizer_support import _write_transcript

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
