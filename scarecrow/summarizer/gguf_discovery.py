"""GGUF model file discovery and candidate selection."""

from __future__ import annotations

import fnmatch
import os
import stat
import sys
from pathlib import Path

from scarecrow import config
from scarecrow.components.assets import inspect_asset, inspect_asset_metadata
from scarecrow.components.gguf_metadata import GGUFMetadata

from .footer import log

# ---------------------------------------------------------------------------
# GGUF model discovery
# ---------------------------------------------------------------------------

_MODEL_PATTERNS: dict[str, str] = {
    "gemma4": "*gemma-4-*-GGUF",
    "qwen4-35b": "*qwen4*35b*GGUF",
}


def _inspect_metadata_only(path: Path) -> GGUFMetadata | None:
    """Structural GGUF check without hashing; pinned jobs verify content later."""
    if not path.is_absolute():
        return None
    try:
        with path.open("rb") as stream:
            file_stat = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(file_stat.st_mode)
                or not 0 < file_stat.st_size <= 64 * 1024**3
            ):
                return None
            return inspect_asset_metadata(path.absolute())
    except (OSError, ValueError):
        return None


def _resolve_configured_gguf() -> Path | None:
    """Resolve the configured summarizer GGUF from the local HF cache.

    Points directly at ``config.SUMMARIZER_GGUF_REPO_ID`` /
    ``config.SUMMARIZER_GGUF_FILENAME`` and lets ``huggingface_hub`` resolve the
    real on-disk path — following the ``snapshots/<hash>/…`` symlink — so no
    snapshot hash is ever hardcoded. ``local_files_only=True`` guarantees this
    never triggers or blocks on a network download: if the file is not yet fully
    cached it returns ``None`` and the caller falls back to the glob scan (or
    writes a retry summary).
    """
    repo_id = config.SUMMARIZER_GGUF_REPO_ID
    filename = config.SUMMARIZER_GGUF_FILENAME
    if not repo_id or not filename:
        return None
    try:
        from huggingface_hub import hf_hub_download

        resolved = Path(
            hf_hub_download(
                repo_id=repo_id,
                filename=filename,
                local_files_only=True,
            )
        )
    except Exception:
        log.debug(
            "Configured GGUF %s/%s not resolvable from local cache",
            repo_id,
            filename,
            exc_info=True,
        )
        return None
    if _eligible(resolved):
        log.debug("Resolved configured GGUF: %s", resolved)
        return resolved
    return None


def _resolve_standard_gguf() -> Path | None:
    """Resolve the summarizer GGUF from the standard local-models directory.

    Defaults to ``~/models/qwen4-35b/<config.SUMMARIZER_GGUF_STD_FILENAME>``.
    The root is overridable via the ``LOCAL_MODELS_DIR`` environment variable
    (read fresh on each call, never cached at import time, so tests can patch
    it per-case). This is the primary on-disk home for the repaired GGUF,
    checked after the explicit configured-repo resolution and before the
    legacy HF-cache glob. Returns ``None`` if the file is not present.
    """
    models_root = Path(
        os.path.expanduser(
            os.environ.get("LOCAL_MODELS_DIR") or str(Path.home() / "models")
        )
    )
    candidate = models_root / "qwen4-35b" / config.SUMMARIZER_GGUF_STD_FILENAME
    if _eligible(candidate):
        log.debug("Resolved standard-dir GGUF: %s", candidate)
        return candidate
    return None


def _pick_gguf_candidate(candidates: list[Path]) -> Path:
    """Deterministically break a tie among multiple matching GGUF files.

    This is NOT a quant-ranking engine — it just prevents the reproducible
    multi-GB OOM pick that an unordered glob can produce:

      1. Full-precision weights (GGUF general.file_type F32/F16/BF16)
         are deprioritized when explicitly declared in GGUF metadata.
         Unknown precision stays unknown.
      2. Among the rest, prefer a filename containing the configured
         ``config.SUMMARIZER_GGUF_FILENAME`` token.
      3. Otherwise, fall back to deterministic alphabetical order.
    """
    configured_token = config.SUMMARIZER_GGUF_FILENAME.lower()

    def sort_key(p: Path) -> tuple[bool, bool, str]:
        name = p.name.lower()
        metadata = _inspect_metadata_only(p.absolute())
        is_full_precision = metadata is not None and metadata.quantization in (0, 1, 32)
        lacks_configured_token = configured_token not in name
        return (is_full_precision, lacks_configured_token, name)

    return sorted(candidates, key=sort_key)[0]


def _discover_gguf(model_pattern: str | None = None) -> Path | None:
    """Locate a summarizer GGUF on disk.

    Resolution order (production path, ``model_pattern is None``):
      1. The configured repo+file (``_resolve_configured_gguf``) — explicit
         ``SCARECROW_SUMMARIZER_GGUF_*`` config, robust and hash-free. Always
         wins when present.
      2. The standard local-models directory (``_resolve_standard_gguf``) —
         ``~/models/qwen4-35b/…`` (or ``LOCAL_MODELS_DIR``) — the default
         on-disk home for the Qwen4 GGUF.
      3. A case-insensitive glob over the HF hub cache using the fallback
         pattern (or an explicit *model_pattern* for benchmark builds) — the
         legacy path.

    This glob scan is primarily a benchmark tool (explicit *model_pattern*,
    used for side-by-side comparisons); it also doubles as the production
    safety net when the two resolutions above fail (``model=None``). It is
    deliberately NOT a quant-ranking engine: when multiple GGUF files match,
    it just avoids the reproducible multi-GB full-precision OOM pick — see
    ``_pick_gguf_candidate``.

    The glob is deliberately case-insensitive: the default pattern's uppercase
    ``-GGUF`` must still match Google's lowercase ``…-gguf`` repo directory.
    Projectors and incomplete shard sets are rejected using GGUF metadata and
    tensor ranges. Filenames never establish structural eligibility.
    """
    if model_pattern is None:
        configured = _resolve_configured_gguf()
        if configured is not None and _eligible(configured):
            return configured

        standard = _resolve_standard_gguf()
        if standard is not None and _eligible(standard):
            return standard

    hub_root = Path.home() / ".cache" / "huggingface" / "hub"
    pattern = f"models--{model_pattern or config.SUMMARIZER_MODEL_PATTERN}".lower()

    candidates: list[Path] = []
    for model_dir in sorted(hub_root.glob("models--*")):
        if not fnmatch.fnmatchcase(model_dir.name.lower(), pattern):
            continue
        for gguf in sorted(model_dir.glob("snapshots/*/*.gguf")):
            if gguf.name.endswith(".downloadInProgress"):
                continue
            if _eligible(gguf):
                candidates.append(gguf)

    if not candidates:
        return None

    chosen = candidates[0]
    if len(candidates) > 1:
        chosen = _pick_gguf_candidate(candidates)
        names = ", ".join(c.name for c in candidates)
        msg = (
            f"Multiple GGUF candidates found in HF cache ({names}); "
            f"deterministically selected {chosen.name}."
        )
        log.warning(msg)
        # This ambiguity must reach the user, not just .logs/ — the choice is
        # non-obvious and a wrong guess here is a multi-GB OOM.
        print(f"⚠ {msg}", file=sys.stderr)

    log.debug("Found GGUF: %s", chosen)
    return chosen


def _model_name_from_gguf(gguf_path: Path) -> str:
    # Walk up to the models--owner--repo-GGUF directory
    for parent in (gguf_path, *gguf_path.parents):
        if parent.name.startswith("models--"):
            # models--owner--repo-name-GGUF
            parts = parent.name.split("--")
            if len(parts) >= 3:
                repo = "--".join(parts[2:])
                # Strip -GGUF suffix
                if repo.upper().endswith("-GGUF"):
                    repo = repo[: -len("-GGUF")]
                return repo
    return gguf_path.stem


def _eligible(path: Path) -> bool:
    """A structurally valid asset is still never a load compatibility receipt."""
    return _inspect_metadata_only(path.absolute()) is not None


def discover_existing_assets(paths: list[Path]):
    """Inspect only explicitly supplied paths; never scan home or activate a model."""
    if len(paths) > 128:
        raise ValueError("Explicit asset list exceeds capacity")
    return tuple(inspect_asset(path) for path in paths)
