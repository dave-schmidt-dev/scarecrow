"""GGUF model discovery, context sizing, model-name extraction, segment extraction."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from scarecrow import config
from scarecrow.summarizer import (
    _compute_ctx_size,
    _discover_gguf,
    _estimate_tokens,
    _extract_segment_events,
    _model_name_from_gguf,
)
from tests.test_component_assets import gguf_bytes


@pytest.fixture(autouse=True)
def legacy_gemma_fallback_pattern(monkeypatch):
    """Keep legacy Gemma discovery tests explicit about their old candidate set."""
    monkeypatch.setattr(config, "SUMMARIZER_MODEL_PATTERN", "*gemma-4-*-GGUF")


# ---------------------------------------------------------------------------
# GGUF Discovery
# ---------------------------------------------------------------------------


def test_discover_gguf_finds_model(tmp_path: Path) -> None:
    hub_root = tmp_path / ".cache" / "huggingface" / "hub"
    model_dir = hub_root / "models--unsloth--gemma-4-27b-it-GGUF"
    snapshot_dir = model_dir / "snapshots" / "abc123"
    snapshot_dir.mkdir(parents=True)
    gguf_file = snapshot_dir / "model.gguf"
    gguf_file.write_bytes(gguf_bytes())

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


def test_qwen_discovery_requires_complete_ordered_shard_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub_root = tmp_path / ".cache" / "huggingface" / "hub"
    snapshot_dir = (
        hub_root / "models--ggml-org--Qwen4-35B-A3B-GGUF" / "snapshots" / "revision"
    )
    snapshot_dir.mkdir(parents=True)
    shards = []
    for number in range(3):
        shard = snapshot_dir / (f"Qwen4-35B-A3B-Q8_0-{number + 1:05d}-of-00003.gguf")
        shard.write_bytes(
            gguf_bytes(
                architecture="qwen4",
                extra={
                    "split.no": number,
                    "split.count": 3,
                    "split.tensors.count": 3,
                },
            )
        )
        shards.append(shard)

    monkeypatch.setattr(config, "SUMMARIZER_MODEL_PATTERN", "*qwen4*35b*GGUF")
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
        assert _discover_gguf() == shards[0]
        shards[1].unlink()
        assert _discover_gguf() is None


def test_discover_gguf_does_not_hash_candidates(tmp_path: Path) -> None:
    hub_root = tmp_path / ".cache" / "huggingface" / "hub"
    snapshot_dir = (
        hub_root / "models--unsloth--gemma-4-27b-it-GGUF" / "snapshots" / "abc123"
    )
    snapshot_dir.mkdir(parents=True)
    gguf_file = snapshot_dir / "model.gguf"
    gguf_file.write_bytes(gguf_bytes())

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
        patch(
            "scarecrow.summarizer.gguf_discovery.inspect_asset",
            side_effect=AssertionError("discovery must not hash candidates"),
        ),
    ):
        result = _discover_gguf()

    assert result == gguf_file


def test_discover_gguf_finds_google_lowercase_repo(tmp_path: Path) -> None:
    """The fallback glob is case-insensitive: the default uppercase '-GGUF'
    pattern must match Google's lowercase '…-gguf' repo directory, and the
    mid-name 'mmproj' projector sidecar must be skipped."""
    hub_root = tmp_path / ".cache" / "huggingface" / "hub"
    model_dir = hub_root / "models--google--gemma-4-26B-A4B-it-qat-q4_0-gguf"
    snapshot_dir = model_dir / "snapshots" / "dfc0040"
    snapshot_dir.mkdir(parents=True)
    # Projector sidecar has 'mmproj' in the middle, not the start — must skip.
    (snapshot_dir / "gemma-4-26B-it-mmproj.gguf").write_bytes(
        gguf_bytes(architecture="clip")
    )
    main_gguf = snapshot_dir / "gemma-4-26B_q4_0-it.gguf"
    main_gguf.write_bytes(gguf_bytes())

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
    (snapshot_dir / "mmproj-vision.gguf").write_bytes(gguf_bytes(architecture="clip"))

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
    (snapshot_dir / "file.gguf.downloadInProgress").write_bytes(gguf_bytes())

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
        (snapshot_dir / filename).write_bytes(gguf_bytes())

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
    full_precision.write_bytes(gguf_bytes(extra={"general.file_type": 0}))
    quant = snapshot_dir / "model-q4_0.gguf"
    quant.write_bytes(
        gguf_bytes(
            kind=2,
            shape=32,
            payload=b"\0" * 18,
            extra={"general.file_type": 2, "general.quantization_version": 2},
        )
    )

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


def test_discover_gguf_deprioritizes_bf16(tmp_path: Path) -> None:
    hub_root = tmp_path / ".cache" / "huggingface" / "hub"
    snapshot_dir = (
        hub_root / "models--unsloth--gemma-4-27b-it-GGUF" / "snapshots" / "abc123"
    )
    snapshot_dir.mkdir(parents=True)
    bf16 = snapshot_dir / "model-bf16.gguf"
    bf16.write_bytes(gguf_bytes(extra={"general.file_type": 32}))
    quant = snapshot_dir / "model-q4_0.gguf"
    quant.write_bytes(
        gguf_bytes(
            kind=2,
            shape=32,
            payload=b"\0" * 18,
            extra={"general.file_type": 2, "general.quantization_version": 2},
        )
    )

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
    other_quant.write_bytes(gguf_bytes())
    configured = snapshot_dir / config.SUMMARIZER_GGUF_FILENAME
    configured.write_bytes(gguf_bytes())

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
    std_dir = models_root / "qwen4-35b"
    std_dir.mkdir(parents=True)
    std_gguf = std_dir / config.SUMMARIZER_GGUF_STD_FILENAME
    std_gguf.write_bytes(gguf_bytes())

    # An HF-cache candidate that would win if the standard dir weren't
    # checked first — proves ordering, not just presence.
    hub_root = tmp_path / ".cache" / "huggingface" / "hub"
    snapshot_dir = (
        hub_root / "models--unsloth--gemma-4-27b-it-GGUF" / "snapshots" / "abc123"
    )
    snapshot_dir.mkdir(parents=True)
    (snapshot_dir / "model.gguf").write_bytes(gguf_bytes())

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
    configured_path.write_bytes(gguf_bytes())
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
    fake_path.write_bytes(gguf_bytes())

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


def test_explicit_discovery_never_scans_home(tmp_path):
    from scarecrow.summarizer.gguf_discovery import discover_existing_assets

    path = tmp_path / "explicit.gguf"
    path.write_bytes(gguf_bytes())
    with patch("pathlib.Path.home", side_effect=AssertionError("home scan")):
        assets = discover_existing_assets([path])
    assert assets[0].path == str(path)
    assert not assets[0].load_verified


def test_discovery_rejects_renamed_projector(tmp_path):
    from scarecrow.summarizer.gguf_discovery import discover_existing_assets

    path = tmp_path / "language-model.gguf"
    path.write_bytes(gguf_bytes(architecture="clip"))
    with pytest.raises(ValueError, match="Projector"):
        discover_existing_assets([path])


def test_explicit_discovery_does_not_guess_from_filename(tmp_path):
    from scarecrow.summarizer.gguf_discovery import discover_existing_assets

    path = tmp_path / "mmproj-00001-of-00003.gguf"
    path.write_bytes(gguf_bytes())
    assert discover_existing_assets([path])[0].metadata.architecture == "gemma4"
