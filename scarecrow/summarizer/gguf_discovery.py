"""GGUF model file discovery and candidate selection."""

from __future__ import annotations

import fnmatch
import os
import sys
from pathlib import Path

from scarecrow import config

from .footer import log

# ---------------------------------------------------------------------------
# GGUF model discovery
# ---------------------------------------------------------------------------

_MODEL_PATTERNS: dict[str, str] = {
    "gemma4": "*gemma-4-*-GGUF",
}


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
    if resolved.is_file():
        log.debug("Resolved configured GGUF: %s", resolved)
        return resolved
    return None


def _resolve_standard_gguf() -> Path | None:
    """Resolve the summarizer GGUF from the standard local-models directory.

    Defaults to ``~/models/gemma-4-repaired/<config.SUMMARIZER_GGUF_STD_FILENAME>``.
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
    candidate = models_root / "gemma-4-repaired" / config.SUMMARIZER_GGUF_STD_FILENAME
    if candidate.is_file():
        log.debug("Resolved standard-dir GGUF: %s", candidate)
        return candidate
    return None


def _pick_gguf_candidate(candidates: list[Path]) -> Path:
    """Deterministically break a tie among multiple matching GGUF files.

    This is NOT a quant-ranking engine — it just prevents the reproducible
    multi-GB OOM pick that an unordered glob can produce:

      1. Full-precision weights (``bf16``/``f16``/``f32`` in the filename)
         are always deprioritized. A full-precision file never wins over a
         quantized one when both match.
      2. Among the rest, prefer a filename containing the configured
         ``config.SUMMARIZER_GGUF_FILENAME`` token.
      3. Otherwise, fall back to deterministic alphabetical order.
    """
    configured_token = config.SUMMARIZER_GGUF_FILENAME.lower()
    full_precision_tokens = ("bf16", "f16", "f32")

    def sort_key(p: Path) -> tuple[bool, bool, str]:
        name = p.name.lower()
        is_full_precision = any(tok in name for tok in full_precision_tokens)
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
         ``~/models/gemma-4-repaired/…`` (or ``LOCAL_MODELS_DIR``) — the
         default on-disk home for the repaired GGUF.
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
    The ``mmproj`` (vision projector) sidecar is skipped wherever it appears in
    the filename — Google ships it as ``gemma-4-26B-it-mmproj.gguf``, with
    ``mmproj`` in the middle rather than at the start.
    """
    if model_pattern is None:
        configured = _resolve_configured_gguf()
        if configured is not None:
            return configured

        standard = _resolve_standard_gguf()
        if standard is not None:
            return standard

    hub_root = Path.home() / ".cache" / "huggingface" / "hub"
    pattern = f"models--{model_pattern or config.SUMMARIZER_MODEL_PATTERN}".lower()

    candidates: list[Path] = []
    for model_dir in sorted(hub_root.glob("models--*")):
        if not fnmatch.fnmatchcase(model_dir.name.lower(), pattern):
            continue
        for gguf in sorted(model_dir.glob("snapshots/*/*.gguf")):
            if "mmproj" in gguf.name.lower():
                continue
            if gguf.name.endswith(".downloadInProgress"):
                continue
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
